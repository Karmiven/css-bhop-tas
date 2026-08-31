"""Локальный дашборд прогресса RL-обучения. Собирает данные напрямую с
файловой системы всех инстансов (runs.csv, state.txt) и из status.json
тренера — единая точка сбора вместо прямого общения инстансов друг с
другом (каждый инстанс изолирован и знает только про себя, координировать
их нечем и незачем: агент общий, а вот прогресс по конкретному забегу —
только у того сервера, что его прогнал).
"""
import csv
import http.server
import json
import re
import socketserver
import subprocess
import sys
import time
from pathlib import Path

SERVER_HOST = "192.168.80.1"

RL_DIR = Path(__file__).resolve().parent.parent
STATUS_PATH = RL_DIR / "status.json"
STATIC_DIR = Path(__file__).resolve().parent / "static"
INSTANCES_ROOT = Path(r"D:\Code Vibe\CSS_TAS\css-server\instances")

PORT = 8090

# Если state.txt не обновлялся дольше этого — считаем инстанс офлайн, а не
# "бежит" по последней когда-то записанной строке. Плагин пишет раз в
# CONTROL_STRIDE тиков (~60мс при 66 tick/s), так что 15с — щедрый запас
# даже с учётом пауз при самовосстановлении сервера, но ловит реальный
# даунтайм быстро.
OFFLINE_THRESHOLD = 15.0


def discover_instances() -> list[dict]:
    """Сканирует instances/srv* на диске вместо жёстко зашитого списка —
    новые srv7..srvN подхватываются сами, без правки кода дашборда."""
    instances = []
    if not INSTANCES_ROOT.exists():
        return instances
    for d in INSTANCES_ROOT.iterdir():
        if not d.is_dir():
            continue
        m = re.fullmatch(r"srv(\d+)", d.name)
        if not m:
            continue
        idx = int(m.group(1))
        data_dir = d / "cstrike" / "addons" / "sourcemod" / "data" / "tas_rl"
        if not data_dir.exists():
            continue  # инстанс существует, но RL-плагин на нём ни разу не запускался
        instances.append(dict(idx=idx, hostport=27020 + idx))
    # iterdir() сортирует "srv10" раньше "srv2" как строку — сортируем по
    # числовому idx, чтобы карточки на дашборде шли по порядку.
    instances.sort(key=lambda i: i["idx"])
    return instances


# Реальный игровой/RCON-порт инстанса не всегда совпадает с тем, что
# прописан в server.cfg (hostport) — известный, не до конца понятый баг
# сдвига портов при параллельном запуске нескольких инстансов (см. env.py:
# discover_rcon_port). Для кнопки "подключиться" нужен именно фактический
# порт, иначе steam://connect просто не достучится. Опрашиваем ОДНИМ
# вызовом PowerShell все инстансы разом (не по одному — иначе на каждый
# опрос дашборда уходило бы по секунде на инстанс) и кешируем ненадолго.
_port_cache: dict[int, int] = {}
_port_cache_at = 0.0
PORT_CACHE_TTL = 10.0

_PORT_DISCOVERY_PS = (
    "Get-CimInstance Win32_Process -Filter \"Name='srcds.exe'\" | ForEach-Object {"
    " $port = (Get-NetTCPConnection -OwningProcess $_.ProcessId -State Listen "
    " -ErrorAction SilentlyContinue | Where-Object { $_.LocalAddress -eq '" + SERVER_HOST + "' })."
    "LocalPort; \"$($_.CommandLine)|$port\" }"
)


def _refresh_port_cache() -> None:
    global _port_cache_at
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PORT_DISCOVERY_PS],
            capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        _port_cache_at = time.time()  # не долбить PowerShell каждый запрос, если он сам подвис
        return
    for line in result.stdout.splitlines():
        m = re.search(r"srv(\d+)\\srcds\.exe.*\|(\d+)", line)
        if m:
            _port_cache[int(m.group(1))] = int(m.group(2))
    _port_cache_at = time.time()


def get_actual_port(idx: int):
    if time.time() - _port_cache_at > PORT_CACHE_TTL:
        _refresh_port_cache()
    return _port_cache.get(idx)


def _instance_data_dir(idx: int) -> Path:
    return INSTANCES_ROOT / f"srv{idx}" / "cstrike" / "addons" / "sourcemod" / "data" / "tas_rl"


def _read_runs(idx: int) -> list[dict]:
    path = _instance_data_dir(idx) / "runs.csv"
    if not path.exists():
        return []
    runs = []
    try:
        with open(path, "r", encoding="ascii", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 3:
                    continue
                run = {
                    "id": int(row[0]),
                    "ticks": int(row[1]),
                    "seconds": float(row[2]),
                    "instance": idx,
                }
                if len(row) >= 5:
                    run["timestamp"] = int(row[3])
                    run["hostport"] = int(row[4])
                if len(row) >= 6:
                    run["bot_name"] = row[5]
                runs.append(run)
    except (OSError, ValueError):
        pass
    return runs


def _read_state(idx: int):
    path = _instance_data_dir(idx) / "state.txt"
    if not path.exists():
        return None
    try:
        mtime = path.stat().st_mtime
        with open(path, "r", encoding="ascii") as f:
            line = f.readline().strip()
        parts = line.split(",")
        if len(parts) < 11:
            return None
        return {
            "seq": int(parts[0]),
            "tick": int(parts[1]),
            "pos_y": float(parts[3]),
            "reason": int(parts[10]),
            "mtime": mtime,
            "bot_name": parts[11] if len(parts) >= 12 else None,
        }
    except (OSError, ValueError, PermissionError):
        return None


def _read_status() -> dict:
    if not STATUS_PATH.exists():
        return {}
    try:
        return json.loads(STATUS_PATH.read_text())
    except (OSError, ValueError):
        return {}


# START_Y/FINISH_Y — см. env.py и tas_rl_control.sp, дублируем константой
# здесь, чтобы дашборд не тянул зависимость на rl/env.py (gymnasium и т.д.
# не нужны для чтения пары чисел из файла).
START_Y = -8850.0
FINISH_Y = 8208.0
COURSE_LEN = FINISH_Y - START_Y

# Тот же список, что в tas_rl_control.sp (g_BotNames) — используется только
# как фолбэк для офлайн-инстанса, у которого ещё нет ни одной живой строки
# state.txt с реальным именем. Источник истины — сам файл сервера.
BOT_NAMES = ["Turbo", "Nitro", "Rocket", "Blitz", "Comet",
             "Zoomer", "Warp", "Flash", "Momentum", "Vortex"]


def _fallback_bot_name(idx: int) -> str:
    i = idx - 1
    if 0 <= i < len(BOT_NAMES):
        return BOT_NAMES[i]
    return f"Bhopper-{idx}"


def build_data() -> dict:
    now = time.time()
    instances = discover_instances()
    all_runs = []
    live = {}
    for inst in instances:
        idx = inst["idx"]
        inst["name"] = _fallback_bot_name(idx)
        inst["actual_port"] = get_actual_port(idx)
        all_runs.extend(_read_runs(idx))

        st = _read_state(idx)
        online = st is not None and (now - st["mtime"]) < OFFLINE_THRESHOLD
        if st is not None:
            progress = max(0.0, min(1.0, (st["pos_y"] - START_Y) / COURSE_LEN))
            live[idx] = {
                "tick": st["tick"], "progress": progress, "reason": st["reason"], "online": online,
                "name": st["bot_name"] or inst["name"],
            }
            if st["bot_name"]:
                inst["name"] = st["bot_name"]
        else:
            live[idx] = {"tick": 0, "progress": 0.0, "reason": None, "online": False, "name": inst["name"]}

    all_runs.sort(key=lambda r: r.get("timestamp", 0))

    best_per_instance = {}
    for r in all_runs:
        idx = r["instance"]
        if idx not in best_per_instance or r["seconds"] < best_per_instance[idx]["seconds"]:
            best_per_instance[idx] = r

    leaderboard = sorted(all_runs, key=lambda r: r["seconds"])[:20]
    history = list(reversed(all_runs))  # все забеги, новые сверху

    # "Прогресс во времени" — лучший результат на момент каждого нового финиша,
    # для графика "как улучшался рекорд". Без timestamp (старые записи до
    # добавления колонки) в серию не попадают — график начнётся с первой
    # записи, где он есть.
    progress_series = []
    best_so_far = None
    for r in all_runs:
        if "timestamp" not in r:
            continue
        if best_so_far is None or r["seconds"] < best_so_far:
            best_so_far = r["seconds"]
            progress_series.append({"timestamp": r["timestamp"], "best_seconds": best_so_far})

    ten_min_ago = now - 600
    finishes_last_10min = sum(1 for r in all_runs if r.get("timestamp", 0) >= ten_min_ago)

    return {
        "now": now,
        "server_host": SERVER_HOST,
        "training": _read_status(),
        "instances": instances,
        "live": live,
        "total_finishes": len(all_runs),
        "finishes_last_10min": finishes_last_10min,
        "best_overall": min(all_runs, key=lambda r: r["seconds"]) if all_runs else None,
        "best_per_instance": best_per_instance,
        "leaderboard": leaderboard,
        "history": history,
        "progress_series": progress_series,
    }


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def do_GET(self):
        if self.path == "/api/data":
            body = json.dumps(build_data()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def log_message(self, format, *args):
        pass  # не засорять консоль — не для отладки протокола, а для просмотра


def main():
    with socketserver.ThreadingTCPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"[dashboard] слушаю на http://0.0.0.0:{PORT}", file=sys.stderr)
        httpd.serve_forever()


if __name__ == "__main__":
    main()
