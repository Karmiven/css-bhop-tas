"""Посегментный поиск оптимальных инпутов через CMA-ES + simulator/.

Использование:
    python optimize.py checkpoints.example.json --segment 0 -o inputs.json

Требует собранный simulator/ (см. simulator/README.md — cmake build).
sim_cli ищется в simulator/build/ (обычные пути cmake для Linux/Windows);
свой путь можно задать через переменную окружения SIM_CLI_PATH.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

try:
    import cma
except ImportError:
    cma = None  # позволяет импортировать модуль до `pip install -r requirements.txt`

# Сколько тиков оптимизируем за один сегмент, если чекпоинт не задаёт
# свой max_ticks — по числу чисел на тик (side_move, mouse_yaw_delta,
# jump) получаем размерность вектора для CMA-ES.
DEFAULT_TICKS_PER_SEGMENT = 200
PARAMS_PER_TICK = 2  # side_move, mouse_yaw_delta — jump всегда True, см. cmds_from_vector

# Штраф, если чекпоинт не достигнут за отведённое число тиков — заведомо
# хуже любого реального времени прохождения, но сохраняет градиент через
# минимальную дистанцию до цели (иначе CMA-ES не видит разницы между
# "почти долетел" и "улетел в другую сторону").
NOT_REACHED_PENALTY = 10_000.0


def find_sim_cli() -> Path:
    if "SIM_CLI_PATH" in os.environ:
        return Path(os.environ["SIM_CLI_PATH"])

    build_dir = Path(__file__).parent.parent / "simulator" / "build"
    candidates = [
        build_dir / "sim_cli",
        build_dir / "sim_cli.exe",
        build_dir / "Release" / "sim_cli.exe",
        build_dir / "Debug" / "sim_cli.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate

    raise FileNotFoundError(
        "sim_cli не найден ни по одному из стандартных путей cmake-сборки "
        f"({build_dir}). Соберите simulator/ (см. simulator/README.md) или "
        "укажите бинарник через переменную окружения SIM_CLI_PATH."
    )


def cmds_from_vector(vec: np.ndarray) -> list[dict]:
    """Разворачивает плоский вектор параметров CMA-ES в список UserCmd.

    forward_move намеренно всегда 0: направление движения полностью
    задаётся связкой side_move + view_yaw (см. wishdir в movement.cpp),
    так что отдельный forward-параметр не расширяет пространство
    достижимых направлений — только увеличивает размерность поиска.
    Это же соглашение, которым пользуются чисто strafe-скрипты в bhop.

    jump всегда True (авто-бхоп): SimulateTick прыгает заново на каждом
    тике с on_ground=true, где jump=true, независимо от того, был ли
    прыжок только что нажат (нет отслеживания "уже в прыжке" ни в
    simulator/, ни в tas_playback.sp) — держать прыжок постоянно зажатым
    даёт классический bhop без штрафа за пропущенный тик приземления и
    убирает точный тайминг прыжка из пространства поиска CMA-ES.
    """
    cmds = []
    ticks = len(vec) // PARAMS_PER_TICK
    for i in range(ticks):
        side, yaw_delta = vec[i * PARAMS_PER_TICK : (i + 1) * PARAMS_PER_TICK]
        cmds.append(
            {
                "forward_move": 0.0,
                "side_move": float(np.clip(side, -1.0, 1.0)),
                "mouse_yaw_delta": float(yaw_delta),
                "mouse_pitch_delta": 0.0,
                "jump": True,
                "duck": False,
            }
        )
    return cmds


def run_simulation(
    initial_state: dict,
    cmds: list[dict],
    consts: dict | None,
    sim_cli_path: Path,
    collision_path: Path | None = None,
) -> dict:
    """Сериализует вход, вызывает sim_cli через subprocess, парсит вывод.

    sim_cli читает JSON-файл (не stdin), поэтому пишем во временный файл —
    так же, как это будет делать реальный пайплайн (см. simulator/src/main.cpp).
    collision_path — collision.json из bsp-parser/ (второй аргумент
    sim_cli); без него симулятор использует плоский пол.
    """
    payload = {"initial_state": initial_state, "cmds": cmds}
    if consts:
        payload["consts"] = consts

    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as tmp_file:
        json.dump(payload, tmp_file)
        tmp_path = Path(tmp_file.name)

    argv = [str(sim_cli_path), str(tmp_path)]
    if collision_path:
        argv.append(str(collision_path))

    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    finally:
        tmp_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        raise RuntimeError(f"sim_cli завершился с ошибкой: {proc.stderr.strip()}")

    return json.loads(proc.stdout)


def candidate_fitness(
    vec: np.ndarray,
    initial_state: dict,
    checkpoint: dict,
    consts: dict | None,
    sim_cli_path: Path,
    tick_interval: float,
    collision_path: Path | None,
) -> float:
    """Fitness одного кандидата CMA-ES. Отдельная функция верхнего уровня
    (не замыкание) — так её можно передать в ProcessPoolExecutor: каждый
    воркер сам запускает свой sim_cli.exe, узкое место — subprocess на
    кандидата, а не Python-математика, так что распараллеливание по
    процессам (а не потокам, GIL тут ни при чём) даёт почти линейный
    выигрыш по числу ядер.
    """
    target = np.array(checkpoint["position"], dtype=float)
    radius = float(checkpoint["radius"])

    cmds = cmds_from_vector(vec)
    result = run_simulation(initial_state, cmds, consts, sim_cli_path, collision_path)

    min_distance = float("inf")
    for state in result["trajectory"]:
        pos = np.array(state["position"], dtype=float)
        distance = float(np.linalg.norm(pos - target))
        min_distance = min(min_distance, distance)
        if distance <= radius:
            return state["tick"] * tick_interval

    return NOT_REACHED_PENALTY + min_distance


def truncate_at_checkpoint(
    cmds: list[dict],
    initial_state: dict,
    checkpoint: dict,
    consts: dict | None,
    sim_cli_path: Path,
    collision_path: Path | None,
) -> list[dict]:
    """Обрезает cmds до тика фактического попадания в чекпоинт.

    fitness в objective() игнорирует всё после первого попадания в радиус
    чекпоинта — CMA-ES эти "хвостовые" тики никак не оптимизирует, это
    случайный шум из финальной популяции. При проигрывании на реальном
    сервере этот шум продолжает двигать бота дальше и может увести его за
    пределы извлечённого патча коллизии (в пустоту, если карта состоит из
    отдельных курсов — как bhop_monster_jam). Без явного "стоп" после
    чекпоинта отправлять этот хвост в inputs.txt бессмысленно и опасно.
    """
    target = np.array(checkpoint["position"], dtype=float)
    radius = float(checkpoint["radius"])
    result = run_simulation(initial_state, cmds, consts, sim_cli_path, collision_path)
    for state in result["trajectory"]:
        pos = np.array(state["position"], dtype=float)
        if float(np.linalg.norm(pos - target)) <= radius:
            return cmds[: state["tick"]]
    return cmds  # чекпоинт не достигнут (например, при ручном --segment без оптимизации)


def optimize_segment(
    initial_state: dict,
    checkpoint: dict,
    consts: dict | None,
    sim_cli_path: Path,
    tick_interval: float,
    collision_path: Path | None = None,
) -> list[dict]:
    if cma is None:
        raise RuntimeError("Установите зависимости: pip install -r requirements.txt")

    ticks = int(checkpoint.get("max_ticks", DEFAULT_TICKS_PER_SEGMENT))
    dim = ticks * PARAMS_PER_TICK
    x0 = np.zeros(dim)
    sigma0 = 0.5

    workers = os.cpu_count() or 1
    es = cma.CMAEvolutionStrategy(x0, sigma0)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        while not es.stop():
            population = es.ask()
            fitnesses = list(
                pool.map(
                    candidate_fitness,
                    population,
                    [initial_state] * len(population),
                    [checkpoint] * len(population),
                    [consts] * len(population),
                    [sim_cli_path] * len(population),
                    [tick_interval] * len(population),
                    [collision_path] * len(population),
                )
            )
            es.tell(population, fitnesses)
            es.disp()

    print(f"лучшее значение метрики: {es.result.fbest:.4f}", file=sys.stderr)

    cmds = cmds_from_vector(es.result.xbest)
    return truncate_at_checkpoint(
        cmds, initial_state, checkpoint, consts, sim_cli_path, collision_path
    )


def write_inputs_txt(cmds: list[dict], path: str) -> None:
    """Формат, который читает sourcemod-bot/scripting/tas_playback.sp —
    построчно "forward side yaw pitch jump duck" (см. sourcemod-bot/README.md).

    jump держится импульсом через тик (True,False,True,False,...), а не
    постоянным True, как в cmds для sim_cli. simulator/ прыгает заново
    на каждом тике с on_ground=true и jump=true без всякого отслеживания
    "уже в прыжке" — но реальный движок (CGameMovement::CheckJumpButton)
    требует НОВОЕ нажатие: если jump был выставлен и на предыдущем тике
    тоже, прыжок блокируется, и постоянно зажатый jump прыгает только
    один раз в жизни бота (проверено на живом сервере). Полёт между
    приземлениями всегда длится больше одного тика, так что импульс через
    тик гарантированно застаёт следующее приземление со "свежим" jump.
    """
    with open(path, "w", encoding="ascii") as f:
        for i, cmd in enumerate(cmds):
            jump = cmd["jump"] and (i % 2 == 0)
            f.write(
                f"{cmd['forward_move']:.6f} {cmd['side_move']:.6f} "
                f"{cmd['mouse_yaw_delta']:.6f} {cmd['mouse_pitch_delta']:.6f} "
                f"{int(jump)} {int(cmd['duck'])}\n"
            )


def write_start_txt(initial_state: dict, path: str) -> None:
    """Формат data/tas_playback/start.txt для tas_playback.sp — одна
    строка "x y z yaw pitch", читается при sm_tas_spawn с консоли/RCON.
    """
    pos = initial_state["position"]
    yaw = initial_state.get("view_yaw", 0.0)
    pitch = initial_state.get("view_pitch", 0.0)
    with open(path, "w", encoding="ascii") as f:
        f.write(f"{pos[0]:.6f} {pos[1]:.6f} {pos[2]:.6f} {yaw:.6f} {pitch:.6f}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoints_file")
    parser.add_argument("--segment", type=int, default=0)
    parser.add_argument("-o", "--output", default="inputs.json")
    parser.add_argument(
        "--txt-output",
        help="Также экспортировать в построчный формат для "
        "sourcemod-bot/scripting/tas_playback.sp (inputs.txt)",
    )
    parser.add_argument(
        "--start-output",
        help="Также записать стартовую точку сегмента в формат "
        "data/tas_playback/start.txt для sourcemod-bot/ (нужен для "
        "sm_tas_spawn с консоли сервера/RCON, без живого клиента)",
    )
    parser.add_argument(
        "--consts-file",
        help="JSON с константами стенда (server.cfg) для калибровки — "
        "см. server/server.cfg.example",
    )
    parser.add_argument(
        "--collision-file",
        help="collision.json из bsp-parser/ (геометрия карты). Без него "
        "simulator/ считает мир плоским полом.",
    )
    args = parser.parse_args()

    with open(args.checkpoints_file, encoding="utf-8") as f:
        data = json.load(f)

    initial_state = data["start"]
    checkpoint = data["checkpoints"][args.segment]

    consts = None
    if args.consts_file:
        with open(args.consts_file, encoding="utf-8") as f:
            consts = json.load(f)
    tick_interval = (consts or {}).get("tick_interval", 1.0 / 66.0)

    collision_path = Path(args.collision_file) if args.collision_file else None

    try:
        sim_cli_path = find_sim_cli()
        cmds = optimize_segment(
            initial_state, checkpoint, consts, sim_cli_path, tick_interval, collision_path
        )
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"Ещё не готово: {exc}", file=sys.stderr)
        return 1

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(cmds, f, indent=2)

    if args.txt_output:
        write_inputs_txt(cmds, args.txt_output)

    if args.start_output:
        write_start_txt(initial_state, args.start_output)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
