# sourcemod-bot

Два плагина, оба крутятся на fake client'е (боте без человека за
клавиатурой).

## tas_rl_control.sp

Основной плагин — управляет ботом в реальном времени по командам от
RL-агента (`rl/`). На каждом контрольном тике (раз в 4 игровых тика)
пишет текущее состояние бота (позиция, скорость, угол обзора) в файл и
читает оттуда же действие агента — подробности и почему именно файл, а
не сокет, в README корня репозитория.

Команды (нужны права `ADMFLAG_ROOT`, см. `INSTALL.md`):

- `sm_rl_reset` — телепортировать бота на старт (`data/tas_rl/start.txt`),
  начать новый эпизод
- `sm_rl_stop` — кикнуть бота
- `sm_rl_top [n]` — топ-N забегов этого сервера по времени
- `sm_rl_replay <id>` — проиграть сохранённый забег через `tas_playback.sp`

Финиш каждого забега (успешный, упавший или по таймауту) пишется в
`data/tas_rl/runs.csv`, полные инпуты успешных — в
`data/tas_rl/replays/run_<id>.txt`.

## tas_playback.sp

Проигрывает заранее записанную последовательность инпутов на fake
client — как для реплеев из `sm_rl_replay`, так и вручную
(`sm_tas_spawn`, читает `data/tas_playback/inputs.txt`). Умеет спавнить
сразу несколько ботов одновременно (`sm_tas_spawn_multi <count>`) —
пригодилось смотреть, как разные забеги выглядят рядом друг с другом.

Формат `inputs.txt` — одна строка на тик:

```
<forward_move> <side_move> <mouse_yaw_delta> <mouse_pitch_delta> <jump 0|1> <duck 0|1>
```

## Сборка

`spcomp` ищет инклюды (`sourcemod.inc`, `sdktools.inc`, `cstrike.inc`)
рядом с собой — проще всего собирать прямо из
`<сервер>/cstrike/addons/sourcemod/scripting/`:

```bash
cp scripting/*.sp <сервер>/cstrike/addons/sourcemod/scripting/
cd <сервер>/cstrike/addons/sourcemod/scripting/
./spcomp.exe tas_rl_control.sp -o tas_rl_control.smx
./spcomp.exe tas_playback.sp -o tas_playback.smx
```

Готовые `.smx` — в `<сервер>/cstrike/addons/sourcemod/plugins/`.
