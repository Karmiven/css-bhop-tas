# server

Установка приватного dedicated-сервера CS:S. Полный пошаговый гайд — в
[`INSTALL.md`](../INSTALL.md) в корне репозитория, здесь только то, что
специфично для этой папки.

## setup_steamcmd.sh

```bash
./setup_steamcmd.sh
```

Рассчитан на Linux (Debian/Ubuntu, x86_64) — типичный случай для
VPS/Proxmox. Ставит SteamCMD и качает CS:S dedicated server (app id
232330) анонимной загрузкой, Steam-аккаунт не нужен. Требует 32-битный
рантайм даже на 64-битном хосте — скрипт сам проверит и подскажет,
что поставить, если чего-то не хватает.

Для Windows — команды в `INSTALL.md`, там же steamcmd.exe.

## server.cfg.example

Пример конфига стенда — `sv_enablebunnyhopping`, порт, `rcon_password`
и т.д. Скопировать в `<сервер>/cstrike/cfg/server.cfg` и подставить свои
значения (CS:S использует папку мода `cstrike/`, не `csgo/` — это
CS:GO).
