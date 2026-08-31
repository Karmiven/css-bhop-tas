# Установка

Рассчитано на приватный стенд — свой dedicated-сервер CS:S, который
никто, кроме тебя, не видит. Ниже — с нуля до работающего обучения.

## 1. SteamCMD и сам сервер

CS:S dedicated server качается анонимно, Steam-аккаунт не нужен.

**Linux** (обычно так и разворачивают на VPS/Proxmox):

```bash
./server/setup_steamcmd.sh
```

Скрипт ставит SteamCMD в `~/steamcmd`, качает CS:S dedicated server
(app id 232330) в `~/css-dedicated`. Серверу нужен 32-битный рантайм
даже на 64-битном хосте — скрипт сам это проверит и подскажет команду,
если чего-то не хватает.

**Windows**:

```powershell
mkdir steamcmd; cd steamcmd
Invoke-WebRequest -Uri "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip" -OutFile steamcmd.zip
Expand-Archive steamcmd.zip -DestinationPath .
.\steamcmd.exe +login anonymous +force_install_dir ..\css-dedicated +app_update 232330 validate +quit
```

## 2. Metamod:Source + SourceMod

Оба берутся с [alliedmodders.net](https://www.sourcemod.net/downloads.php)
— нужны сборки под CS:S (движок `orangebox`), не под CS:GO/CS2. Просто
распаковать архивы поверх `<сервер>/cstrike/` (CS:S использует папку
мода `cstrike/`, не `csgo/` — это CS:GO).

## 3. shavit-bhoptimer

Таймер/чекпоинты — сторонний проект,
[shavitush/bhoptimer](https://github.com/shavitush/bhoptimer). Ставится
так же, поверх `cstrike/addons/sourcemod/`. Нужен для зон старта/финиша
на карте (`sm_zone_create`) — их можно расставить прямо в игре,
подключившись админом.

Наши плагины (`tas_rl_control.sp`, `tas_playback.sp`) от shavit-таймера
не зависят и работают без него — таймер нужен только если хочешь ещё и
сверяться со "штатным" временем прохождения для реальных игроков.

## 4. Карта

Готовой карты в репозитории нет (не наша, лицензия неизвестна). Нужна
любая прямая bhop-трасса без развилок — курс из связки прыжков от
точки А до точки Б. Кинуть `.bsp` в `<сервер>/cstrike/maps/`.

Стартовая точка и направление (`data/tas_rl/start.txt` — формат
`x y z yaw pitch`) и финишная зона (`FINISH_Y` в `tas_rl_control.sp`)
сейчас захардкожены под конкретную карту — под свою придётся подставить
свои координаты (посмотреть в игре через `getpos` или аналог).

## 5. Права администратора

`<сервер>/cstrike/addons/sourcemod/configs/admins_simple.ini`:

```
"STEAM_ID_ТВОЕГО_АККАУНТА"    "z"    // полный доступ
```

Без этого команды `sm_rl_reset`, `sm_rl_top` и т.д. не сработают — они
зарегистрированы с `ADMFLAG_ROOT`.

## 6. Наши плагины

```bash
cd sourcemod-bot/scripting
spcomp.exe tas_rl_control.sp -o tas_rl_control.smx
spcomp.exe tas_playback.sp -o tas_playback.smx
```

`spcomp` лежит в `<сервер>/cstrike/addons/sourcemod/scripting/` —
проще всего собирать прямо оттуда (инклюды `sourcemod.inc`,
`sdktools.inc`, `cstrike.inc` он ищет рядом с собой). Готовые `.smx`
кладутся в `<сервер>/cstrike/addons/sourcemod/plugins/`.

## 7. server.cfg

Скопировать `server/server.cfg.example` в
`<сервер>/cstrike/cfg/server.cfg`, подставить свой `rcon_password`.
Если инстансов несколько на одной машине — у каждого свой `hostport`.

Запуск:

```bash
srcds.exe -console -game cstrike -tickrate 66 -port 27021 +map ИМЯ_КАРТЫ +exec server.cfg
```

(на Linux — `./srcds_run` с теми же аргументами).

## 8. Python-сторона

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install -r rl/requirements.txt
```

CUDA не нужна — см. `rl/requirements.txt`.

## 9. Прописать адреса серверов

В `rl/train_multi.py` (константа `INSTANCES`) и `rl/dashboard/server.py`
(`INSTANCES_ROOT`) — свои хост/порт/пароль rcon и путь к папке с
инстансами сервера. Дашборд сам сканирует диск на предмет новых
инстансов, а вот список для тренера собирать руками — там для каждого
нужен ещё и путь до `srcds.exe`, чтобы уметь его перезапускать
самостоятельно при падении.

Если инстанс один — просто оставить один элемент в списке, ничего
больше менять не надо (`SubprocVecEnv` прекрасно работает и с одним
воркером).

## 10. Запуск

```bash
python rl/train_multi.py       # обучение
python rl/dashboard/server.py  # дашборд, http://localhost:8090
```

Оба процесса гоняются на `while true` в шелле или под чем-то вроде
`systemd`/`pm2`/Task Scheduler, если хочется оставить это на ночь без
присмотра — сами по себе они переживают падение отдельного инстанса
сервера (см. `rl/env.py`), но не падение собственного процесса.
