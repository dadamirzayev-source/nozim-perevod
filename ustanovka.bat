@echo off
cd /d "%~dp0"
for %%I in ("%~dp0.") do set FOLDER=%%~nxI
echo ==========================================
echo   USTANOVKA BOTA NOZIMA NA SERVER
echo ==========================================
echo.
set /p IP=1) IP servera:
set /p TOKEN=2) TOKEN bota (ot BotFather, pravaya knopka = vstavit):
set /p MYID=3) Telegram ID Nozima (ot userinfobot):
(
echo BOT_TOKEN=%TOKEN%
echo ADMIN_ID=%MYID%
echo TZ_OFFSET=5
echo DB_PATH=perevod.db
) > .env
cd ..
set D=/tmp/nz%RANDOM%%RANDOM%
echo.
echo Seychas 2 raza sprosyat PAROL servera (simvoly ne vidny - eto normalno).
echo Esli sprosyat yes/no - napishite yes
echo.
scp -r "%FOLDER%" root@%IP%:%D%
ssh -t root@%IP% "mkdir -p /opt/nozim-perevod && cp -r %D%/. /opt/nozim-perevod/ && rm -rf %D% && sed -i 's/\r$//' /opt/nozim-perevod/install.sh /opt/nozim-perevod/deploy/*.sh /opt/nozim-perevod/.env && bash /opt/nozim-perevod/install.sh"
del "%FOLDER%\.env" 2>nul
echo.
pause
