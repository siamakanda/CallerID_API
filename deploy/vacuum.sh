#!/usr/bin/env bash
# Off-peak SQLite compaction for CallerID_API.
#
# VACUUM rewrites the database and reclaims free pages left by updates/deletes. It is safe to
# run while the service is live (busy_timeout makes it wait for the write lock), but it briefly
# blocks writes and needs free disk roughly equal to the database size, so run it off-peak.
#
# Install as a monthly cron job (1st of the month at 04:30):
#   echo "30 4 1 * * root /opt/callerid-api/deploy/vacuum.sh >> /var/log/callerid-vacuum.log 2>&1" \
#       > /etc/cron.d/callerid-api-vacuum
set -euo pipefail

DB="${CID_DB_PATH:-/var/lib/callerid-api/callerid.db}"
[[ -f "$DB" ]] || { echo "No database at $DB" >&2; exit 1; }

before="$(stat -c %s "$DB")"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] vacuum start size=$((before / 1024 / 1024))MB"

# optimize updates planner stats; VACUUM rebuilds compactly; the checkpoint truncates the WAL.
sqlite3 "$DB" "PRAGMA busy_timeout=60000; PRAGMA optimize; VACUUM; PRAGMA wal_checkpoint(TRUNCATE);"

after="$(stat -c %s "$DB")"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] vacuum done size=$((after / 1024 / 1024))MB reclaimed=$(((before - after) / 1024 / 1024))MB integrity=$(sqlite3 "$DB" 'PRAGMA quick_check;')"
