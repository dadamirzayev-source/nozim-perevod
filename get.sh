#!/bin/bash
# Установка / обновление бота НОЗИМа одной командой (скачивает код с GitHub).
set -e
DIR=/opt/nozim-perevod
REPO=https://github.com/dadamirzayev-source/nozim-perevod.git

echo "=== Скачиваю код с GitHub ==="
export DEBIAN_FRONTEND=noninteractive
command -v git >/dev/null || { apt-get update -qq; apt-get install -y -qq git >/dev/null; }

if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch -q origin main
  git -C "$DIR" reset -q --hard origin/main
elif [ -d "$DIR" ]; then
  # старая установка без git: сохраняем настройки и базу
  TMP=$(mktemp -d)
  cp -a "$DIR/.env" "$DIR"/perevod.db "$DIR/uploads" "$DIR/backups" "$TMP"/ 2>/dev/null || true
  mv "$DIR" "$DIR.old-$(date +%Y%m%d-%H%M%S)"
  git clone -q "$REPO" "$DIR"
  cp -a "$TMP"/. "$DIR"/ 2>/dev/null || true
  rm -rf "$TMP"
else
  git clone -q "$REPO" "$DIR"
fi

bash "$DIR/install.sh"
