"""Обучение SAC прямо на живом сервере (реальный результат, без офлайн-
симуляции — см. env.py). Сервер периодически падает (известный ACCESS_VIOLATION
в sourcemod.2.css.dll при определённых операциях с fake client, root cause не
найден за время работы над optimizer/) — тренировочный луп сам поднимает
сервер заново и переподключается, чтобы не мониторить это вручную.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

from stable_baselines3 import SAC
from stable_baselines3.common.callbacks import CheckpointCallback

# env.py/rcon_client.py живут в rl/ (актуальная версия) — этот скрипт
# заброшен, но переиспользует их, а не тащит устаревшую копию.
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "rl"))
from env import CssBhopEnv, ServerDownError
from rcon_client import RconClient

HOST = "192.168.80.1"
PORT = 27021
RCON_PASSWORD = os.environ.get("RCON_PASSWORD", "changeme")

SRCDS_EXE = r"D:\Code Vibe\CSS_TAS\css-server\instances\srv1\srcds.exe"
SRCDS_CWD = r"D:\Code Vibe\CSS_TAS\css-server\instances\srv1"

DATA_DIR = Path(r"D:\Code Vibe\CSS_TAS\css-server\instances\srv1\cstrike\addons\sourcemod\data\tas_rl")
STATE_PATH = str(DATA_DIR / "state.txt")
ACTION_PATH = str(DATA_DIR / "action.txt")

MODEL_DIR = Path(__file__).parent / "models"
MODEL_DIR.mkdir(exist_ok=True)
CHECKPOINT_PATH = MODEL_DIR / "sac_bhop16384"

TOTAL_TIMESTEPS = 2_000_000
CHUNK_TIMESTEPS = 5_000  # между чанками проверяем, жив ли процесс, и чекпоинтимся


def launch_server() -> None:
    subprocess.Popen(
        [SRCDS_EXE, "-console", "-game", "cstrike", "-tickrate", "66",
         "-port", str(PORT), "+map", "bhop_16384", "+exec", "server.cfg"],
        cwd=SRCDS_CWD,
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )


def wait_for_rcon(timeout: float = 60.0) -> RconClient:
    t0 = time.time()
    last_err = None
    while time.time() - t0 < timeout:
        try:
            return RconClient(HOST, PORT, RCON_PASSWORD, timeout=3.0)
        except (ConnectionError, OSError) as e:
            last_err = e
            time.sleep(2.0)
    raise RuntimeError(f"сервер не поднялся за {timeout}с: {last_err}")


def ensure_server_up() -> RconClient:
    try:
        return RconClient(HOST, PORT, RCON_PASSWORD, timeout=3.0)
    except (ConnectionError, OSError):
        print("[train] сервер не отвечает, поднимаю заново...", file=sys.stderr)
        launch_server()
        time.sleep(12.0)  # дать серверу дозагрузить карту и плагины перед первой rcon-попыткой
        rcon = wait_for_rcon()
        print("[train] сервер поднят, rcon подключён.", file=sys.stderr)
        return rcon


def main() -> None:
    rcon = ensure_server_up()
    env = CssBhopEnv(rcon, STATE_PATH, ACTION_PATH)

    if CHECKPOINT_PATH.with_suffix(".zip").exists():
        print(f"[train] продолжаю с чекпоинта {CHECKPOINT_PATH}.zip", file=sys.stderr)
        model = SAC.load(str(CHECKPOINT_PATH), env=env)
    else:
        model = SAC(
            "MlpPolicy", env, verbose=1,
            learning_starts=200, train_freq=1, gradient_steps=1,
            buffer_size=200_000, policy_kwargs=dict(net_arch=[64, 64]),
        )

    checkpoint_cb = CheckpointCallback(
        save_freq=CHUNK_TIMESTEPS, save_path=str(MODEL_DIR),
        name_prefix="sac_bhop16384_ckpt",
    )

    done_steps = model.num_timesteps
    while done_steps < TOTAL_TIMESTEPS:
        try:
            model.learn(
                total_timesteps=CHUNK_TIMESTEPS, reset_num_timesteps=False,
                callback=checkpoint_cb, log_interval=4,
            )
            done_steps = model.num_timesteps
            model.save(str(CHECKPOINT_PATH))
            print(f"[train] чекпоинт сохранён: {done_steps}/{TOTAL_TIMESTEPS} шагов", file=sys.stderr)
        except ServerDownError as e:
            print(f"[train] {e} — переподключаюсь", file=sys.stderr)
            model.save(str(CHECKPOINT_PATH))
            rcon = ensure_server_up()
            env.rcon = rcon
            # После рестарта сервера g_StateSeq в плагине снова с нуля, а
            # model._last_obs — ещё старое наблюдение из прерванного эпизода;
            # без сброса на следующем learn() чанке SB3 продолжит эпизод
            # вместо reset(), и env.step() будет ждать seq больше старого
            # (уже недостижимого) максимума — вечный ServerDownError.
            model._last_obs = None


if __name__ == "__main__":
    main()
