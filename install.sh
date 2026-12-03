#!/bin/bash
# Установка бота НОЗИМа на сервер (Ubuntu/Debian). Запускается из na_server.bat.
set -e
DIR=/opt/nozim-perevod
cd "$DIR"

echo "=== Установка программ ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv sqlite3 >/dev/null
echo "=== Программы для проверки чеков (распознавание текста, QR) ==="
apt-get install -y -qq tesseract-ocr tesseract-ocr-rus zbar-tools poppler-utils >/dev/null || echo "!!! Не удалось установить программы проверки чеков"
apt-get install -y -qq tesseract-ocr-uzb tesseract-ocr-uzb-cyrl >/dev/null 2>&1 || true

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

# ---------- приложение НОЗИМа (панель для APK) ----------
NEW_PW=""
if ! grep -qE '^PANEL_PASSWORD=.{8,}' .env; then
  NEW_PW=$(tr -dc 'A-HJ-NP-Za-km-z2-9' </dev/urandom | head -c 10)
  grep -q '^PANEL_PASSWORD=' .env && sed -i "s|^PANEL_PASSWORD=.*|PANEL_PASSWORD=$NEW_PW|" .env || echo "PANEL_PASSWORD=$NEW_PW" >> .env
fi
grep -q '^PANEL_HOST=' .env || echo "PANEL_HOST=127.0.0.1" >> .env
grep -q '^PANEL_PORT=' .env || echo "PANEL_PORT=8080" >> .env
if ! grep -qE '^PANEL_DOMAIN=.+' .env; then
  PUBIP=$(curl -4 -s --max-time 6 https://api.ipify.org || true)
  [ -n "$PUBIP" ] || PUBIP=$(hostname -I | awk '{print $1}')
  sed -i '/^PANEL_DOMAIN=/d' .env
  echo "PANEL_DOMAIN=${PUBIP//./-}.sslip.io" >> .env
fi
DOMAIN=$(grep '^PANEL_DOMAIN=' .env | cut -d= -f2-)

echo "=== Автозапуск ==="
cp deploy/perevod.service /etc/systemd/system/perevod.service
chmod +x deploy/backup.sh
( crontab -l 2>/dev/null | grep -v nozim-perevod/deploy/backup.sh; echo "0 3 * * * $DIR/deploy/backup.sh" ) | crontab -
systemctl daemon-reload
systemctl enable perevod >/dev/null 2>&1
systemctl restart perevod
sleep 4

# ---------- HTTPS для приложения (Caddy) ----------
echo "=== HTTPS для приложения: $DOMAIN ==="
BUSY=$(ss -ltnp 2>/dev/null | grep -E ':(80|443)\s' | grep -v caddy || true)
if [ -n "$BUSY" ]; then
  echo "!!! Порты 80/443 заняты другой программой — HTTPS не настроен:"; echo "$BUSY"
else
  if ! command -v caddy >/dev/null; then
    apt-get install -y -qq caddy >/dev/null 2>&1 || {
      apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg >/dev/null
      curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
      curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
      apt-get update -qq && apt-get install -y -qq caddy >/dev/null
    }
  fi
  mkdir -p /etc/caddy
  printf '%s {\n    encode gzip\n    reverse_proxy 127.0.0.1:8080\n}\n' "$DOMAIN" > /etc/caddy/nozim.caddy
  if [ ! -f /etc/caddy/Caddyfile ] || grep -q '/usr/share/caddy' /etc/caddy/Caddyfile; then
    echo "import /etc/caddy/nozim.caddy" > /etc/caddy/Caddyfile
  elif ! grep -q 'nozim.caddy' /etc/caddy/Caddyfile; then
    echo "import /etc/caddy/nozim.caddy" >> /etc/caddy/Caddyfile
  fi
  command -v ufw >/dev/null && ufw status | grep -q active && { ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null; }
  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl restart caddy
fi

if [ -n "$NEW_PW" ]; then
  TOKEN=$(grep '^BOT_TOKEN=' .env | cut -d= -f2-); AID=$(grep '^ADMIN_ID=' .env | cut -d= -f2-)
  curl -s --max-time 10 "https://api.telegram.org/bot$TOKEN/sendMessage" --data-urlencode "chat_id=$AID" \
    --data-urlencode "text=📱 Приложение НОЗИМа: https://$DOMAIN
🔑 Пароль для первого входа: $NEW_PW
После входа задайте PIN-код. Сообщение лучше удалить." >/dev/null || true
fi

if systemctl is-active --quiet perevod; then
  echo
  echo "=============================================="
  echo " ГОТОВО! Бот работает. Откройте его в Telegram и нажмите /start"
  echo " Приложение: https://$DOMAIN"
  [ -n "$NEW_PW" ] && echo " Пароль приложения отправлен НОЗИМу в Telegram."
  echo "=============================================="
else
  echo
  echo "!!! Бот не запустился. Последние сообщения:"
  journalctl -u perevod -n 30 --no-pager
fi
