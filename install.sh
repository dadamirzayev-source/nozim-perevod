#!/bin/bash
# Установка бота НОЗИМа на сервер (Ubuntu/Debian). Запускается из na_server.bat.
set -e
DIR=/opt/nozim-perevod
cd "$DIR"

echo "=== Установка программ ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv sqlite3 >/dev/null

echo "=== Установка библиотек ==="
[ -d venv ] || python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt

if grep -q 'ваш-токен' .env 2>/dev/null || ! grep -qE '^BOT_TOKEN=[0-9]+:' .env 2>/dev/null || ! grep -qE '^ADMIN_ID=[0-9]{5,}' .env; then
  echo
  echo "=== Первая настройка ==="
  read -rp "1) TOKEN бота (от @BotFather, вставить правой кнопкой мыши): " TOKEN </dev/tty
  read -rp "2) Telegram ID НОЗИМа (от @userinfobot): " AID </dev/tty
  PW=""
  TOKEN=$(echo "$TOKEN" | tr -d '[:space:]'); AID=$(echo "$AID" | tr -d '[:space:]')
  cp .env.example .env
  sed -i "s|^BOT_TOKEN=.*|BOT_TOKEN=$TOKEN|" .env
  sed -i "s|^ADMIN_ID=.*|ADMIN_ID=$AID|" .env
  sed -i "s|^PANEL_PASSWORD=.*|PANEL_PASSWORD=$PW|" .env
  chmod 600 .env
fi

echo "=== Автозапуск ==="
cp deploy/perevod.service /etc/systemd/system/perevod.service
chmod +x deploy/backup.sh
( crontab -l 2>/dev/null | grep -v nozim-perevod/deploy/backup.sh; echo "0 3 * * * $DIR/deploy/backup.sh" ) | crontab -
systemctl daemon-reload
systemctl enable perevod >/dev/null 2>&1
systemctl restart perevod
sleep 4

if systemctl is-active --quiet perevod; then
  echo
  echo "=============================================="
  echo " ГОТОВО! Бот работает. Откройте его в Telegram и нажмите /start"
  echo "=============================================="
else
  echo
  echo "!!! Бот не запустился. Последние сообщения:"
  journalctl -u perevod -n 30 --no-pager
fi
