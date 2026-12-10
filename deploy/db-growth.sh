#!/usr/bin/env bash
# Report CallerID_API registry growth so disk usage never surprises you.
#
# Install as a cron job (runs daily at 04:00):
#   echo "0 4 * * * root /opt/callerid-api/deploy/db-growth.sh >> /var/log/callerid-growth.log 2>&1" \
#       > /etc/cron.d/callerid-api-growth
#
# Env overrides: CID_DB_PATH, WARN_SIZE_MB (default 5120 = 5 GB), WARN_DISK_PCT (default 15).
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/callerid-api.env}"
if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

DB="${CID_DB_PATH:-/var/lib/callerid-api/callerid.db}"
WARN_SIZE_MB="${WARN_SIZE_MB:-5120}"
WARN_DISK_PCT="${WARN_DISK_PCT:-15}"

if [[ ! -f "$DB" ]]; then
    echo "No database at $DB" >&2
    exit 1
fi

q() { sqlite3 "$DB" "$1"; }

now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
rows="$(q "SELECT COUNT(*) FROM numbers;")"
added_24h="$(q "SELECT COUNT(*) FROM numbers WHERE created_at >= strftime('%s','now')-86400;")"
added_prev="$(q "SELECT COUNT(*) FROM numbers WHERE created_at >= strftime('%s','now')-172800 AND created_at < strftime('%s','now')-86400;")"
size="$(stat -c %s "$DB")"
wal="$(stat -c %s "$DB-wal" 2>/dev/null || echo 0)"
total=$((size + wal))
total_mb=$((total / 1024 / 1024))
bpr=$(( rows > 0 ? total / rows : 0 ))
disk_pct="$(df --output=pcent "$(dirname "$DB")" | tail -1 | tr -dc '0-9')"
disk_avail="$(df -h --output=avail "$(dirname "$DB")" | tail -1 | tr -d ' ')"
statuses="$(q "SELECT group_concat(state || '=' || n, ' ') FROM (SELECT state, COUNT(*) n FROM numbers GROUP BY state);")"

echo "[$now] rows=$rows added_24h=$added_24h added_prev24h=$added_prev total=${total_mb}MB (db=$((size/1024/1024))MB wal=$((wal/1024/1024))MB) bytes_per_row=$bpr disk_used=${disk_pct}% disk_avail=$disk_avail"
echo "  status: $statuses"

if (( total_mb > WARN_SIZE_MB )); then
    echo "WARNING: registry is ${total_mb}MB, above ${WARN_SIZE_MB}MB threshold" >&2
fi
if (( disk_pct > 100 - WARN_DISK_PCT )); then
    echo "WARNING: disk ${disk_pct}% used; less than ${WARN_DISK_PCT}% free" >&2
fi
