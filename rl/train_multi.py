"""То же обучение, что train.py, но параллельно на нескольких инстансах
сервера сразу — один SAC-агент с общим replay buffer, N реальных окружений
собирают опыт одновременно (SubprocVecEnv: реальный параллелизм процессов,
а не последовательный опрос — тут каждый step() блокируется в ожидании
реального сетевого/игрового тика, DummyVecEnv тут не ускорил бы ничего).

Восстановление после падения сервера (см. env.py: CssBhopEnv._ensure_server_up)
теперь встроено в каждое окружение и происходит внутри его собственного
воркер-процесса — train_multi.py не должен об этом знать в обычном случае.
Внешний try/except ниже — только последний рубеж на случай, если
самовосстановление одного воркера не удалось и потянуло за собой весь
SubprocVecEnv (общий IPC-pipe между воркерами и главным процессом).
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from stable_baselines3 import SAC
from stable_baselines3.common.callbacks import BaseCallback, CallbackList, CheckpointCallback
from stable_baselines3.common.vec_env import SubprocVecEnv

from env import CssBhopEnv

STATUS_PATH = Path(__file__).parent / "status.json"


class StatusCallback(BaseCallback):
    """Пишет status.json раз в ~5с — дашборд (см. rl/dashboard/server.py) его
    читает для общей картины обучения; сами результаты забегов дашборд берёт
    из runs.csv каждого инстанса напрямую, это только «пульс» тренировки.
    """

    def __init__(self, start_time: float):
        super().__init__()
        self.start_time = start_time
        self._last_write = 0.0

    def _on_step(self) -> bool:
        now = time.time()
        if now - self._last_write < 5.0:
            return True
        self._last_write = now
        STATUS_PATH.write_text(json.dumps({
            "timesteps": int(self.num_timesteps),
            "total_timesteps": TOTAL_TIMESTEPS,
            "wall_seconds": now - self.start_time,
            "updated_at": now,
        }))
        return True

HOST = "192.168.80.1"
RCON_PASSWORD = os.environ.get("RCON_PASSWORD", "changeme")

# port — реальный TCP RCON-порт на момент запуска (см. discover_rcon_port в
# env.py — из-за бага сдвига портов при параллельном старте он не всегда
# совпадает с requested_port, который шёл в -port при запуске инстанса).
INSTANCES = [
    dict(idx=1, port=27021, requested_port=27021),
    dict(idx=2, port=27023, requested_port=27022),
    dict(idx=3, port=27025, requested_port=27023),
    dict(idx=4, port=27027, requested_port=27024),
    dict(idx=5, port=27029, requested_port=27025),
    dict(idx=6, port=27031, requested_port=27026),
    dict(idx=7, port=27033, requested_port=27027),
    dict(idx=8, port=27035, requested_port=27028),
    dict(idx=9, port=27038, requested_port=27029),
    dict(idx=10, port=27040, requested_port=27030),
]

MODEL_DIR = Path(__file__).parent / "models"
MODEL_DIR.mkdir(exist_ok=True)
CHECKPOINT_PATH = MODEL_DIR / "sac_bhop16384_multi"
# model.save() НЕ включает replay buffer (см. OffPolicyAlgorithm._excluded_save_params
# в stable_baselines3 — исключён специально, чтобы не раздувать чекпоинт).
# Без отдельного сохранения каждый рестарт train_multi.py (а падения
# инстансов сервера — уже штатный сценарий, см. env.py) обнулял бы весь
# накопленный опыт, и SAC какое-то время работал бы на скудном, коррелированном
# буфере — заметная просадка в качестве политики сразу после рестарта.
REPLAY_BUFFER_PATH = MODEL_DIR / "sac_bhop16384_multi_replay_buffer.pkl"


def save_checkpoint(model: SAC) -> None:
    model.save(str(CHECKPOINT_PATH))
    model.save_replay_buffer(str(REPLAY_BUFFER_PATH))


def load_checkpoint(vec_env: SubprocVecEnv) -> SAC:
    model = SAC.load(str(CHECKPOINT_PATH), env=vec_env)
    if REPLAY_BUFFER_PATH.exists():
        model.load_replay_buffer(str(REPLAY_BUFFER_PATH))
        print(f"[train_multi] replay buffer восстановлен: {model.replay_buffer.size()} записей", file=sys.stderr)
    return model

# Условный бюджет, не физический предел (см. обсуждение в чате) — поднят
# высоко, чтобы обучение не остановилось само посреди ночи без присмотра.
# При исчерпании main() просто завершает процесс, оставляя ботов без
# управления — на такой случай снаружи есть watchdog-обёртка запуска
# (см. README ниже / команду запуска), которая перезапускает train_multi.py.
TOTAL_TIMESTEPS = 100_000_000
CHUNK_TIMESTEPS = 6_000


def _instance_paths(idx: int):
    root = Path(rf"D:\Code Vibe\CSS_TAS\css-server\instances\srv{idx}")
    data_dir = root / "cstrike" / "addons" / "sourcemod" / "data" / "tas_rl"
    srcds_exe = root / "srcds.exe"
    return str(data_dir), str(srcds_exe), str(root)


def make_env(inst: dict):
    data_dir, srcds_exe, srcds_cwd = _instance_paths(inst["idx"])

    def _init():
        return CssBhopEnv(
            host=HOST, port=inst["port"], rcon_password=RCON_PASSWORD,
            data_dir=data_dir, srcds_exe=srcds_exe, srcds_cwd=srcds_cwd,
            requested_port=inst["requested_port"],
        )

    return _init


def build_vec_env() -> SubprocVecEnv:
    return SubprocVecEnv([make_env(inst) for inst in INSTANCES])


def main() -> None:
    vec_env = build_vec_env()

    if CHECKPOINT_PATH.with_suffix(".zip").exists():
        print(f"[train_multi] продолжаю с чекпоинта {CHECKPOINT_PATH}.zip", file=sys.stderr)
        model = load_checkpoint(vec_env)
    else:
        model = SAC(
            "MlpPolicy", vec_env, verbose=1,
            learning_starts=200, train_freq=1, gradient_steps=len(INSTANCES),
            buffer_size=500_000, policy_kwargs=dict(net_arch=[64, 64]),
        )

    checkpoint_cb = CheckpointCallback(
        save_freq=max(CHUNK_TIMESTEPS // len(INSTANCES), 1), save_path=str(MODEL_DIR),
        name_prefix="sac_bhop16384_multi_ckpt",
    )
    callbacks = CallbackList([checkpoint_cb, StatusCallback(start_time=time.time())])

    done_steps = model.num_timesteps
    while done_steps < TOTAL_TIMESTEPS:
        try:
            model.learn(
                total_timesteps=CHUNK_TIMESTEPS, reset_num_timesteps=False,
                callback=callbacks, log_interval=4,
            )
            done_steps = model.num_timesteps
            save_checkpoint(model)
            print(f"[train_multi] чекпоинт сохранён: {done_steps}/{TOTAL_TIMESTEPS} шагов", file=sys.stderr)
        except Exception as e:
            # Самовосстановление внутри CssBhopEnv не справилось (напр. порт
            # снова уехал за пределы окна опроса) — пересобираем весь
            # SubprocVecEnv с нуля, а не пытаемся чинить один воркер снаружи.
            print(f"[train_multi] SubprocVecEnv развалился: {e!r} — пересобираю", file=sys.stderr)
            save_checkpoint(model)
            try:
                vec_env.close()
            except Exception:
                pass
            time.sleep(5.0)
            vec_env = build_vec_env()
            model = load_checkpoint(vec_env)


if __name__ == "__main__":
    main()
