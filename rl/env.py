"""Gymnasium-окружение вокруг живого CS:S-сервера: замкнутый цикл через
файловый IPC с tas_rl_control.sp (data/tas_rl/state.txt, action.txt).

В отличие от optimizer/ (офлайн CMA-ES в симуляторе + слепое воспроизведение
записанной последовательности), здесь агент получает реальное состояние с
сервера каждый управляющий тик и реагирует — открытый цикл на bhop не
работает: один и тот же inputs.txt даёт разную траекторию при повторном
запуске (хаос в тайминге прыжка/приземления накапливается за тысячи тиков).

Каждый CssBhopEnv отвечает за один конкретный инстанс сервера и умеет сам
поднять его заново при известном крэше (ACCESS_VIOLATION в sourcemod.2.css.dll,
см. train_multi.py) — нужно для SubprocVecEnv, где train.py не имеет прямого
доступа к внутренностям отдельного воркера при падении.
"""
import math
import os
import subprocess
import time
from pathlib import Path

import numpy as np
import gymnasium as gym
from gymnasium import spaces

from rcon_client import RconClient

START_Y = -8850.0
FINISH_Y = 8208.0  # см. tas_rl_control.sp: FINISH_Y
COURSE_LEN = FINISH_Y - START_Y

# Держится MAX_YAW_DELTA_PER_TICK каждый тик (не раз в CONTROL_STRIDE) —
# g_ViewYaw += g_ActionYawDelta в OnPlayerRunCmd применяется на каждом тике,
# только ЧТЕНИЕ нового значения из action.txt происходит раз в CONTROL_STRIDE.
MAX_YAW_DELTA_PER_TICK = 6.0


class ServerDownError(RuntimeError):
    """Сервер не отвечает (упал/завис) — тренировочный луп должен его поднять заново."""


def discover_rcon_port(pid: int, host: str, timeout: float = 30.0) -> int:
    """Реальный TCP RCON-порт не всегда совпадает с запрошенным -port —
    известный, не найденный до конца баг сдвига портов при параллельном
    запуске нескольких инстансов (см. session notes). Определяем по факту
    через netstat, а не полагаемся на то, что попросили в командной строке.
    """
    t0 = time.time()
    ps_cmd = (
        f"(Get-NetTCPConnection -OwningProcess {pid} -State Listen -ErrorAction SilentlyContinue "
        f"| Where-Object {{$_.LocalAddress -eq '{host}'}}).LocalPort"
    )
    while time.time() - t0 < timeout:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=10,
        )
        out = result.stdout.strip()
        if out.isdigit():
            return int(out)
        time.sleep(1.0)
    raise ServerDownError(f"не удалось определить RCON-порт для pid={pid} за {timeout}с")


class CssBhopEnv(gym.Env):
    metadata = {"render_modes": []}

    def __init__(self, host: str, port: int, rcon_password: str, data_dir: str,
                 srcds_exe: str, srcds_cwd: str, requested_port: int,
                 step_timeout: float = 3.0, reset_timeout: float = 8.0):
        super().__init__()
        self.host = host
        self.port = port  # текущий рабочий rcon-порт; может смениться после релонча
        self.rcon_password = rcon_password
        self.srcds_exe = srcds_exe
        self.srcds_cwd = srcds_cwd
        self.requested_port = requested_port  # -port при запуске, для +hostport в cfg остаётся тем же
        self.step_timeout = step_timeout
        self.reset_timeout = reset_timeout

        data_dir_path = Path(data_dir)
        self.state_path = str(data_dir_path / "state.txt")
        self.action_path = str(data_dir_path / "action.txt")

        self.action_space = spaces.Box(low=-1.0, high=1.0, shape=(2,), dtype=np.float32)
        self.observation_space = spaces.Box(low=-20.0, high=20.0, shape=(9,), dtype=np.float32)

        self._action_seq = 0
        self._last_state_seq = -1
        self._prev_y = None

        self.rcon = self._connect_rcon(timeout=10.0)

    def _connect_rcon(self, timeout: float) -> RconClient:
        return RconClient(self.host, self.port, self.rcon_password, timeout=timeout)

    def _ensure_server_up(self) -> None:
        try:
            self.rcon = self._connect_rcon(timeout=3.0)
            return
        except (ConnectionError, OSError):
            pass

        proc = subprocess.Popen(
            [self.srcds_exe, "-console", "-game", "cstrike", "-tickrate", "66",
             "-port", str(self.requested_port), "+map", "bhop_16384", "+exec", "server.cfg"],
            cwd=self.srcds_cwd,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        time.sleep(12.0)  # дать серверу дозагрузить карту и плагины перед опросом порта/rcon

        self.port = discover_rcon_port(proc.pid, self.host, timeout=60.0)

        t0 = time.time()
        last_err = None
        while time.time() - t0 < 60.0:
            try:
                self.rcon = self._connect_rcon(timeout=3.0)
                return
            except (ConnectionError, OSError) as e:
                last_err = e
                time.sleep(2.0)
        raise ServerDownError(f"сервер не поднялся после релонча: {last_err}")

    def _write_action(self, side: float, yaw_delta: float) -> None:
        self._action_seq += 1
        tmp = self.action_path + ".tmp"
        with open(tmp, "w", encoding="ascii") as f:
            f.write(f"{self._action_seq} {side:.5f} {yaw_delta:.5f}\n")
        os.replace(tmp, self.action_path)

    def _read_state(self):
        try:
            with open(self.state_path, "r", encoding="ascii") as f:
                line = f.readline().strip()
        except (FileNotFoundError, PermissionError):
            # PermissionError — NTFS-гонка между RenameFile в плагине и нашим
            # open(): unix-подобная атомарность rename-а на запись гарантий
            # для конкурентного читателя на Windows не даёт. Не ошибка, а
            # "ещё не готово" — следующая попытка в _wait() пройдёт нормально.
            return None
        parts = line.split(",")
        if len(parts) < 11:
            return None
        try:
            return {
                "seq": int(parts[0]),
                "tick": int(parts[1]),
                "pos": (float(parts[2]), float(parts[3]), float(parts[4])),
                "vel": (float(parts[5]), float(parts[6]), float(parts[7])),
                "yaw": float(parts[8]),
                "on_ground": int(parts[9]),
                "reason": int(parts[10]),
            }
        except ValueError:
            return None  # застали середину записи, несмотря на tmp+rename — перечитаем на след. попытке

    def _wait(self, predicate, timeout: float):
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = self._read_state()
            if st is not None and predicate(st):
                return st
            time.sleep(0.004)
        raise ServerDownError(f"нет свежего состояния от сервера за {timeout}с — похоже, упал")

    def _obs_from_state(self, st) -> np.ndarray:
        x, y, z = st["pos"]
        vx, vy, vz = st["vel"]
        yaw_rad = math.radians(st["yaw"] % 360.0)
        return np.array([
            x / 200.0,
            (y - START_Y) / COURSE_LEN,
            z / 100.0,
            vx / 300.0, vy / 300.0, vz / 300.0,
            math.sin(yaw_rad), math.cos(yaw_rad),
            float(st["on_ground"]),
        ], dtype=np.float32)

    def _do_reset(self):
        self.rcon.command("sm_rl_reset")
        st = self._wait(lambda s: s["tick"] == 0, self.reset_timeout)
        self._last_state_seq = st["seq"]
        self._prev_y = st["pos"][1]
        return self._obs_from_state(st), {}

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        try:
            return self._do_reset()
        except (ServerDownError, ConnectionError, OSError, TimeoutError):
            self._ensure_server_up()
            return self._do_reset()

    def step(self, action):
        side = float(np.clip(action[0], -1.0, 1.0))
        yaw_delta = float(np.clip(action[1], -1.0, 1.0)) * MAX_YAW_DELTA_PER_TICK

        try:
            self._write_action(side, yaw_delta)
            st = self._wait(lambda s: s["seq"] > self._last_state_seq, self.step_timeout)
        except (ServerDownError, ConnectionError, OSError, TimeoutError):
            # Середина эпизода потеряна безвозвратно — восстанавливаем сервер и
            # отдаём terminated с honest-штрафом; SB3 сам вызовет reset() на
            # следующем шаге (см. VecEnv-семантику: terminated/truncated -> reset).
            self._ensure_server_up()
            obs = np.zeros(self.observation_space.shape, dtype=np.float32)
            return obs, -20.0, True, False, {"tick": 0, "reason": 4, "recovered": True}

        self._last_state_seq = st["seq"]

        y = st["pos"][1]
        reward = (y - self._prev_y) / 10.0
        self._prev_y = y

        terminated = False
        truncated = False
        reason = st["reason"]
        if reason == 1:  # финиш
            reward += 100.0
            terminated = True
        elif reason == 2:  # упал с трассы
            reward -= 20.0
            terminated = True
        elif reason == 3:  # таймаут эпизода
            truncated = True

        obs = self._obs_from_state(st)
        return obs, reward, terminated, truncated, {"tick": st["tick"], "reason": reason}
