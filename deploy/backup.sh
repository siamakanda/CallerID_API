#!/usr/bin/env bash
# Consistent SQLite backup for CallerID_API. Safe to run while the service is live.
#
# Install as a cron job (runs daily at 03:15):
#   echo "15 3 * * * root /opt/callerid-api/deploy/backup.sh" > /etc/cron.d/callerid-api-backup
#
# Restore:
#   systemctl stop callerid-api
#   gunzip -c /var/backups/callerid-api/callerid-<stamp>.db.gz > /var/lib/callerid-api/callerid.db
#   rm -f /var/lib/callerid-api/callerid.db-wal /var/lib/callerid-api/callerid.db-shm
#   chown callerid:callerid /var/lib/callerid-api/callerid.db
#   chmod 600 /var/lib/callerid-api/callerid.db
#   systemctl start callerid-api
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/callerid-api.env}"
if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

DB="${CID_DB_PATH:-/var/lib/callerid-api/callerid.db}"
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
chmod 600 "$TARGET"

# A backup nobody verified is not a backup.
CHECK="$(sqlite3 "$TARGET" 'PRAGMA quick_check;')"
if [[ "$CHECK" != "ok" ]]; then
    echo "Backup integrity check failed: $CHECK" >&2
    rm -f "$TARGET"
    exit 1
fi

gzip -f "$TARGET"
chmod 600 "$TARGET.gz"

# Prune old backups, including pre-migration snapshots from linux_deploy.sh.
find "$BACKUP_DIR" -name 'callerid-*.db.gz' -mtime "+$KEEP_DAYS" -delete
find "$BACKUP_DIR" -name 'pre-migration-*.db' -mtime "+$KEEP_DAYS" -delete

echo "Backup written: $TARGET.gz"
