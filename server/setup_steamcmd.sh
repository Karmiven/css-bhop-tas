#!/usr/bin/env bash
set -euo pipefail

# Установка SteamCMD + CS:S dedicated server (app id 232330) для
# Debian/Ubuntu x86_64. Не проверялось на реальной машине — сверить с
# актуальной документацией Valve (developer.valvesoftware.com/wiki/SteamCMD)
# перед использованием на боевом стенде.

STEAMCMD_DIR="${STEAMCMD_DIR:-$HOME/steamcmd}"
SERVER_DIR="${SERVER_DIR:-$HOME/css-dedicated}"

if [ "$(uname -s)" != "Linux" ]; then
    echo "Скрипт рассчитан на Linux (Debian/Ubuntu). Для другой ОС — см." \
         "инструкции Valve по SteamCMD для вашей платформы." >&2
    exit 1
fi

# CS:S dedicated server — 32-bit бинарник, нужен i386-рантайм даже на
# 64-bit хосте.
if ! dpkg --print-foreign-architectures 2>/dev/null | grep -q i386; then
    echo "Требуется 32-bit рантайм: sudo dpkg --add-architecture i386 && " \
         "sudo apt update && sudo apt install lib32gcc-s1 lib32stdc++6" >&2
    exit 1
fi

mkdir -p "$STEAMCMD_DIR" "$SERVER_DIR"

cd "$STEAMCMD_DIR"
curl -sqL "https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz" \
    -o steamcmd_linux.tar.gz
tar -xzf steamcmd_linux.tar.gz

# anonymous login работает для CS:S dedicated server без Steam-аккаунта.
./steamcmd.sh +login anonymous \
    +force_install_dir "$SERVER_DIR" \
    +app_update 232330 validate \
    +quit

echo
echo "Готово: $SERVER_DIR"
echo "Дальше: скопировать server.cfg.example в $SERVER_DIR/cstrike/cfg/server.cfg" \
     "и зафиксировать тикрейт запуска (-tickrate N) — см. README.md этой папки."
