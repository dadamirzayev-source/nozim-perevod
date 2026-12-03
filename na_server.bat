@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Загрузка бота НОЗИМа на сервер ===
echo.
set /p IP=Введите IP-адрес сервера:
echo.
echo Сервер будет спрашивать пароль root (при вводе символы не видны - это нормально).
echo Если спросит "Are you sure you want to continue connecting" - напишите yes
echo.
ssh root@%IP% "mkdir -p /opt/nozim-perevod"
set FILES=bot.py common.py db.py panel_api.py web.py requirements.txt .env.example README.md install.sh
if exist .env set FILES=%FILES% .env
if exist assetlinks.json set FILES=%FILES% assetlinks.json
scp %FILES% root@%IP%:/opt/nozim-perevod/
scp -r static deploy root@%IP%:/opt/nozim-perevod/
ssh -t root@%IP% "sed -i 's/\r$//' /opt/nozim-perevod/install.sh /opt/nozim-perevod/deploy/*.sh && bash /opt/nozim-perevod/install.sh"
echo.
pause
