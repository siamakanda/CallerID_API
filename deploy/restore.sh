#!/usr/bin/env bash
# Restore a CallerID_API backup produced by deploy/backup.sh.
#
#   sudo bash deploy/restore.sh /var/backups/callerid-api/callerid-YYYYmmdd-HHMMSS.db.gz
#
# Stops the service, verifies the backup, swaps it in, and restarts only on success.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/callerid-api}"
SERVICE_NAME="${SERVICE_NAME:-callerid-api}"
SERVICE_USER="${SERVICE_USER:-callerid}"
DB="${CID_DB_PATH:-/var/lib/callerid-api/callerid.db}"

[[ ${EUID:-1} -eq 0 ]] || { echo "Run as root." >&2; exit 1; }
[[ $# -eq 1 && -f "$1" ]] || { echo "Usage: $0 <backup.db.gz>" >&2; exit 1; }

SRC="$1"
WORK="$(mktemp "${DB}.restore.XXXXXX")"
trap 'rm -f "$WORK"' EXIT

if [[ "$SRC" == *.gz ]]; then
    gunzip -c "$SRC" > "$WORK"
else
    cp "$SRC" "$WORK"
fi

CHECK="$(sqlite3 "$WORK" 'PRAGMA quick_check;')"
if [[ "$CHECK" != "ok" ]]; then
    echo "Restore aborted: backup failed integrity check: $CHECK" >&2
    exit 1
fi

echo "Stopping ${SERVICE_NAME}"
systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true

install -o "$SERVICE_USER" -g "$SERVICE_USER" -m 600 "$WORK" "$DB"
rm -f "$DB-wal" "$DB-shm"

echo "Starting ${SERVICE_NAME}"
systemctl start "${SERVICE_NAME}.service"
sleep 2
systemctl is-active --quiet "${SERVICE_NAME}.service" || {
    echo "Service failed to start; inspect journalctl -u ${SERVICE_NAME}" >&2
    exit 1
}
echo "Restore complete: $DB"
