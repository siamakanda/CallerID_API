#!/usr/bin/env bash
# Legacy manual provisioning. Prefer the idempotent ../linux_deploy.sh, which also handles
# nginx/TLS, the pre-migration backup, health verification, and rollback guidance.
#
#   sudo bash deploy/install.sh
#
# Assumes the repo has already been copied to /opt/callerid-api.
set -euo pipefail

APP_DIR="/opt/callerid-api"
DATA_DIR="/var/lib/callerid-api"
VENV="$APP_DIR/venv"
SERVICE_USER="callerid"
ENV_FILE="/etc/callerid-api.env"

if [[ $EUID -ne 0 ]]; then
    echo "Run as root: sudo bash deploy/install.sh" >&2
    exit 1
fi

python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' || {
    echo "Python 3.11+ is required by the application" >&2
    exit 1
}

if [[ ! -f "$APP_DIR/callerid/app.py" ]]; then
    echo "Repo not found at $APP_DIR. Copy the project there first." >&2
    exit 1
fi

echo "==> Creating service user and directories"
id -u "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 750 "$DATA_DIR"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

echo "==> Creating virtualenv and installing dependencies"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip >/dev/null
"$VENV/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> Checking the vendored scraper imports (DIDRepChecker dependencies are installed)"
"$VENV/bin/python" - <<'PY'
import sys
sys.path.insert(0, "/opt/callerid-api/vendor")
from did_intel.scraper import RoboKillerScraper  # noqa: F401
print("did_intel import OK")
PY

echo "==> Installing environment file"
if [[ -f "$ENV_FILE" ]]; then
    echo "    $ENV_FILE already exists; leaving it untouched."
else
    install -m 600 -o root -g root "$APP_DIR/deploy/callerid-api.env.example" "$ENV_FILE"
    KEY="$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
    sed -i "s|^CID_API_KEYS=.*|CID_API_KEYS=$KEY|" "$ENV_FILE"
    echo "    Created $ENV_FILE from the example with a random CID_API_KEYS."
    echo "    Review $ENV_FILE before exposing the service."
fi

echo "==> Installing systemd unit"
install -m 644 "$APP_DIR/deploy/callerid-api.service" /etc/systemd/system/callerid-api.service
systemctl daemon-reload
systemctl enable callerid-api.service

echo "==> Verifying configuration loads"
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
"$VENV/bin/python" -c "from callerid.settings import load_settings; s = load_settings(); print('settings OK:', s.host, s.port, 'auth=' + str(s.api_key_required))"

echo "==> Starting service"
systemctl restart callerid-api.service
sleep 3
systemctl --no-pager --lines=20 status callerid-api.service || true

echo
echo "==> Local health check"
curl -fsS http://127.0.0.1:5002/health && echo " <- health OK" || echo "health check FAILED"

cat <<'NEXT'

Next steps:
  1. Edit /etc/callerid-api.env and set CID_API_KEYS (and confirm CID_HOST=127.0.0.1).
  2. systemctl restart callerid-api
  3. Install the nginx site:
       cp deploy/nginx-callerid-api.conf /etc/nginx/sites-available/callerid-api
       ln -s /etc/nginx/sites-available/callerid-api /etc/nginx/sites-enabled/
       nginx -t && systemctl reload nginx
  4. Obtain TLS:  certbot --nginx -d cidapi.autovoiceintegration.com
  5. Verify externally:  curl https://cidapi.autovoiceintegration.com/health
  6. Set up the backup cron:  see deploy/backup.sh

NEXT
