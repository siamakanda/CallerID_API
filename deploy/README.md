# CallerID_API — deployment

Single-process FastAPI service. It **must** run with one worker: the background checker and the
in-memory CPU state are per-process.

## Prerequisites

- Debian/Ubuntu VPS, Python 3.10+
- `python3-venv`, `sqlite3`, `nginx`, `certbot`
- DNS `cidapi.callengine.org` pointing at the server
- The project copied to `/opt/callerid-api`

## 1. Provision

```bash
sudo apt update
sudo apt install -y python3-venv sqlite3 nginx certbot python3-certbot-nginx

sudo mkdir -p /opt/callerid-api
sudo cp -r ./* /opt/callerid-api/          # from the repo root
cd /opt/callerid-api

sudo bash deploy/install.sh
```

The script creates the `callerid` service user, `/var/lib/callerid-api`, a virtualenv, installs
the pinned requirements, verifies the vendored `did_intel` imports, writes
`/etc/callerid-api.env`, installs the systemd unit, and starts the service.

## 2. Configure (do not skip)

```bash
sudo nano /etc/callerid-api.env
```

Set at minimum:

```bash
CID_API_KEYS=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
```

Keep `CID_HOST=127.0.0.1`. The app is not designed to face the internet directly.

```bash
sudo systemctl restart callerid-api
```

## 3. TLS + reverse proxy

```bash
sudo cp deploy/nginx-callerid-api.conf /etc/nginx/sites-available/callerid-api
sudo ln -s /etc/nginx/sites-available/callerid-api /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d cidapi.callengine.org
```

## 4. Verify

```bash
curl https://cidapi.callengine.org/health
# -> OK

curl -H "X-API-Key: <your key>" \
  "https://cidapi.callengine.org/generate?cid=19138452432"
# -> an 11-digit number

# Confirms auth is enforced:
curl -o /dev/null -w '%{http_code}\n' https://cidapi.callengine.org/generate?cid=9138452432
# -> 401
```

## 5. Backups

```bash
echo "15 3 * * * root /opt/callerid-api/deploy/backup.sh" | sudo tee /etc/cron.d/callerid-api-backup
```

Restores are documented at the top of `deploy/backup.sh`.

## Operations

```bash
sudo systemctl status callerid-api
sudo journalctl -u callerid-api -f          # live logs
sudo journalctl -u callerid-api --since "1 hour ago"
sudo systemctl restart callerid-api
```

Health: `GET /health` returns `503 UNHEALTHY` if the database is unreachable, so it is safe to
point an uptime monitor at it.

## Endpoints

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/generate?cid=` | yes | Returns an 11-digit number |
| GET | `/health` | no | `OK` or `503 UNHEALTHY` |
| GET | `/stats` | yes | Status counts, rows, CPU/pause state |
| GET | `/whitelist`, `/excludelist`, `/pending`, `/failed` | yes | Paged inspection |

Interactive API docs are disabled in production.

## Tuning notes

- `CID_CPU_HIGH`/`CID_CPU_LOW` gate the background checker. On a shared VPS, noisy neighbours
  can push CPU over the threshold; raise `CID_CPU_HIGH` if checking stalls for no good reason.
- `CID_RCK_RPS` / `CID_RCK_CONCURRENCY` control scrape pressure on RoboKiller. Lower them if you
  start seeing 429s in the logs.
- The registry is permanent: no number is ever pruned from the whitelist, excludelist, or any
  other list. `CID_FAILED_ALERT_THRESHOLD` only controls when a warning is logged. Numbers that
  stay `failed` for `CID_FAILED_REQUEUE_AFTER_SECONDS` are re-queued for another check (set it to
  `0` to never re-check).
