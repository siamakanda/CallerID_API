#!/usr/bin/env bash
# One-shot Linux deployment for CallerID_API (Debian/Ubuntu).
#
#   sudo bash linux_deploy.sh
#   sudo DOMAIN=api.example.com bash linux_deploy.sh
#   sudo AUTH_REQUIRED=true bash linux_deploy.sh
#   sudo SKIP_TLS=1 bash linux_deploy.sh        # HTTP only, no certbot
#
# Run from the repository root. The script is idempotent: re-running updates the
# code, restarts the service and re-applies nginx/TLS. An existing
# /etc/callerid-api.env is preserved.
set -euo pipefail

# --- configuration (override with environment variables) ---------------------
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-/opt/callerid-api}"
DATA_DIR="${DATA_DIR:-/var/lib/callerid-api}"
SERVICE_NAME="${SERVICE_NAME:-callerid-api}"
SERVICE_USER="${SERVICE_USER:-callerid}"
ENV_FILE="${ENV_FILE:-/etc/callerid-api.env}"
DOMAIN="${DOMAIN:-cidapi.autovoiceintegration.com}"
APP_PORT="${APP_PORT:-5002}"
AUTH_REQUIRED="${AUTH_REQUIRED:-true}"
RATE_LIMIT_ENABLED="${RATE_LIMIT_ENABLED:-true}"
SKIP_TLS="${SKIP_TLS:-0}"
ALLOW_PLAINTEXT="${ALLOW_PLAINTEXT:-0}"

log() { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Only start the service on the success path; a failed partial deploy stays stopped.
DEPLOY_OK=0
trap 'if [[ "${DEPLOY_OK:-0}" -eq 1 ]]; then systemctl start "${SERVICE_NAME}.service" 2>/dev/null || true; fi' EXIT

# --- preconditions -----------------------------------------------------------
[[ ${EUID:-1} -eq 0 ]] || die "run as root: sudo bash linux_deploy.sh"
[[ -f "$SRC_DIR/callerid/app.py" ]] || die "run from the repo root (callerid/app.py not found)"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python 3.11+ is required by the application"

# --- 1. system packages ------------------------------------------------------
log "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv sqlite3 nginx certbot python3-certbot-nginx rsync >/dev/null

# --- 2. service user and directories ----------------------------------------
log "Creating service user and directories"
id -u "$SERVICE_USER" >/dev/null 2>&1 || \
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 750 "$DATA_DIR"

# --- 3. deploy the code ------------------------------------------------------
log "Stopping ${SERVICE_NAME} before syncing code"
systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true

log "Syncing code to $APP_DIR"
install -d "$APP_DIR"
rsync -a --delete \
    --exclude 'venv' --exclude '.venv' \
    --exclude '.env' --exclude '.env.*' \
    --exclude '.git' --exclude '.pytest_cache' --exclude '.ruff_cache' \
    --exclude '.mypy_cache' --exclude '__pycache__' --exclude '*.pyc' \
    "$SRC_DIR/" "$APP_DIR/"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"
# Cron executes these as root; keep them owned by root so the service user cannot modify them.
chown root:root "$APP_DIR"/deploy/*.sh
chmod 755 "$APP_DIR"/deploy/*.sh

# --- 4. virtualenv and dependencies -----------------------------------------
log "Creating virtualenv and installing dependencies"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip >/dev/null
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

"$APP_DIR/venv/bin/python" - <<'PY'
import sys
sys.path.insert(0, "/opt/callerid-api/vendor")
from did_intel.scraper import RoboKillerScraper  # noqa: F401
print("did_intel import OK")
PY

log "Installing list inspection CLI"
chmod +x "$APP_DIR/callerid-lists"
install -m 755 "$APP_DIR/callerid-lists" /usr/local/bin/callerid-lists

# --- 5. environment file -----------------------------------------------------
log "Configuring $ENV_FILE"
if [[ -f "$ENV_FILE" ]]; then
    echo "    $ENV_FILE already exists; leaving it untouched."
    echo "    (auth setting in the file: $(grep -E '^CID_API_KEY_REQUIRED=' "$ENV_FILE" || echo unset))"
else
    API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    umask 077
    cat > "$ENV_FILE" <<EOF
# CallerID_API environment configuration (generated $(date -u +%FT%TZ))
CID_HOST=127.0.0.1
CID_PORT=${APP_PORT}

# Authentication
CID_API_KEY_REQUIRED=${AUTH_REQUIRED}
CID_API_KEYS=${API_KEY}

# Rate limiting
CID_RATE_LIMIT_ENABLED=${RATE_LIMIT_ENABLED}
CID_RATE_LIMIT_RPS=10
CID_RATE_LIMIT_BURST=20

# Storage
CID_DB_PATH=${DATA_DIR}/callerid.db
CID_CSV_PATH=${APP_DIR}/callerid/data/filtered_providers.csv

# Registry maintenance (lists are permanent — nothing is pruned)
CID_MAINTENANCE_INTERVAL_SECONDS=300
CID_FAILED_ALERT_THRESHOLD=50
CID_FAILED_REQUEUE_AFTER_SECONDS=2592000

# Background checker
CID_BATCH_SIZE=100
CID_IDLE_SECONDS=5
CID_CPU_HIGH=75
CID_CPU_LOW=60
CID_CPU_SAMPLE_SECONDS=1
CID_STALE_CLAIM_SECONDS=900

# Hot-path enqueue buffer (requests never wait on SQLite)
CID_BUFFER_MAX=100000
CID_BUFFER_BATCH=1000

# SBC CDR sync (session login; leave username/password empty to disable)
CID_SWITCHPORTAL_URL=https://switchportal.instacall.digital
CID_SWITCHPORTAL_AUTH=session
CID_SWITCHPORTAL_USERNAME=
CID_SWITCHPORTAL_PASSWORD=
CID_SWITCHPORTAL_TOKEN=
CID_SWITCHPORTAL_PER_PAGE=100
CID_SWITCHPORTAL_DIRECTION=outbound
CID_SWITCHPORTAL_CUSTOMER_ID=
CID_SWITCHPORTAL_ANI_FIELD=src_number
CID_SWITCHPORTAL_RECORDS_KEY=rows
CID_CDR_PATH_WIRELESS=/api/admin/v1/cdrs/search
CID_CDR_PATH_DNO=/api/admin/v1/cdrs/search
CID_CDR_PATH_YOUMAIL=/api/admin/v1/cdrs/search
CID_CDR_PATH_PRIORITY=/api/admin/v1/cdrs/search
CID_CDR_SYNC_HOUR_UTC=7
CID_CDR_SYNC_DEADLINE_MINUTES=60
CID_CDR_CATCHUP_DAYS=1
CID_CDR_RETRY_MINUTES=15
CID_CDR_RETRY_ATTEMPTS=3
CID_CDR_RUN_MAX_MINUTES=180
CID_CDR_MAX_PAGES=10000
CID_CDR_MAX_INVALID_RATIO=0.5

# Upstream scraping
CID_RCK_RPS=5
CID_RCK_CONCURRENCY=30
CID_MAX_RETRIES=5
CID_BACKOFF_BASE_SECONDS=30
CID_BACKOFF_CAP_SECONDS=21600
EOF
    chmod 600 "$ENV_FILE"
    echo "    Generated $ENV_FILE (API key written to CID_API_KEYS)."
fi

# --- 6. systemd unit ---------------------------------------------------------
log "Installing systemd unit"
sed "s#/opt/callerid-api#${APP_DIR}#g; s#/var/lib/callerid-api#${DATA_DIR}#g; \
    s#callerid-api-alert#${SERVICE_NAME}-alert#g" \
    "$APP_DIR/deploy/callerid-api.service" > "/etc/systemd/system/${SERVICE_NAME}.service"
install -m 644 "$APP_DIR/deploy/callerid-api-alert@.service" \
    "/etc/systemd/system/${SERVICE_NAME}-alert@.service"
install -d "/etc/systemd/system/${SERVICE_NAME}.service.d"
cat > "/etc/systemd/system/${SERVICE_NAME}.service.d/home.conf" <<EOF
[Service]
Environment=HOME=${DATA_DIR}
EOF
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"

# --- 6b. pre-migration backup ------------------------------------------------
# The new build migrates number_registry -> numbers on first start. Keep a
# consistent snapshot so a failed migration can be rolled back.
DB_PATH="$(grep -E '^CID_DB_PATH=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- || true)"
DB_PATH="${DB_PATH:-$DATA_DIR/callerid.db}"
if [[ -f "$DB_PATH" ]]; then
    chown "$SERVICE_USER:$SERVICE_USER" "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm" 2>/dev/null || true
    chmod 600 "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm" 2>/dev/null || true
fi
BACKUP_FILE=""
if [[ -f "$DB_PATH" ]]; then
    BACKUP_DIR="/var/backups/callerid-api"
    install -d -m 750 "$BACKUP_DIR"
    BACKUP_FILE="$BACKUP_DIR/pre-migration-$(date +%Y%m%d-%H%M%S).db"
    log "Backing up $DB_PATH -> $BACKUP_FILE"
    sqlite3 "$DB_PATH" ".backup '$BACKUP_FILE'"
    chmod 600 "$BACKUP_FILE"
else
    log "No database at $DB_PATH yet; skipping pre-migration backup"
fi

systemctl restart "${SERVICE_NAME}.service"

log "Waiting for the service to become healthy"
HEALTHY=0
for _ in $(seq 1 180); do
    if curl -fsS "http://127.0.0.1:${APP_PORT}/health" >/dev/null 2>&1; then
        HEALTHY=1
        echo "    health OK"
        break
    fi
    sleep 1
done
if [[ "$HEALTHY" != "1" ]]; then
    systemctl status "${SERVICE_NAME}.service" --no-pager || true
    journalctl -u "${SERVICE_NAME}.service" -n 50 --no-pager || true
    if [[ -n "$BACKUP_FILE" ]]; then
        die "service did not become healthy. After stopping it, restore with: sqlite3 '$DB_PATH' \".restore '$BACKUP_FILE'\""
    fi
    die "service did not become healthy"
fi

if [[ -f "$DB_PATH" ]]; then
    log "Registry after migration"
    sqlite3 "$DB_PATH" "SELECT 'numbers=' || COUNT(*) FROM numbers;"
    sqlite3 "$DB_PATH" "SELECT 'legacy=' || COUNT(*) FROM number_registry_legacy;" 2>/dev/null || true
fi

# --- 7. nginx reverse proxy --------------------------------------------------
log "Configuring nginx for $DOMAIN"
mkdir -p /etc/nginx/snippets
{
    echo "# Cloudflare edge ranges (https://www.cloudflare.com/ips/)"
    for ip in $(curl -s --max-time 10 https://www.cloudflare.com/ips-v4 || true); do
        echo "set_real_ip_from $ip;"
    done
    for ip in $(curl -s --max-time 10 https://www.cloudflare.com/ips-v6 || true); do
        echo "set_real_ip_from $ip;"
    done
    echo "real_ip_header CF-Connecting-IP;"
} > /etc/nginx/snippets/cloudflare-realip.conf

# Match nginx to the application setting that is actually in the env file.
ENV_RATE_LIMIT="$(grep -E '^CID_RATE_LIMIT_ENABLED=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- || true)"
if [[ -n "$ENV_RATE_LIMIT" ]]; then
    RATE_LIMIT_ENABLED="$ENV_RATE_LIMIT"
fi

if [[ "$RATE_LIMIT_ENABLED" == "true" ]]; then
    LIMIT_ZONE="limit_req_zone \$binary_remote_addr zone=${SERVICE_NAME}:10m rate=20r/s;"
    LIMIT_REQ="        limit_req zone=${SERVICE_NAME} burst=40 nodelay;
        limit_req_status 429;"
else
    LIMIT_ZONE="# rate limiting disabled (RATE_LIMIT_ENABLED=false)"
    LIMIT_REQ="# rate limiting disabled (RATE_LIMIT_ENABLED=false)"
fi

cat > "/etc/nginx/sites-available/${SERVICE_NAME}" <<EOF
# CallerID_API reverse proxy for ${DOMAIN}
# Redacted access log: path/status only, never the query string (which carries the caller's cid).
log_format cid_redacted '\$remote_addr - \$remote_user [\$time_local] "\$request_method \$uri \$server_protocol" \$status \$body_bytes_sent "\$http_referer" "\$http_user_agent"';
${LIMIT_ZONE}

server {
    listen 80;
    listen [::]:80;
    server_name ${DOMAIN};

    access_log /var/log/nginx/${SERVICE_NAME}.access.log cid_redacted;

    include /etc/nginx/snippets/cloudflare-realip.conf;

    client_max_body_size 8k;
    client_body_timeout 10s;
    client_header_timeout 10s;

    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "no-referrer" always;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location = /health {
        access_log off;
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_connect_timeout 2s;
        proxy_read_timeout 5s;
    }

    location / {
${LIMIT_REQ}

        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_connect_timeout 5s;
        proxy_read_timeout 30s;
    }
}
EOF
ln -sf "/etc/nginx/sites-available/${SERVICE_NAME}" "/etc/nginx/sites-enabled/${SERVICE_NAME}"
nginx -t
systemctl enable --now nginx >/dev/null
systemctl reload nginx

# --- 8. TLS ------------------------------------------------------------------
if [[ "$SKIP_TLS" == "1" ]]; then
    log "Skipping TLS (SKIP_TLS=1); serving HTTP only"
else
    log "Requesting/renewing Let's Encrypt certificate for $DOMAIN"
    if certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos \
            --register-unsafely-without-email --redirect; then
        # certbot creates a separate plain-HTTP redirect block; don't log its query strings.
        sed -i '/^    listen 80;/a\    access_log off;' "/etc/nginx/sites-available/${SERVICE_NAME}"
        nginx -t && systemctl reload nginx
        echo "    HTTPS enabled"
    else
        if [[ "$ALLOW_PLAINTEXT" == "1" ]]; then
            warn "certbot failed; serving HTTP only because ALLOW_PLAINTEXT=1"
        else
            # Do not silently serve the API key and numbers over plaintext.
            systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true
            die "certbot failed for $DOMAIN; fix DNS or set ALLOW_PLAINTEXT=1 to serve HTTP only"
        fi
    fi
fi

# --- 9. daily backups --------------------------------------------------------
log "Installing daily backup cron"
chmod +x "$APP_DIR/deploy/backup.sh"
cat > "/etc/cron.d/${SERVICE_NAME}-backup" <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
15 3 * * * root ${APP_DIR}/deploy/backup.sh >> /var/log/${SERVICE_NAME}-backup.log 2>&1
EOF
chmod 644 "/etc/cron.d/${SERVICE_NAME}-backup"

log "Installing growth-report and compaction crons"
chmod +x "$APP_DIR/deploy/db-growth.sh" "$APP_DIR/deploy/vacuum.sh"
cat > "/etc/cron.d/${SERVICE_NAME}-growth" <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
0 4 * * * root ${APP_DIR}/deploy/db-growth.sh >> /var/log/${SERVICE_NAME}-growth.log 2>&1
EOF
cat > "/etc/cron.d/${SERVICE_NAME}-vacuum" <<EOF
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 4 1 * * root ${APP_DIR}/deploy/vacuum.sh >> /var/log/${SERVICE_NAME}-vacuum.log 2>&1
EOF
chmod 644 "/etc/cron.d/${SERVICE_NAME}-growth" "/etc/cron.d/${SERVICE_NAME}-vacuum"

log "Installing log rotation"
install -m 644 "$APP_DIR/deploy/logrotate-callerid-api" "/etc/logrotate.d/${SERVICE_NAME}"

# --- 10. summary -------------------------------------------------------------
DEPLOY_OK=1
log "Deployment complete"
echo "    Service : ${SERVICE_NAME} ($(systemctl is-active "$SERVICE_NAME"))"
echo "    App bind: 127.0.0.1:${APP_PORT}"
echo "    Env file: ${ENV_FILE}"
if [[ "$SKIP_TLS" == "1" ]]; then
    echo "    URL     : http://${DOMAIN}"
else
    echo "    URL     : https://${DOMAIN}"
fi
echo
echo "    Health : curl https://${DOMAIN}/health"
echo "    Generate: curl \"https://${DOMAIN}/generate?cid=19138452432\""
echo "    Logs   : journalctl -u ${SERVICE_NAME} -f"
