# AGENTS.md — CallerID_API "smartAPI"

**Last updated:** 2026-12-10 (UTC)
**Branch:** `smartAPI` (pushed to `origin`; CI runs on this branch)
**Status:** **LIVE in production.** Core engine, flags, CDR sync, migration, deployment, and
the **30-day all-customer CDR backfill** are complete.
**Production:** `https://cidapi.autovoiceintegration.com`

This file is the implementation contract, production runbook, and current status record. Read it
before changing code or operating the service. Where older documents disagree, this file wins.

---

## 1. Product requirement (what we want)

The service exists to generate caller-ID numbers for an outbound calling engine:

1. On `GET /generate?cid=…`, instantly return a random 11-digit US number from the ranges in
   `filtered_providers.csv`, biased by the caller's area code.
2. Do **not** serve a number that is on a block list. Re-sample up to
   `CID_MAX_GENERATE_ATTEMPTS`; return `503` on exhaustion. Allowed and unknown numbers pass.
3. Drop accepted numbers on a bounded queue. A background worker checks them only when server
   load is below the threshold (pause at 75%, resume at 60%).
4. Maintain these logical lists:
   - Whitelist / Allowed
   - Priority Good Numbers ("skip checks only", not preferred in ordering)
   - RoboKiller Exclude
   - Known Wireless ANI Exclude
   - Known DNO Exclude
   - YouMail Spam ANI Exclude
   - Blocked = any of the block reasons; block wins over allow/priority
5. The worker sends queued numbers to the RoboKiller checker. `Positive` → Allowed;
   `Negative`/`Neutral`/`Not Found`/`No Data Available`/`robokiller_status=Blocked` → RK Exclude;
   transient errors are retried and never exclude.
6. Every day at 07:00 UTC (configurable), import the previous UTC day's SBC CDRs from four
   sources into the appropriate lists:
   - `wireless_ani` → Wireless ANI block
   - `dno` → DNO block
   - `youmail` → YouMail block
   - `priority` (`dur_min=120`) → Priority (skip checks only)
7. First initialization can backfill 7/30 days of history using the same import path.
8. Lists grow forever and flags are **OR-only**; lookups must stay fast enough that
   `/generate` never depends on the database.

### Non-goals / locked decisions

- One process, `workers=1`; no Postgres, no separate worker process, no horizontal scaling.
- No APScheduler; one asyncio loop plus `job_runs`.
- No weighted/whitelist-first Priority serving. Priority only suppresses checking.
- No Bloom filter/pyroaring yet; stay on `set[int]` until blocked numbers approach ~4–5M.
- Do not change the CSV `Thousands[0]` distribution quirk.
- Never delete registry rows; flags are never cleared in normal operation.
- Do not invent portal paths, schemas, or credentials. The portal contract is documented below.

---

## 2. Current production status (2026-12-10)

| Item | State |
|---|---|
| Service | `callerid-api` active + enabled, one worker |
| Public URL | `https://cidapi.autovoiceintegration.com` |
| Health | `/health` **200** for GET and HEAD; `/` also supports both |
| `/generate` | **200**, returns 11-digit number |
| Auth | **DISABLED** (`CID_API_KEY_REQUIRED=false`) — owner deferred |
| Rate limiting | **DISABLED** (`CID_RATE_LIMIT_ENABLED=false`) — owner deferred |
| Nginx rate limit | Disabled to match the app |
| TLS | Active (Let's Encrypt), HSTS enabled |
| DB | `/var/lib/callerid-api/callerid.db`, SQLite WAL, mode `600`, **338MB** |
| Migration | Complete: 901,364 legacy rows migrated, 0 invalid |
| Current rows | **1,280,327** (after the 30-day backfill) |
| Legacy table | `number_registry_legacy` retained (901,364 rows) |
| Blocked index | **313,407** (blocked rows, in memory); 88,435 Priority |
| CDR scope | **All customers** (`CID_SWITCHPORTAL_CUSTOMER_ID` empty) |
| CDR page size | **100** (portal max), pinned per run |
| CDR catch-up | **30 days** (31 dates including the previous day) |
| Auth mode | Session login with portal username/password |
| Backfill | **COMPLETE** 2026-12-10 16:04 UTC: 124/124 jobs, 487,798 rows, 0 invalid |
| Backups | Pre-migration snapshots + daily 03:15 cron; all `600` |
| Logs | journald; nginx access log is redacted (`$uri`, no query string) |
| Branch | `smartAPI` pushed; CI configured for `main` and `smartAPI` |

### 30-day backfill (complete)

Started 2026-12-10 ~15:22 UTC after a fresh backup and restart; completed 16:04 UTC.

- Window: **2026-11-09 → 2026-12-09** (last 30 complete days; today Dec 10 excluded)
- Scope: **all customers**
- Result: **124/124 `job_runs` done** (31 days × 4 sources), **487,798 rows seen/imported**,
  **0 invalid**, no `failed`/`partial` rows, no errors
- Final DB: **1,280,327 numbers**, 338MB; **313,407 blocked**, **88,435 Priority**
- Duration: ~42 minutes; service stayed healthy; block index updated in-process
- `wireless` for 2026-11-09 returned 0 rows and was marked done; this is an empty portal day,
  not an error. Empty days are valid and complete.

Reference monitor commands:

```bash
sqlite3 /var/lib/callerid-api/callerid.db \
 "SELECT status, COUNT(*) FROM job_runs \
  WHERE day BETWEEN '2026-11-09' AND '2026-12-09' GROUP BY status;"
# expect: done|124
```

Today's **2026-12-10** CDRs will be imported by the daily run at **2026-12-11 07:00 UTC**.

---

## 3. Architecture / file map

```
callerid/
  app.py                 composition root, lifespan, task wiring, block-index load
  settings.py            frozen Settings dataclass; env loading (dotenv opt-in)
  flags.py               ALLOWED/PRIORITY/RK_EXCLUDE/WIRELESS/DNO/YOUMAIL, masks
  statuses.py            pending|checking|done|failed lifecycle
  phone.py               normalize_cid, to_number (int key), format_national/dialable
  loadmonitor.py         CPU hysteresis + in-flight guard; should_pause_cpu()
  concurrency.py         wait_or_stop helper
  logging_config.py      journald-friendly logging
  db/
    database.py          SCHEMA, connection/WAL/write lock, legacy migration
    numbers.py           NumberRepository: flags/state/verdicts/upserts
    queue.py             QueueRepository: claim/defer/recover
    reports.py           counts/lists; exclusive predicates
    jobs.py              JobRepository: resumable job_runs
    block_index.py       in-memory set[int] + SIZE_WARN_THRESHOLD (4M)
    buffer.py            bounded asyncio.Queue + batched writer
  generation/
    provider_table.py    CSV loader; preserves Thousands[0]
    ranges.py            per-state uniform bisect sampler
    service.py           DB-free candidate + block-index check + buffer
  checking/
    worker.py            claim, pre-scrape no-check re-read, file verdicts
    classification.py    Positive/negative/transient classification
    scraper.py           RoboKiller adapter (vendored did_intel)
    retry.py             exponential backoff
    maintenance.py       stale claims, failed requeue, warning, DB maintenance
  http/
    routes_generate.py   /generate, /health (GET+HEAD), /
    routes_inspect.py    /stats, /whitelist, /excludelist, /pending, /failed, /priority
    deps.py              FastAPI dependency providers
    auth.py              constant-time X-API-Key
    ratelimit.py         per-IP token bucket
    middleware.py        rate-limit middleware; /health exempt
  jobs/cdr_sync.py       daily resumable CDR sync + catch-up + retries + dry-run CLI
  adapters/switchportal.py  session login, query params, response extraction
tests/                   178 tests
deploy/                  systemd, nginx, env example, backup/growth/vacuum scripts, README
linux_deploy.sh          one-shot idempotent production deploy
AGENTS.md                this file
plan.md                  historical pre-smartAPI design; superseded by this file
```

---

## 4. Data model

### 4.1 Flags (`callerid/flags.py`)

```python
ALLOWED    = 1 << 0   # 1
PRIORITY   = 1 << 1   # 2   skip checks only
RK_EXCLUDE = 1 << 2   # 4
WIRELESS   = 1 << 3   # 8
DNO        = 1 << 4   # 16
YOUMAIL    = 1 << 5   # 32
BLOCK_MASK = RK_EXCLUDE | WIRELESS | DNO | YOUMAIL   # 60
PRIORITY_MASK = PRIORITY                               # 2
NO_CHECK_MASK = PRIORITY | BLOCK_MASK                  # 62
```

Rules:

- Served iff `(flags & 60) == 0`. Any block bit wins over ALLOWED/PRIORITY.
- Flags are OR-only. Normal code never clears a bit.
- Priority never implies ALLOWED and never changes ordering.
- A row may be blocked and Priority at once; block wins.
- `NO_CHECK_MASK` rows are never claimed/scraped; if one is claimed before the flag lands,
  defer/recover/requeue resolve it to `done`.

### 4.2 Tables (`callerid/db/database.py`)

```sql
numbers(
  number INTEGER PRIMARY KEY,          -- 10-digit national int
  flags INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'pending', -- pending|checking|done|failed
  attempts, next_attempt_at, reputation, robokiller_status, user_reports,
  total_calls, last_call, scraped_at, last_error, created_at, updated_at
)

job_runs(
  job, day, source, per_page, last_page, status,
  error, rows_seen, rows_imported, rows_invalid, updated_at,
  PRIMARY KEY (job, day, source)
)
```

Indexes:

- `idx_numbers_due(next_attempt_at) WHERE state='pending'` — claim queue
- `idx_numbers_state_updated(state, updated_at)` — list pages
- `idx_numbers_whitelist(updated_at) WHERE (flags & 1)!=0 AND (flags & 60)=0`
- `idx_numbers_blocked(updated_at) WHERE (flags & 60)!=0`
- `idx_numbers_priority(updated_at) WHERE (flags & 2)!=0`

`blocked_numbers()` and `blocked_count()` inline the mask constant so SQLite uses the partial
index; queried plans are `SCAN numbers USING INDEX idx_numbers_blocked`.

### 4.3 Legacy migration

Runs automatically in `Database.connect()` on the first start of the new build:

- Keyset pagination by `rowid`, batches of 5k, commits every 50k.
- Mapping: `whitelisted→done/ALLOWED`, `excluded→done/RK_EXCLUDE`, `failed→failed`,
  `pending→pending`, `checking→pending`.
- OR-upsert merges duplicate canonical keys (10-digit vs 11-digit spellings).
- Invalid rows are counted/sampled (masked) and left in `number_registry_legacy`.
- Result on production: **901,364/901,364 valid, 0 invalid** in ~27s.
- `number_registry_legacy` is retained for rollback; do not drop until the release is accepted.
- `linux_deploy.sh` takes a `pre-migration-*.db` backup before starting the new build.

---

## 5. Hot path — `/generate`

```
normalize cid -> area code
loop up to CID_MAX_GENERATE_ATTEMPTS:
    candidate = RangeTable.sample(area_code)   # in-memory bisect, uniform rows
    if block_index.contains(candidate): continue
    buffer.put_nowait(candidate)               # non-blocking; drop-on-full counted
    return "1" + f"{candidate:010d}"
503
```

- No SQLite read/write in the handler; `/generate` has no `RegistryDep`.
- `note_request(±1)` wraps the handler for the load monitor.
- Buffer: `CID_BUFFER_MAX=100000`, `CID_BUFFER_BATCH=1000`; flush uses `INSERT OR IGNORE`.
- On shutdown the buffer stops accepting, drains with a 5s bound, counts any dropped items.
- Block index is loaded at startup from `numbers WHERE (flags & 60) != 0`, and every writer
  commits DB first then adds to the index; a crash window is healed by the startup rebuild.
- The index is never pruned; `/stats` exposes `blocked_index` and warns at 4M.

---

## 6. Worker / checking

- Claims due `pending` rows with `flags & 62 == 0`.
- Re-reads flags after claim; rows that gained Priority/block are resolved `done` without a
  scrape.
- `Positive` → `ALLOWED|done`; negative verdict/`robokiller_status=Blocked` → `RK_EXCLUDE|done`
  and add to the block index; transient → exponential backoff → `failed`.
- Stale `checking` rows are reclaimed at startup and periodically.
- Old `failed` rows are requeued after `CID_FAILED_REQUEUE_AFTER_SECONDS`; rows that gained
  no-check flags resolve to `done` instead.
- A `failed` number is still served (it is not blocked); the old immediate "requeue when
  generated again" behavior is intentionally gone because the hot path cannot read the DB.
- Load gate: pause at CPU ≥75%, resume ≤60%, sample 1s; also pauses while any `/generate`
  request is in flight. CDR sync uses CPU-only gating so request traffic cannot starve it.

---

## 7. Lists and inspection API

Membership is exclusive; a row resolved by a flag is not counted as queued work.

| Endpoint | Predicate |
|---|---|
| `/whitelist` | `(flags & 1) != 0 AND (flags & 60) = 0` |
| `/excludelist` | `(flags & 60) != 0` |
| `/priority` | `(flags & 2) != 0` |
| `/pending` | `state='pending' AND (flags & 62) = 0` |
| `/failed` | `state='failed' AND (flags & 62) = 0` |
| `/stats` | state/flag counts, total rows, load, buffer, blocked index |
| `/health` | DB ping; GET + HEAD; no auth; no access log |

`/stats` state counts use the same exclusive predicates; flag counts (`whitelisted`,
`excluded`, `priority`) overlap by design. `total_rows` is the authoritative total.

---

## 8. SBC CDR sync

### 8.1 Portal contract (verified live)

- Base: `https://switchportal.instacall.digital`
- Path (all sources): `/api/admin/v1/cdrs/search`
- Login: `POST /api/admin/v1/session/login` with `{"username","password"}`; requires a
  same-origin `Origin`/`Referer`; sets `__Host-nx_adm`.
- Auth mode: **session** by default; `token` (Bearer) and `basic` are supported alternatives.
  The portal's `401 ... expect Authorization: Bearer nvx_adm_...` message is misleading; a
  logged-in session is accepted.
- Response envelope: top-level `rows` list; caller ANI field: `src_number`.
- Page size: **max 100** (verified; 200 is capped to 100). Page 2 is distinct.
- Date format: `YYYY-MM-DDTHH:MM`; daily window `00:00`–`23:59`.
- Optional customer filter: `customer_id`.
- Source filters:
  - wireless: `block_type=wireless_ani`
  - dno: `block_type=dno`
  - youmail: `block_type=youmail`
  - priority: `dur_min=120` (no `block_type`)
- Common params: `direction=outbound`, `dt_from`, `dt_to`, `page`, `per_page`.
- Verified totals for `customer_id=204`, 2026-11-29 → 2026-12-10:
  - all sources: ~314k
  - wireless 79, dno 56, youmail 0, priority 237
- Without `customer_id`, all customers are imported.

### 8.2 Job behavior

- Daily at `CID_CDR_SYNC_HOUR_UTC` (default 07:00 UTC) for the previous full UTC day.
- Startup catch-up for the previous day plus incomplete/missing days in
  `CID_CDR_CATCHUP_DAYS` (currently **30** in production; deploy template starts at 1).
- Day-by-day windows (not one giant range) so `job_runs` resume, reruns are idempotent, and a
  partial current day is not marked complete.
- `job_runs` keyed by `(job, day, source)`; when a customer scope is configured the job key is
  `cdr_sync:c<id>`, so changing scope re-imports cleanly.
- Page size pinned per run; changing `CID_SWITCHPORTAL_PER_PAGE` cannot shift a resume.
- Upsert ORs flags, sets state `done`, `next_attempt_at=0`; CDR rows never need checking.
- Block-source pages update the live `BlockIndex` after each committed batch.
- Priority rows are `done` and never scraped.
- Fail-loud guards:
  - unrecognized non-empty response envelope → failed
  - non-empty page with no valid ANIs → failed
  - invalid ratio above `CID_CDR_MAX_INVALID_RATIO` → partial, no page advance
- Transient/partial runs retry `CID_CDR_RETRY_MINUTES` apart up to
  `CID_CDR_RETRY_ATTEMPTS`.
- Hard bounds: `CID_CDR_RUN_MAX_MINUTES`, `CID_CDR_MAX_PAGES`; marks `partial`.
- Counters `rows_seen/imported/invalid` persist per `job_runs` row.
- HTTP errors never include the URL/query string; credentials are never logged.
- Session 401/403 triggers one re-login and retry.

### 8.3 First initialization / 7 or 30 days

The safe backfill path is the **in-process catch-up**:

1. Set `CID_CDR_CATCHUP_DAYS=7` or `30` in `/etc/callerid-api.env`.
2. Take a DB backup (`deploy/backup.sh`).
3. `systemctl restart callerid-api`.
4. The startup catch-up imports each complete day in order and updates the live block index.
5. Monitor `job_runs`; lower `CID_CDR_CATCHUP_DAYS` after completion if desired.

A separate CLI/backfill process is intentionally not used for production seeding because its
in-memory index is not the serving process's index. Today's partial day is excluded; it is
handled by the next 07:00 run.

---

## 9. Configuration

### 9.1 Environment variables

| Variable | Default | Production now | Meaning |
|---|---|---|---|
| `CID_HOST` | `127.0.0.1` | `127.0.0.1` | bind loopback |
| `CID_PORT` | `5002` | `5002` | app port |
| `CID_DB_PATH` | `callerid/data/callerid.db` | `/var/lib/callerid-api/callerid.db` | SQLite DB |
| `CID_API_KEY_REQUIRED` | `false` | **false** | X-API-Key required |
| `CID_API_KEYS` | empty | set (secret) | comma-separated keys |
| `CID_RATE_LIMIT_ENABLED` | `true` | **false** | app token bucket |
| `CID_RATE_LIMIT_RPS` | `10` | `10` | per-IP sustained rate |
| `CID_RATE_LIMIT_BURST` | `20` | `20` | per-IP burst |
| `CID_CPU_HIGH` | `75` | `75` | pause worker |
| `CID_CPU_LOW` | `60` | `60` | resume worker |
| `CID_CPU_SAMPLE_SECONDS` | `1` | `1` | CPU sample |
| `CID_BUFFER_MAX` | `100000` | `100000` | queue capacity |
| `CID_BUFFER_BATCH` | `1000` | `1000` | flush batch |
| `CID_SWITCHPORTAL_URL` | empty | `https://switchportal.instacall.digital` | portal base |
| `CID_SWITCHPORTAL_AUTH` | `session` | `session` | session/token/basic |
| `CID_SWITCHPORTAL_USERNAME` | empty | set (secret) | session/basic user |
| `CID_SWITCHPORTAL_PASSWORD` | empty | set (secret) | session/basic password |
| `CID_SWITCHPORTAL_TOKEN` | empty | empty | optional Bearer key |
| `CID_SWITCHPORTAL_PER_PAGE` | `100` | `100` | page size (max 100) |
| `CID_SWITCHPORTAL_DIRECTION` | `outbound` | `outbound` | direction |
| `CID_SWITCHPORTAL_CUSTOMER_ID` | empty | **empty (all)** | optional customer scope |
| `CID_SWITCHPORTAL_ANI_FIELD` | `src_number` | `src_number` | ANI field |
| `CID_SWITCHPORTAL_RECORDS_KEY` | `rows` | `rows` | records key |
| `CID_CDR_PATH_WIRELESS` | empty (template: path) | path | source path |
| `CID_CDR_PATH_DNO` | empty (template: path) | path | source path |
| `CID_CDR_PATH_YOUMAIL` | empty (template: path) | path | source path |
| `CID_CDR_PATH_PRIORITY` | empty (template: path) | path | source path |
| `CID_CDR_SYNC_HOUR_UTC` | `7` | `7` | daily hour |
| `CID_CDR_SYNC_DEADLINE_MINUTES` | `60` | `60` | load-pause deadline |
| `CID_CDR_CATCHUP_DAYS` | `7` | **30** | backfill/retry window |
| `CID_CDR_RETRY_MINUTES` | `15` | `15` | transient retry delay |
| `CID_CDR_RETRY_ATTEMPTS` | `3` | `3` | retries per run |
| `CID_CDR_RUN_MAX_MINUTES` | `180` | `180` | hard run bound |
| `CID_CDR_MAX_PAGES` | `10000` | `10000` | hard page bound |
| `CID_CDR_MAX_INVALID_RATIO` | `0.5` | `0.5` | schema-drift guard |
| `CID_MAX_GENERATE_ATTEMPTS` | `50` | `50` | resample budget |

- Production secrets live in `/etc/callerid-api.env` (mode `600`); never commit or print them.
- `.env` is local-development only and is loaded only with `CID_LOAD_DOTENV=1`; it is excluded
  from deploy.
- `run.sh` / `run.bat` set `CID_LOAD_DOTENV=1` for local dev.
- The production env was backed up before the smartAPI edits:
  `/etc/callerid-api.env.pre-smartapi-<timestamp>`.

### 9.2 Production systemd

- `Nice=5`, `CPUWeight=100` (the in-process gate is the real control).
- `UMask=0077`; DB/WAL are `600`, owned by `callerid`.
- `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`,
  `ProtectKernel*`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`,
  `CapabilityBoundingSet=`, `TimeoutStartSec=5min`, `TimeoutStopSec=30s`.
- `ExecStart=/opt/callerid-api/venv/bin/python -m callerid.app`, single worker.

### 9.3 Nginx / TLS

- Domain `cidapi.autovoiceintegration.com`; certbot-managed TLS; HSTS.
- `X-Forwarded-For` overwritten with `$remote_addr`; Cloudflare real-IP snippet.
- Access log format `cid_redacted` logs method + `$uri` + status only; **no query string**, so
  the caller's `cid` is not logged.
- `/health` access-log off.
- Static template: `deploy/nginx-callerid-api.conf`; the deploy script generates the live file.
- App rate limiting and nginx `limit_req` are currently off to match the owner's choice.

### 9.4 Backups / cron

- Daily 03:15: `/opt/callerid-api/deploy/backup.sh` (sources `/etc/callerid-api.env`, honors
  `CID_DB_PATH`, uses `sqlite3 .backup`, gzip, mode `600`, 14-day rotation).
- Growth report 04:00; monthly vacuum 04:30 on day 1.
- Pre-migration backups are in `/var/backups/callerid-api/`, mode `600`.
- Restore: stop service, gunzip to `CID_DB_PATH`, remove `-wal`/`-shm`, chown `callerid`,
  chmod `600`, start.

---

## 10. Deployment / operations

### One-shot deploy

```bash
cd /root/DummE_CID_API
sudo AUTH_REQUIRED=false RATE_LIMIT_ENABLED=false bash linux_deploy.sh
```

The script:

1. Checks root, repo, Python ≥3.11.
2. Stops `callerid-api`.
3. Rsyncs code excluding `.env`, `.venv`, `.git`, caches.
4. Rebuilds the venv and installs pinned requirements.
5. Preserves the existing `/etc/callerid-api.env`.
6. Installs the systemd unit; chmods DB/WAL `600`.
7. Takes a pre-migration `.backup` snapshot.
8. Restarts; the app migrates if needed, loads the block index, starts the worker/CDR scheduler.
9. Waits up to 180s for `/health`; prints migrated counts; fails with restore guidance.
10. Regenerates nginx config (rate limit follows env), certbot/TLS, installs crons.

`AUTH_REQUIRED` / `RATE_LIMIT_ENABLED` default to **true** for new installs; the current host was
deployed with **false** per the owner's choice. The script now reads
`CID_RATE_LIMIT_ENABLED` from the env file for nginx, so app and nginx stay aligned.

### Commands

```bash
systemctl status callerid-api
journalctl -u callerid-api -f
curl -s http://127.0.0.1:5002/health
curl -s https://cidapi.autovoiceintegration.com/health
curl -s http://127.0.0.1:5002/stats
sqlite3 /var/lib/callerid-api/callerid.db \
  "SELECT day,source,status,last_page,rows_seen,rows_imported FROM job_runs ORDER BY day,source;"
```

### CDR dry-run (one page, no DB writes)

```bash
python -m callerid.jobs.cdr_sync --env-file /etc/callerid-api.env \
  --source wireless --day YYYY-MM-DD
```

It prints row count, field names, valid/invalid ANI count, and a masked first ANI. No values.

### Enable auth + rate limiting later

```bash
sudo sed -i 's/^CID_API_KEY_REQUIRED=.*/CID_API_KEY_REQUIRED=true/' /etc/callerid-api.env
sudo sed -i 's/^CID_RATE_LIMIT_ENABLED=.*/CID_RATE_LIMIT_ENABLED=true/' /etc/callerid-api.env
# optional: raise CID_RATE_LIMIT_RPS
sudo AUTH_REQUIRED=true RATE_LIMIT_ENABLED=true bash linux_deploy.sh
```

Clients then send `X-API-Key`. Retrieve the key from `/etc/callerid-api.env`; never print it.

### Rollback

- Pre-migration backup: `/var/backups/callerid-api/pre-migration-*.db`.
- Daily backups: `/var/backups/callerid-api/callerid-*.db.gz`.
- Stop the service, restore with `sqlite3 ... ".restore 'backup.db'"` or gunzip, remove
  WAL/SHM, chown/chmod, start.
- Old code can be redeployed from git; the DB schema is backward-compatible only through the
  legacy table, so restore the DB backup if rolling back the migration.

---

## 11. Verification evidence

### Automated

- `python -m pytest tests -q` → **178 passed**
- `ruff check callerid tests` → clean
- CI matrix: Python 3.11–3.14; branch `smartAPI` included

### Live CDR

- Full-day temp sync (2026-12-08): 21,786 unique rows, 168.9s, all four sources `done`
- Production catch-up:
  - 2026-12-08: wireless 12,557; dno 5,649; youmail 17; priority 5,210
  - 2026-12-09: wireless 11,539; dno 5,791; youmail 11; priority 5,992
- 30-day all-customer backfill (2026-12-10): 487,798 rows imported, 0 invalid, all 124 job rows done

### Migration

- Rehearsed on a `.backup` copy: 873,774 rows in 26.6s, 0 invalid, 20,970 blocked
- Production: 901,364 rows migrated in ~27s, 0 invalid; `numbers == legacy` at cutover

### Load (indicative; no production baseline/target agreed)

- Sequential 1,000 requests: p50 3.2ms, p95 8.4ms, p99 16.2ms
- 5,000 requests at concurrency 20: 231 rps, p50 65ms, p99 311ms, 0 errors
- Python `httpx` client on the same host; auth/rate limit off

### Deployment smoke

- `/health` 200 (GET/HEAD); `/generate` 200; `/stats` 200
- Migration counts, TLS, HSTS, redacted access logs, backups, crons verified
- `wireless`/`dno`/`youmail`/`priority` all imported live

---

## 12. Remaining work / open decisions

### P0 — backfill follow-up

- [x] Wait for all **124** `job_runs` rows for 2026-11-09 → 2026-12-09 to reach `done`.
- [x] Verify total rows, blocked index, priority count, and that no job is `failed/partial`.
- [x] Check `/health`, `/generate`, and logs after completion.
- [ ] Decide whether to lower `CID_CDR_CATCHUP_DAYS` from 30 to 7 (or keep 30 for resilience).
- [ ] Confirm today's 2026-12-10 import at 2026-12-11 07:00 UTC.

### Locked decision — no auth, no rate limiting (owner, 2026-12-10)

- **Do not enable API-key authentication and do not enable rate limiting.** The owner does not
  want `X-API-Key` and does not want per-IP or nginx limits. `/generate`, `/stats`, and the list
  endpoints are intentionally public.
- Do not propose, implement, or re-open auth/rate-limit work. The optional code may stay, but
  production config stays `CID_API_KEY_REQUIRED=false`, `CID_RATE_LIMIT_ENABLED=false`, and no
  `limit_req` in nginx.
- Residual exposure is accepted by the owner and handled outside this app if needed.

### P1 — scope and scale

- [ ] Decide **all customers vs customer 204**. Current production is all customers.
  - Customer 204 over 2026-11-29 → 2026-12-10 is only 79 wireless / 56 DNO / 0 YouMail / 237
    priority.
  - If switching to 204 only, the existing all-customer flags remain (OR-only). A one-time
    cleanup of `WIRELESS|DNO|YOUMAIL|PRIORITY` + reseed would be needed for strict scope.
  - If switching, set `CID_SWITCHPORTAL_CUSTOMER_ID=204`; job key becomes `cdr_sync:c204`.
- [ ] Agree a target RPS/p99 and capture a production baseline.
- [ ] Monitor `blocked_index` (313,407 now; ~16k CDR rows/day, ~10k new blocked/day). Plan
  the `roaring`/Bloom migration as it approaches 4M.
- [ ] Monitor DB growth (338MB now; ~16k CDR rows/day); watch disk/backups.
- [ ] Check GitHub Actions result for `smartAPI` (CI is configured; `gh` was not available on
  the host).

### P2 — cleanup

- [ ] After one release, drop `number_registry_legacy` (901,364 rows, ~half the DB size).
- [ ] Periodically run `deploy/vacuum.sh` / `db-growth.sh` (crons installed).
- [ ] Add a target/baseline load test command to CI or the runbook.
- [ ] Consider an admin/CLI view of `job_runs` (currently sqlite/journal).
- [ ] If exact arbitrary-range backfills are needed later, add an **in-process** one-shot
  (not a separate process) so the live block index is updated.

### Known limitations

- Portal session cookies expire; the client re-logs in once on 401/403. A hard auth failure
  marks the source failed and retries per policy.
- A non-empty page with no valid ANIs fails the run; check `CID_SWITCHPORTAL_ANI_FIELD` /
  `CID_SWITCHPORTAL_RECORDS_KEY`.
- `per_page` > 100 is rejected by Settings; the portal caps at 100 anyway.
- Today's data is not backfilled until the next daily run.
- The block index is in-process; a separate backfill process cannot update the serving index.
- Empty portal days (e.g., wireless on 2026-11-09) are marked `done` with 0 rows.
- `number_registry_legacy` doubles DB size until dropped.
- Auth/rate limit off means `/stats` and `/generate` are public.

---

## 13. Test plan (current)

- `tests/test_flags.py` — bit values, precedence, OR-only.
- `tests/test_generator.py` — RangeTable state bias, uniform sampling, exhaustion.
- `tests/test_block_index.py` — add/contains/rebuild, no removal.
- `tests/test_buffer.py` — flush, drop-on-full, shutdown, stop accepting.
- `tests/test_storage.py` — migration mapping/duplicates, partial-index claim, priority/block
  exclusion, stuck-row resolution, job resume/pinning, schema indexes.
- `tests/test_cdr_sync.py` — window/pagination, pinned page size, idempotency, invalid ANI,
  fail-loud schema drift, catch-up, retries, bounds, priority, customer scope.
- `tests/test_switchportal.py` — session login, relogin, query params, customer filter,
  envelope extraction, redacted errors.
- `tests/test_settings.py` — dotenv opt-in, CDR auth-mode gate.
- `tests/test_app.py` — DB-free hot path, health GET/HEAD, list predicates, `/priority`,
  buffer stats, blocked index.
- `tests/test_checker.py` — classification, retries, priority/block skip, CPU-only gate.
- `tests/test_cli.py` — list queries.
- `tests/test_security.py` — auth/rate-limit security.

---

## 14. Key commits / chronology

| Commit | Purpose |
|---|---|
| `522ed2d` | Baseline smartAPI implementation (flags, DB-free hot path, CDR sync) |
| `7e5696e` | Pin page size across resumed runs |
| `53c494f` | Startup catch-up, CPU-only gate, run/page bounds |
| `16b8430` | Fail loudly on portal schema drift; per-run counters; dry-run |
| `7432fca` | Resolve no-check rows instead of re-queueing |
| `e77a736` | Exclusive lists, `/priority`, buffer stats, index fixes |
| `9cf2be1` | Deploy hardening, dotenv opt-in, redacted portal errors |
| `3b434d4` | Reconcile contract/docs |
| `09582f8` | Session login, live `rows`/`src_number` fields |
| `1fd506d` | Production hardening, CDR retries, auth/rate defaults |
| `f3e4086` | HEAD support on health endpoints |
| `54729cd` | Customer scoping + `per_page=100` |
| (docs) | Production deployment/status updates |

Production is running the `54729cd` code; this `AGENTS.md` update is docs-only. The same file
is copied to `/opt/callerid-api/AGENTS.md` after updates.

---

## 15. Guardrails for the next agent

- Branch is `smartAPI`; do not force-push or rewrite `main`.
- Keep one process, `workers=1`; never introduce multi-instance in-memory state.
- Do not edit `vendor/did_intel/`; treat it as third-party.
- Never guess external URLs, credentials, schemas, or portal paths. The verified contract is
  in §8.1.
- Never log portal passwords, tokens, cookies, API keys, or query strings.
- Flags are OR-only; do not add normal code that clears them. A one-time operator correction
  requires an explicit decision, backup, and index rebuild.
- Do not deploy a separate CDR backfill process against the live DB without a plan to refresh
  the serving block index; prefer in-process catch-up.
- Keep `/generate` database-free.
- Keep tests and `ruff` green; one reviewable commit per change.
- Update this file when behavior, production config, or remaining work changes.
- `.env` is dev-only (`CID_LOAD_DOTENV=1`); production config lives in
  `/etc/callerid-api.env`.

---

## 16. Open questions (owner)

1. **Auth/rate limit:** resolved — intentionally disabled by owner decision (§12 "Locked
   decision"). Do not re-open.
2. **Customer scope:** keep all customers, or switch to `customer_id=204` (and if so, perform a
   one-time CDR-flag cleanup + 30-day reseed)?
3. **Target RPS/p99:** what load target should be guaranteed? Current indicative test is
   231 rps / p99 311ms at concurrency 20; sequential p99 16.2ms.
4. **Catch-up window after seeding:** leave 30 (resilient) or lower to 7/1?
5. **Legacy table:** when may `number_registry_legacy` be dropped?
6. **Scale threshold:** confirm the trigger for moving the block index to roaring/Bloom
   (contract says ~4–5M; current 313k).
7. **Customer 204 data:** if switching scope, is clearing the current all-customer CDR flags
   acceptable? It is the only way to get strict 204-only lists because flags are OR-only.

---

## 17. Full-project review (2026-12-10)

Verified at `b70624b`: `178 passed`, `ruff clean`, `/opt/callerid-api` identical to the repo.

Work status (2026-12-10, live): **194 passed, 84% branch coverage, ruff clean, pip-audit
clean**. CI: <https://github.com/simakanda/CallerID_API/actions>. The fixes are deployed and
verified live: `/health` 200, `PRAGMA user_version=2`, `claimed_at`/`page_attempts` present,
systemd watchdog heartbeat active, and the `OnFailure` alert unit installed.

Checklist for the follow-up work. Keep this current as items land.

### Skip — locked by owner

- [~] **Public unauthenticated / unrate-limited API.** `/etc/callerid-api.env` has
  `CID_API_KEY_REQUIRED=false` and `CID_RATE_LIMIT_ENABLED=false`; nginx has no `limit_req`.
  **SKIPPED by owner: no API key, no rate limiting.** Do not implement or propose it.

### P0 — correctness / serving

- [x] `deploy/db-growth.sh` now queries `numbers`/`state` and sources `ENV_FILE`; verified live
  (`rows=1,284,190`, `done/failed/pending` breakdown printed).
- [x] `Database.rollback()` added and used by `execute`, `execute_many`, `maintain`,
  `claim_batch`, `connect`, and `close()`.
- [x] `load_settings()` defaults aligned to `session`/`src_number`/`rows`; `_env_bool` raises on
  an unrecognised value. Tests added in `tests/test_settings.py`.
- [x] CDR page loop: duplicate/non-advancing page detection; per-page `page_attempts` counter;
  an unparseable page is skipped after `CID_CDR_RETRY_ATTEMPTS` while later pages still import.
  Tests added. **Residual:** an empty page mid-day still means `done` — the portal exposes no
  total in `fetch_page`; revisit if that changes. A skipped page is advanced past and is not
  re-imported by a later resume; recovering it needs a manual `job_runs` reset or a new backfill.
- [x] Test added for `cdr_sync` → live `BlockIndex` (`test_cdr_updates_the_live_block_index`).
- [x] `upsert_flags_many` preserves `state`/`next_attempt_at` for an in-flight `checking` row
  (test added).
- [x] **Deployed the Python fixes** on 2026-12-10. Migration was rehearsed on a consistent copy
  of the live DB first (rows unchanged, `quick_check=ok`), then rolled out with a pre-deploy
  backup.

### P1 — correctness / security hygiene

- [x] Claim tokens: `numbers.claimed_at` is set on claim and every terminal write
  (`save_verdict`/`defer`/`mark_failed`/`mark_done`) is scoped to the same claim; stale recovery
  uses `claimed_at`. Test added.
- [x] `add_flags_many` now updates the serving `BlockIndex` when one is wired, so the flag-write
  path cannot leave the hot-path filter stale. Test added.
- [x] `deploy/install.sh` generates a random key instead of the placeholder and uses
  `cidapi.autovoiceintegration.com`.
- [x] `linux_deploy.sh`: certbot failure is fatal (stops the service) unless
  `ALLOW_PLAINTEXT=1`.
- [x] `linux_deploy.sh` `EXIT` trap gated on `DEPLOY_OK`; a failed partial deploy stays stopped.
- [x] Root cron scripts are now `root:root` (repo deploy step + live `/opt`).
- [x] `callerid/db/buffer.py`: shutdown drain window 5 s → 30 s before counting drops.
- [x] `callerid/db/reports.py`: `/health` reads `numbers` (`SELECT 1 FROM numbers LIMIT 1`).
- [x] `requests` failures wrapped as sanitized `PortalError` (type name only, no URL/query).
- [x] `callerid/http/auth.py`: key comparison uses bytes; non-ASCII header test added.
- [x] In-flight guard is real: the middleware increments/decrements around `call_next`, so
  `LoadMonitor.in_flight` is observable by the checker.
- [x] `/generate` rejects `HEAD` with 405 and returns `Cache-Control: no-store` / `Vary`. Test
  added.

### P2 — ops / hardening / cleanup

- [x] `logrotate` config shipped and installed (`su root syslog`); dry-run verified.
- [x] `deploy/backup.sh`: `PRAGMA quick_check`, pre-migration retention; `deploy/restore.sh` added.
  Off-site replication is still open.
- [x] `deploy/callerid-api.service`: `StartLimit*`, `MemoryMax=2G`, `WatchdogSec=300`,
  `OnFailure=` (with `callerid-api-alert@.service`), and `Documentation=AGENTS.md`.
- [~] CI: permissions, timeout, concurrency, coverage (80% floor), and advisory `pip-audit` are
  in; actions are still tag-pinned rather than SHA-pinned.
- [x] Tests: no-network autouse fixture, `pytest-timeout=30`, `sleep` flake fixed, `/priority`
  auth added, and `scraper.py`/`ScrapeResult.from_mapping` covered.
- [x] Schema: versioned migrations (`PRAGMA user_version = 2`), partial-index predicates derived
  from `callerid.flags`, and a streaming block-index load.
- [x] Dead/duplicated: removed `reports.blocked_count`, `flags.has`, `statuses.TERMINAL`;
  `cli` now imports `LIST_PREDICATES`; `SwitchPortalClient.from_settings`; shared `phone.mask`.
- [x] Docs: root `README.md`, CI link, and `plan.md` carries a superseded banner.
- [~] Scale: startup migration still runs before serving; the block index streams into one set
  now, but the roaring/Bloom threshold remains a plan item.

---

*End of current contract. Update the status table and remaining-work checklist whenever the
production state changes.*
