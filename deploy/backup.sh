#!/usr/bin/env bash
# Consistent SQLite backup for CallerID_API. Safe to run while the service is live.
#
# Install as a cron job (runs daily at 03:15):
#   echo "15 3 * * * root /opt/callerid-api/deploy/backup.sh" > /etc/cron.d/callerid-api-backup
#
# Restore:
#   systemctl stop callerid-api
#   cp /var/backups/callerid-api/callerid-<stamp>.db /var/lib/callerid-api/callerid.db
#   rm -f /var/lib/callerid-api/callerid.db-wal /var/lib/callerid-api/callerid.db-shm
#   chown callerid:callerid /var/lib/callerid-api/callerid.db
#   systemctl start callerid-api
set -euo pipefail

DB="/var/lib/callerid-api/callerid.db"
BACKUP_DIR="/var/backups/callerid-api"
KEEP_DAYS=14

if [[ ! -f "$DB" ]]; then
    echo "No database at $DB" >&2
    exit 1
fi

install -d -m 700 "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$BACKUP_DIR/callerid-$STAMP.db"

# .backup produces a transactionally consistent copy without stopping the service.
sqlite3 "$DB" ".backup '$TARGET'"
gzip -f "$TARGET"

# Prune old backups.
find "$BACKUP_DIR" -name 'callerid-*.db.gz' -mtime "+$KEEP_DAYS" -delete

echo "Backup written: $TARGET.gz"
