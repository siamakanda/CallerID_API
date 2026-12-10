# CallerID_API — deployment

Single-process FastAPI service. It **must** run with one worker: the background checker and the
in-memory CPU state are per-process.

**Preferred install:** from a checkout on the server, run the idempotent one-shot script:

```bash
sudo DOMAIN=cidapi.autovoiceintegration.com bash linux_deploy.sh
```

It installs packages, syncs code, builds the venv, writes the env file, takes a pre-migration
DB backup, installs systemd/nginx/TLS/backups, waits for health, and prints the migrated row
counts. The manual steps below are the same operations for a custom setup.

## Prerequisites

- Debian/Ubuntu VPS, Python 3.11+
- `python3-venv`, `sqlite3`, `nginx`, `certbot`
- DNS `cidapi.autovoiceintegration.com` pointing at the server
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
CID_API_KEY_REQUIRED=true
CID_RATE_LIMIT_ENABLED=true
CID_API_KEYS=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
```

Clients send `X-API-Key: <key>`. `linux_deploy.sh` defaults auth and rate limiting **on**;
pass `AUTH_REQUIRED=false` / `RATE_LIMIT_ENABLED=false` only for a trusted internal network.
Keep `CID_HOST=127.0.0.1`; the app is not designed to face the internet directly.

```bash
sudo systemctl restart callerid-api
```

## 3. TLS + reverse proxy

```bash
sudo cp deploy/nginx-callerid-api.conf /etc/nginx/sites-available/callerid-api
sudo ln -s /etc/nginx/sites-available/callerid-api /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d cidapi.autovoiceintegration.com
```

## 4. Verify

```bash
curl https://cidapi.autovoiceintegration.com/health
# -> OK

curl -H "X-API-Key: <your key>" \
  "https://cidapi.autovoiceintegration.com/generate?cid=19138452432"
# -> an 11-digit number

# Confirms auth is enforced:
curl -o /dev/null -w '%{http_code}\n' https://cidapi.autovoiceintegration.com/generate?cid=9138452432
# -> 401
```

## 5. Backups, growth, compaction

```bash
echo "15 3 * * * root /opt/callerid-api/deploy/backup.sh" | sudo tee /etc/cron.d/callerid-api-backup
echo "0 4 * * * root /opt/callerid-api/deploy/db-growth.sh" | sudo tee /etc/cron.d/callerid-api-growth
echo "30 4 1 * * root /opt/callerid-api/deploy/vacuum.sh" | sudo tee /etc/cron.d/callerid-api-vacuum
```

- `backup.sh` — consistent `sqlite3 .backup` snapshot with 14-day rotation. Restore steps are at
  the top of the script.
- `db-growth.sh` — daily one-line report (rows, 24h delta, DB/WAL size, bytes/row, free disk,
  status breakdown) plus warnings when the registry passes `WARN_SIZE_MB` (default 5 GB) or free
  disk drops below `WARN_DISK_PCT` (default 15%). Log: `/var/log/callerid-api-growth.log`.
- `vacuum.sh` — **off-peak** monthly `PRAGMA optimize` + `VACUUM` + WAL truncate. VACUUM briefly
  blocks writes and needs free disk roughly equal to the DB size, so it runs at 04:30 on the 1st.
  Safe while the service is live (uses `busy_timeout`). Log: `/var/log/callerid-api-vacuum.log`.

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
| GET | `/stats` | yes | State/flag counts, rows, CPU/pause state, buffer counters |
| GET | `/whitelist`, `/excludelist`, `/pending`, `/failed`, `/priority` | yes | Paged inspection |

Interactive API docs are disabled in production.

## CDR sync

When `CID_SWITCHPORTAL_URL` and at least one `CID_CDR_PATH_*` are set, a daily job imports the
previous UTC day (07:00 by default, `CID_CDR_SYNC_HOUR_UTC`):

- `wireless` → WIRELESS, `dno` → DNO, `youmail` → YOUMAIL (all block serving)
- `priority` → PRIORITY (keeps normal ordering; skips RoboKiller checks)

The portal is `https://switchportal.instacall.digital` and all four sources use
`/api/admin/v1/cdrs/search`. The default is a username/password session:

```
CID_SWITCHPORTAL_AUTH=session
CID_SWITCHPORTAL_USERNAME=...
CID_SWITCHPORTAL_PASSWORD=...
```

(Or use `PORTAL_USERNAME` / `PORTAL_PASSWORD`.) The client logs in at
`/api/admin/v1/session/login` and reuses the `__Host-nx_adm` cookie, re-authenticating once if a
request returns 401/403. The API's `Bearer nvx_adm_...` 401 message does not mean a key is
required. `CID_SWITCHPORTAL_AUTH=token` with `CID_SWITCHPORTAL_TOKEN` remains available.

The response uses a top-level `rows` list and the caller ANI is `src_number`
(`CID_SWITCHPORTAL_RECORDS_KEY=rows`, `CID_SWITCHPORTAL_ANI_FIELD=src_number`). Requests send
`direction=outbound`, `block_type` (`wireless_ani`/`dno`/`youmail`) or `dur_min=120` for
priority, and `dt_from`/`dt_to` in `YYYY-MM-DDTHH:MM` (`00:00`–`23:59`). Progress is recorded in
`job_runs`, so a crashed run resumes at the next page and a re-run is idempotent. The page size
is pinned per run, so changing `CID_SWITCHPORTAL_PER_PAGE` cannot shift a resume. The portal caps the page size at 100.

The defaults already match SwitchPortal (`rows` / `src_number`); override
`CID_SWITCHPORTAL_ANI_FIELD` / `CID_SWITCHPORTAL_RECORDS_KEY` only if the portal changes. A
non-empty page with no valid ANIs, or an invalid ratio above `CID_CDR_MAX_INVALID_RATIO`, marks
the run failed/partial instead of silently importing nothing. Verify the live shape without
writing anything:

```bash
sudo -u callerid /opt/callerid-api/venv/bin/python -m callerid.jobs.cdr_sync \
    --env-file /etc/callerid-api.env \
    --source wireless --day 2026-12-08
```

The job catches up on startup and retries incomplete days for `CID_CDR_CATCHUP_DAYS` (deploy
template starts at 1; raise it after the first sync is confirmed). Transient failures retry
`CID_CDR_RETRY_MINUTES` apart, up to `CID_CDR_RETRY_ATTEMPTS`. `CID_CDR_RUN_MAX_MINUTES` and
`CID_CDR_MAX_PAGES` bound a misbehaving portal. Endpoint paths must come from the portal
documentation — do not guess. Leave the URL empty to disable the job.

**Cutover note:** the new schema migration renames `number_registry` to
`number_registry_legacy`. `linux_deploy.sh` stops the service and takes a
`/var/backups/callerid-api/pre-migration-*.db` snapshot before the first start. Verify with:

```bash
sqlite3 /var/lib/callerid-api/callerid.db \
  "SELECT COUNT(*) FROM numbers; SELECT COUNT(*) FROM number_registry_legacy;"
```

If the health check fails, stop the service and restore:

```bash
sudo systemctl stop callerid-api
sudo sqlite3 /var/lib/callerid-api/callerid.db \
  ".restore '/var/backups/callerid-api/pre-migration-YYYYmmdd-HHMMSS.db'"
```

Never run old and new code against one DB at the same time. `.env` is a local-development
convenience only (`CID_LOAD_DOTENV=1`); it is excluded from deployment. Production credentials
belong in `/etc/callerid-api.env`.

## Production checklist

- [ ] `CID_API_KEY_REQUIRED=true` and a long random `CID_API_KEYS` value.
- [ ] `CID_HOST=127.0.0.1`; only nginx is public.
- [ ] `CID_SWITCHPORTAL_USERNAME` / `CID_SWITCHPORTAL_PASSWORD` set; `CID_CDR_CATCHUP_DAYS=1`
      for the first deploy.
- [ ] `linux_deploy.sh` completed and `/health` is `OK`.
- [ ] `systemctl status callerid-api` is active; journal has no migration or CDR errors.
- [ ] `sqlite3 ... "SELECT * FROM job_runs"` shows the four sources reaching `done`.
- [ ] `/stats` (with the API key) shows `blocked_index`, buffer counters, and expected counts.
- [ ] Nightly `backup.sh` cron installed; backups are `600` and a restore has been tested.
- [ ] Nginx access log is `cid_redacted` (no `?cid=` in logs).
- [ ] Uptime monitor points at `/health`; storage alert at ~70% disk.
- [ ] Block-index size is below ~4M; plan the roaring/Bloom migration as it approaches.

## Tuning notes

- `CID_CPU_HIGH`/`CID_CPU_LOW` gate the background checker. On a shared VPS, noisy neighbours
  can push CPU over the threshold; raise `CID_CPU_HIGH` if checking stalls for no good reason.
- `CID_RCK_RPS` / `CID_RCK_CONCURRENCY` control scrape pressure on RoboKiller. Lower them if you
  start seeing 429s in the logs.
- The registry is permanent: no number is ever pruned from the whitelist, excludelist, or any
  other list. `CID_FAILED_ALERT_THRESHOLD` only controls when a warning is logged. Numbers that
  stay `failed` for `CID_FAILED_REQUEUE_AFTER_SECONDS` are re-queued for another check (set it to
  `0` to never re-check).
