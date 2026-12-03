#!/bin/sh
# Ежедневная копия базы. Добавьте в cron:  0 3 * * * /opt/nozim-perevod/deploy/backup.sh
cd /opt/nozim-perevod || exit 1
mkdir -p backups
sqlite3 perevod.db ".backup 'backups/perevod-$(date +%F).db'" 2>/dev/null || cp perevod.db "backups/perevod-$(date +%F).db"
find backups -name 'perevod-*.db' -mtime +30 -delete
