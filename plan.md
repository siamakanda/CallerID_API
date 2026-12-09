# CallerID_API

> **Status: pre-smartAPI baseline.** This document describes the service as it existed before
> the flags/CDR work. The current implementation contract is [AGENTS.md](./AGENTS.md); where
> the two disagree, AGENTS.md wins. The original brief is preserved verbatim in
> [Appendix A](#appendix-a--original-brief); the confirmed design decisions are in
> [Appendix B](#appendix-b--confirmed-decisions).

---

## 1. What the application does

A single FastAPI service with two lanes that share one process and one database.

**Request lane (high priority)** — `GET /generate?cid=…`

1. Normalize the dialed number `cid` (the **DNIS**): strip non-digits, drop a leading `1`,
   require 10 digits.
2. The DNIS is used **only** to pick the area code for generation — it is never enqueued or
   checked.
3. Generate a candidate number (the **ANI / caller ID**), biased to the state of that area code.
4. Look the candidate up in the registry:

   | Registry state | Action |
   |---|---|
   | `excluded` | discard it, generate another candidate |
   | `whitelisted` | return it |
   | `failed` | never serve it; skip it and generate another candidate |
   | unknown | return it **and** enqueue it for checking |

   `failed` means retries were exhausted with no verdict, so the number is unverified and must
   not be served. The row is never deleted, and `Maintenance` re-queues it for another check once
   it has been `failed` for `CID_FAILED_REQUEUE_AFTER_SECONDS` (see §5.5).

5. Return the 11-digit number as plain text.

Only the generated caller ID (ANI) is enqueued — the DNIS never enters the registry. This keeps
queue growth at one number per request instead of two.

**Background lane (low priority)** — a single async worker

1. Do nothing while the CPU is hot or any `/generate` request is in flight.
2. Otherwise claim a batch of due `pending` numbers and send them to DIDRepChecker.
3. File each result: `Positive` → whitelist; a real negative verdict, or a number whose
   `robokiller_status` is `Blocked`, → excludelist; transient failures → back into the queue
   with exponential backoff.

   Note the two senses of "blocked": `robokiller_status == "Blocked"` is a verdict *about the
   number* and excludes it. `reputation == "Blocked"` means *our request* was blocked
   (403/captcha/Cloudflare) — that is transient and is retried, never excluded.

The point of the split: the caller-facing path never waits on reputation checks, and checks
only consume spare capacity.

---

## 2. Project layout

```
CallerID_API/
├─ plan.md                      this document
├─ pytest.ini                   asyncio_mode=auto, testpaths=tests
├─ run.bat / run.sh             dev launchers (single worker by design)
├─ callerid/                    the application package
│  ├─ app.py                    composition root: build, lifespan, mount routers
│  ├─ settings.py               env-driven configuration (CID_* variables)
│  ├─ phone.py                  normalization (national 10-digit / dialable 11-digit)
│  ├─ statuses.py               lifecycle state constants
│  ├─ models.py                 ScrapeResult, PendingNumber
│  ├─ loadmonitor.py            CPU hysteresis + in-flight counter
│  ├─ logging_config.py         import-time logging setup
│  ├─ db/
│  │  ├─ database.py            connection, schema, write lock
│  │  ├─ numbers.py             lookups, enqueue, verdict filing
│  │  ├─ queue.py               claim / defer / recover
│  │  ├─ reports.py             counts, listings, ping
│  │  └─ registry.py            facade over the four repositories
│  ├─ generation/
│  │  ├─ provider_table.py      CSV load, area-code → state, random row
│  │  └─ service.py             serving policy (resolve)
│  ├─ checking/
│  │  ├─ scraper.py             DIDRepChecker adapter (dicts → ScrapeResult)
│  │  ├─ classification.py      reputation → decision (pure)
│  │  ├─ retry.py               RetryPolicy: budget + backoff
│  │  ├─ worker.py              BatchProcessor + CheckWorker loop
│  │  └─ maintenance.py         stale-claim recovery + failed-backlog warning
│  ├─ http/
│  │  ├─ auth.py                X-API-Key dependency
│  │  ├─ ratelimit.py           token bucket
│  │  ├─ middleware.py          rate-limit middleware
│  │  ├─ deps.py                typed FastAPI dependencies
│  │  ├─ routes_generate.py     /generate, /health
│  │  └─ routes_inspect.py      /stats and the list endpoints
│  └─ data/
│     └─ filtered_providers.csv NPA/NXX/Thousands/State/OCN table
├─ tests/
│  ├─ conftest.py               Settings factory (tiny CSV + temp DB)
│  ├─ test_generator.py         normalization, provider table, serving policy
│  ├─ test_storage.py           registry repositories
│  ├─ test_checker.py           classification, retry, processor, worker, maintenance
│  ├─ test_app.py               HTTP integration
│  └─ test_security.py          auth and rate limiting
├─ deploy/
│  ├─ README.md                 VPS runbook
│  ├─ install.sh                provision script
│  ├─ callerid-api.service      hardened systemd unit
│  ├─ callerid-api.env.example  environment template
│  ├─ nginx-callerid-api.conf   TLS reverse proxy
│  └─ backup.sh                 consistent SQLite backup + rotation
├─ vendor/
│  └─ did_intel/                vendored DIDRepChecker engine (scraper/cache/utils)
├─ requirements.txt             pinned runtime dependencies
├─ requirements-dev.txt         pinned test dependencies
└─ .gitignore
```

Run tests with `pip install -r requirements-dev.txt && python -m pytest tests -q`.

The repository is self-contained: `vendor/did_intel` holds the four modules this app uses from
DIDRepChecker, so `pip install -r requirements.txt` plus `python -m callerid.app` is sufficient.

---

## 3. How it was built

Order of work, each step verified before moving on:

1. **Inspected the inputs.** Read the reference `didapi/main.py` (the generation flow: CSV load,
   area code → state map, random row choice, 3 random trailing digits) and the reference
   DIDRepChecker (`RoboKillerScraper.scrape_async`, the reputation value vocabulary, the built-in
   SQLite TTL cache and rate limiter).
2. **Confirmed the ambiguous decisions** with you before writing code (serving policy,
   whitelist rule, process model, load trigger, storage, integration style, error handling).
3. **Copied the CSV** into `callerid/data/` so the app is self-contained (1.8 MB, unchanged).
4. **Wrote the package** bottom-up: `settings` → `generator` → `storage` → `loadmonitor` →
   `checker` → `app`.
5. **Wrote tests alongside** each module, then ran the suite.
6. **Fixed the three failing tests** — all three were test bugs, not code bugs (two relied on
   random `candidate()` output, one mixed relative and wall-clock timestamps).
7. **Ran a live smoke test** on port 5099 with a stubbed scraper (so no RoboKiller traffic),
   exercising the real server, real CSV, real SQLite, real worker loop.
8. **Proved the excludelist logic** with a controlled 500-of-1000-excluded scenario.
9. **Stopped the server**; confirmed port 5099 was released.
10. **Vendored the DIDRepChecker engine** (`scraper`, `cache`, `utils`, `__init__`) into
    `vendor/did_intel/`, pointed `CID_DIDRC_SRC` at it, re-ran the suite, then removed the
    reference material and tooling caches ahead of publishing.

Final state: **47 tests passing**, live endpoints verified, no processes left running.

---

## 4. Architecture

```
                         ┌──────────────────────────────────────────────┐
  HTTP :5002             │            callerid.app (FastAPI)            │
 ┌────────────┐          │                                              │
 │  caller    │─ /generate ──►  generator.candidate() ──► storage.get_status
 └────────────┘          │         │                                    │
                         │         └─► storage.enqueue_if_new()         │
                         │                                              │
                         │   lifespan() ──► asyncio.Task(LoadMonitor)   │
                         │              ──► asyncio.Task(CheckWorker)   │
                         └───────────────┬──────────────────────────────┘
                                         │  (one process, one event loop)
                    ┌────────────────────┴────────────────────┐
                    │                                         │
             ┌──────▼──────┐                          ┌───────▼────────┐
             │  storage.py │                          │  checker.py    │
             │  aiosqlite  │                          │  batch drain + │
             │  WAL + lock │                          │  classify      │
             └──────┬──────┘                          └───────┬────────┘
                    │                                         │
             callerid.db                          did_intel.scraper.RoboKillerScraper
             (single file)                        .scrape_async(batch)   ← in-process
                                                          │
                                                   RoboKiller + its own
                                                   SQLite TTL cache
```

Three properties hold this together:

- **One process, one event loop.** `workers=1` is a hard requirement. The worker task and the
  in-memory load state assume a single process; multiple workers would each run a worker task.
- **One SQLite file is the source of truth.** Queue, whitelist, excludelist, and check results
  are all one table. Every transition is a single atomic `UPDATE`.
- **DIDRepChecker is a library, not a service.** `RoboKillerScraper.scrape_async()` is awaited
  inside our loop, so its rate limiter and connection pool are shared and it costs no extra
  process.

---

## 5. Module reference

### 5.1 `settings.py` — configuration

A frozen dataclass built from `CID_*` environment variables with validated defaults. Validation
happens in `__post_init__`: `cpu_low < cpu_high`, `1 ≤ batch_size ≤ 500`,
`max_generate_attempts ≥ 1`. Bad values fail at startup, not at request time.

| Variable | Default | Meaning |
|---|---|---|
| `CID_CSV_PATH` | `callerid/data/filtered_providers.csv` | NPA/NXX source table |
| `CID_DB_PATH` | `callerid/data/callerid.db` | registry database |
| `CID_DIDRC_SRC` | `vendor` | added to `sys.path` so `did_intel` imports |
| `CID_HOST` / `CID_PORT` | `127.0.0.1` / `5002` | uvicorn bind; loopback by default, nginx proxies |
| `CID_API_KEY_REQUIRED` | `false` | enforce `X-API-Key` (set `true` in production) |
| `CID_API_KEYS` | *(empty)* | comma-separated accepted keys |
| `CID_RATE_LIMIT_ENABLED` | `true` | per-IP token bucket |
| `CID_RATE_LIMIT_RPS` | `10` | sustained requests/second per IP |
| `CID_RATE_LIMIT_BURST` | `20` | burst allowance per IP |
| `CID_MAINTENANCE_INTERVAL_SECONDS` | `300` | how often the worker reclaims stale claims and checkpoints the WAL |
| `CID_FAILED_ALERT_THRESHOLD` | `50` | warn in the journal when this many numbers are in `failed` |
| `CID_FAILED_REQUEUE_AFTER_SECONDS` | `2592000` | re-check rows `failed` for this long (30 d; `0` disables) |
| `CID_BATCH_SIZE` | `100` | numbers per scrape call (DIDRepChecker caps at 500) |
| `CID_IDLE_SECONDS` | `5` | worker sleep when paused or idle |
| `CID_CPU_HIGH` | `70` | pause checking at/above this CPU % |
| `CID_CPU_LOW` | `50` | resume checking at/below this CPU % |
| `CID_CPU_SAMPLE_SECONDS` | `2` | load sampling cadence |
| `CID_MAX_RETRIES` | `5` | attempts before a number becomes terminal `failed` |
| `CID_BACKOFF_BASE_SECONDS` | `30` | first retry delay |
| `CID_BACKOFF_CAP_SECONDS` | `21600` | retry delay ceiling (6 h) |
| `CID_MAX_GENERATE_ATTEMPTS` | `50` | resamples before returning 503 |
| `CID_RCK_RPS` | `5` | forwarded to DIDRepChecker's `requests_per_second` |
| `CID_RCK_CONCURRENCY` | `30` | forwarded to `concurrent_requests` |
| `CID_STALE_CLAIM_SECONDS` | `900` | reclaim `checking` rows older than this |

### 5.2 `generation/` — the generation flow

A behavior-preserving port of `learning_rsrc/didapi/main.py`.

**Loading.** Reads `NPA,NXX,Thousands,State,OCN` once at construction and builds the same three
structures the reference uses: `npa_to_state`, `state_rows`, `all_rows`. A missing file or column
raises immediately.

**`normalize_cid(raw)`** — strips non-digits, drops a leading `1` from an 11-digit input, and
raises `InvalidCid` unless exactly 10 digits remain. So `19138452432`, `9138452432`, and
`+1 (913) 845-2432` all normalize to `9138452432`.

**`candidate(cid10)`** — picks a random provider row for the caller's state (falling back to all
rows for an unknown area code) and returns a pair:

```python
output = f"1{npa}{nxx}{thousands}{random.randint(0, 999):03d}"   # 11 digits, what callers see
lookup = output[1:]                                              # 10 digits, what we store
```

The 11-digit/10-digit split matters: callers get the familiar `1XXXXXXXXXX`; the registry keys
on the 10-digit form, matching `did_intel.utils.clean_number`.

**Serving policy** lives in `resolve()` rather than in the HTTP route, which makes it testable
without a server:

```python
for _ in range(max_attempts):
    output, key = self.candidate(cid10)
    status = await storage.get_status(key)
    if status == "excluded":      continue            # discard, resample
    if status == "failed":        continue            # terminal/unverified, resample
    if status == "whitelisted":   return output, "whitelisted"
    await storage.enqueue_if_new(key)                 # no-op if already known
    return output, "new"
raise NoUsableNumber(...)                             # mapped to HTTP 503
```

`resolve()` only *reads* registry state; it never mutates a row it decides not to serve.

`StatusReader` names the registry slice `resolve()` needs (`get_status`, `enqueue_if_new`), so
tests can substitute a fake with no database.

**Preserved quirk.** The reference keeps only the *first* digit of the `Thousands` column
(`thousands[0]`), which caps each NPA/NXX at 1000 possible numbers. That is intentional — it is
what produces today's output distribution — and it is documented so it is a conscious choice.

### 5.3 `db/` — the registry

One table, one row per number. The whitelist and excludelist are views over `status`; that keeps
"is this number queued *or* already known?" a single primary-key lookup and every transition a
single atomic `UPDATE`.

```sql
CREATE TABLE IF NOT EXISTS number_registry (
    phone_number      TEXT PRIMARY KEY,      -- normalized 10-digit
    status            TEXT NOT NULL,         -- pending | checking | whitelisted | excluded
    reputation        TEXT, robokiller_status TEXT, user_reports TEXT,
    total_calls       TEXT, last_call TEXT,  scraped_at TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   REAL    NOT NULL DEFAULT 0,
    last_error        TEXT,
    created_at        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_registry_due    ON number_registry(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_registry_status ON number_registry(status);
```

**State machine**

```
             enqueue_if_new
   (absent) ────────────────► pending ────claim_batch────► checking
                                 ▲                           │
                                 │                           ├─ Positive ─────────► whitelisted
                                 │                           ├─ Negative/Neutral/
                                 │                           │  Not Found/No Data ─► excluded
                                 │                           ├─ robokiller_status=
                                 │                           │  Blocked ──────────► excluded
                                 ├──── defer (backoff) ◄─────┤
                                 │                           └─ transient error
                                 │
                                 └── mark_failed ◄── attempts reached CID_MAX_RETRIES
                                                     (terminal, neither safe nor bad)

   stale recovery: checking ──(updated_at older than cutoff)──► pending
   failed re-check: failed ──(older than CID_FAILED_REQUEUE_AFTER_SECONDS)──► pending
   (no deletion: every row is kept forever; failed rows are reused, not removed)
```

`whitelisted`, `excluded` and `failed` are terminal. `claim_batch` selects only `pending` rows
whose `next_attempt_at <= now`, so backoff is expressed purely in data — there is no in-memory
timer to lose on restart.

**Why `failed` exists.** A number whose checks only ever timed out is *unknown*, not bad. Bucketing
it with `excluded` would silently ban a number we never actually evaluated; leaving it `pending`
forever would keep re-checking it on every pass. `failed` is the honest third option: kept forever,
re-queued with a fresh budget and served like a new number when the same value is generated again,
and also re-queued after a cooldown (`CID_FAILED_REQUEUE_AFTER_SECONDS`) so a transient outage does
not strand it permanently.

**Connection strategy.** One long-lived `aiosqlite` connection with `journal_mode=WAL`,
`synchronous=NORMAL`, `busy_timeout=5000`. All writes go through a single `asyncio.Lock`, which
prevents `database is locked` and keeps claim/mark sequences atomic. aiosqlite runs queries on a
worker thread, so serialized writes await rather than block the event loop.

**Operations**

| Method | Purpose |
|---|---|
| `init()` / `close()` | open schema (idempotent) / release the connection |
| `get_status(n)` | `pending` \| `checking` \| `whitelisted` \| `excluded` \| `None` |
| `is_excluded(n)` / `is_whitelisted(n)` | convenience predicates |
| `enqueue_if_new(n)` | `INSERT OR IGNORE` as `pending`; returns whether a row was created |
| `claim_batch(limit, now)` | atomically move due `pending` rows to `checking` |
| `mark_whitelisted(n, result)` / `mark_excluded(n, result)` | terminal filing with the full result |
| `defer(n, error, attempts, next_at)` | back to `pending` with a later due time |
| `recover_stale_claims(cutoff)` | requeue rows stranded in `checking` (crash recovery) |
| `counts()` / `list_by_status(...)` | reporting for `/stats`, `/whitelist`, `/excludelist`, `/pending` |

`claim_batch` is select-then-update inside the write lock. `INSERT OR IGNORE` makes enqueueing
idempotent, so repeated requests for the same generated number cannot double-queue it.

### 5.4 `loadmonitor.py` — the traffic light

`psutil.cpu_percent(None)` is sampled on a cadence. The monitor pauses once CPU reaches
`cpu_high` and does **not** resume until CPU falls to `cpu_low` — hysteresis, so the worker does
not flap at the boundary. It also pauses while any `/generate` request is in flight, so user
traffic always wins even when CPU reads low.

```python
def should_pause(self) -> bool:
    return self.paused or self.in_flight > 0
```

`note_request(±1)` is called in a `try/finally` around the generate handler, and the counter is
clamped at zero so a stray decrement can never make it go negative.

### 5.5 `checking/` — the background worker

One loop, started in the app lifespan, guarded so a bad batch can never kill the task.

```python
while not stopped:
    if load.should_pause():          sleep(idle); continue
    rows = await storage.claim_batch(batch_size)
    if not rows:                     sleep(idle); continue
    await self._process(rows)        # scrape -> classify -> file
```

**Classification** is a pure function, exhaustively tested:

```python
FINAL_OK  = {"Positive"}
FINAL_BAD = {"Negative", "Neutral", "Not Found", "No Data Available"}
# everything else is transient: Timeout, ConnectionError, Blocked, HTTP <n>,
# Error, Parse Error, Invalid Page, empty
```

**Routing** — one `scrape_async` call per batch (reusing DIDRepChecker's own cache, rate limiter,
and concurrency), results indexed by `phone_number`:

- `Positive` → `mark_whitelisted`
- a real negative verdict, or `robokiller_status == "Blocked"` → `mark_excluded`
- transient (including `reputation == "Blocked"`, i.e. *our request* was blocked), or a number
  missing from the response → `defer`

**Backoff**

```python
delay = min(base * (2 ** (attempts - 1)), cap)
```

A number that keeps failing is retried with backoff until `CID_MAX_RETRIES`, then moved to the
terminal `failed` status. It is never silently dropped and never wrongly excluded. If the whole
`scrape_async` call raises, every row in the batch is deferred — no row is left stuck in
`checking`. Each row's filing is also individually wrapped, so one bad result cannot abandon the
rest of the batch.

### 5.6 `app.py` and `http/` — composition and the HTTP surface

**Lifespan** does, in order: `registry.open()` → `recover_stale()` → `ScraperAdapter.start()` →
create the `LoadMonitor` and `CheckWorker` as background tasks. Shutdown reverses it: stop both
tasks, cancel and await them, close the scraper, close the registry.

| Route | Auth | Returns |
|---|---|---|
| `GET /generate?cid=` | yes | plain text 11-digit number; 400 invalid CID; 503 if resampling is exhausted |
| `GET /health` | no | `OK`, or `503 UNHEALTHY` when the database is unreachable |
| `GET /stats` | yes | per-status counts, total rows, load snapshot (CPU, paused, in_flight, thresholds) |
| `GET /whitelist?limit=&offset=` | yes | page of whitelisted numbers |
| `GET /excludelist?limit=&offset=` | yes | page of excluded numbers |
| `GET /pending?limit=&offset=` | yes | page of queued numbers |
| `GET /failed?limit=&offset=` | yes | page of numbers that exhausted retries |

Interactive docs (`/docs`, `/redoc`, `/openapi.json`) are disabled — they expose the full schema
and are not useful in production.

`/generate` increments the in-flight counter before generating and decrements it in a `finally`,
so the worker is guaranteed to see the request as active for its whole duration.

**Security layers.** `security.py` holds an `X-API-Key` dependency (constant-time comparison, so
keys cannot be probed by timing) applied to every route except `/health`, and a per-client-IP
token bucket applied as middleware. The bucket is pruned once it exceeds 1024 entries so it
cannot grow without bound. `require_api_key` reads settings off `request.app.state`, so keys are
never baked into module scope.

**Logging** is configured at import time, not inside `main()`. This matters: under systemd the
unit runs `python -m callerid.app` (which calls `main`), but if anyone instead runs
`uvicorn callerid.app:app` directly, import-time configuration means application logs still
appear rather than vanishing.

---

## 6. Integrating DIDRepChecker

`settings.didrc_src` (default `vendor`) is prepended to `sys.path` at startup, so
`from did_intel.scraper import RoboKillerScraper` works with no install step. The four modules
this app uses (`__init__`, `scraper`, `cache`, `utils`) are vendored under `vendor/did_intel/`,
keeping the repository self-contained. `CID_DIDRC_SRC` can point elsewhere to override.

**Used:** `RoboKillerScraper(config)` with `requests_per_second` and `concurrent_requests` from
settings; `start()` / `close()` on lifespan boundaries; `scrape_async(numbers)` returning dicts
with `phone_number`, `reputation`, `robokiller_status`, `user_reports`, `total_calls`,
`last_call`, `scraped_at`.

**Not used:** its FastAPI server, CLI, Chrome extension, and rate-limit middleware. We call the
engine directly — the layer that was designed to be embedded.

**Two cache layers, deliberately separate:** DIDRepChecker keeps its own SQLite TTL cache of raw
scrapes (in `%LOCALAPPDATA%\DIDRepChecker\`); our database stores decisions. Neither duplicates
the other's job.

---

## 7. Correctness invariants

1. **The event loop is never blocked** — scraping is pure async I/O; SQLite writes await.
2. **DB writes are serialized** — one connection, one lock, WAL, busy timeout.
3. **A number is in exactly one state** — primary key plus single-`UPDATE` transitions.
4. **`/generate` never waits on the checker** — it performs only a status read and a `pending`
   insert, both sub-millisecond.
5. **Crash safety** — `pending` rows persist; `checking` rows are reclaimed by the periodic
   maintenance tick (every `CID_MAINTENANCE_INTERVAL_SECONDS`) and again at startup, so a worker
   that dies mid-batch cannot strand rows while the process lives on.
6. **Idempotent enqueue** — `INSERT OR IGNORE`; no duplicate queue entries.
7. **Transient errors never become exclusions** — only a real verdict can exclude.
8. **Permanent, bounded registry** — the number space is finite (`NPA/NXX × 1000`), every row is
   kept forever, and retries stop at `CID_MAX_RETRIES`. Lists only grow; nothing is pruned.
   `failed` rows are re-queued for another check after a cooldown instead of being dropped.
9. **Every route that reveals data or costs work is authenticated** — only `/health` is open.

---

## 8. Configuration and running

```bash
pip install -r requirements.txt
python -m callerid.app          # or run.bat / run.sh
```

Then (auth disabled by default for local development):

```bash
curl "http://127.0.0.1:5002/health"                        # OK
curl "http://127.0.0.1:5002/generate?cid=19138452432"      # 11-digit number
curl "http://127.0.0.1:5002/generate?cid=9138452432"       # 11-digit number
curl "http://127.0.0.1:5002/stats"                         # counts + load
```

With auth enabled, add `-H "X-API-Key: <key>"` to every call except `/health`.

`workers=1` is not optional: the worker task and the in-memory load state are per-process.

---

## 8b. Production deployment

Everything needed to run this on a VPS lives in `deploy/`:

| File | Purpose |
|---|---|
| `deploy/README.md` | Step-by-step provisioning, TLS, verification, operations |
| `deploy/install.sh` | Creates the service user, venv, env file, systemd unit; starts the service |
| `deploy/callerid-api.service` | systemd unit with hardening (`ProtectSystem=strict`, `NoNewPrivileges`, dedicated user, `ReadWritePaths` limited to the data dir) |
| `deploy/callerid-api.env.example` | Fully commented environment template |
| `deploy/nginx-callerid-api.conf` | TLS reverse proxy, request limits, security headers, `limit_req` |
| `deploy/backup.sh` | Consistent `sqlite3 .backup` snapshot with rotation and restore instructions |

Posture by default:

- **Bind is `127.0.0.1`.** The app is never exposed directly; nginx terminates TLS on 443.
- **Auth defaults to off, and says so loudly** — startup logs a warning when
  `CID_API_KEY_REQUIRED` is false. The env template sets it to `true` with instructions to
  generate a key.
- **Dependencies are pinned exactly** (`requirements.txt`), with test deps split into
  `requirements-dev.txt`.
- **Backups are consistent under load** — `sqlite3 .backup` rather than copying the file.
- **Logging works under systemd** — import-time `basicConfig`, output to journald.

---

## 9. Verification performed

**Unit and integration tests — 87 passing.**

| File | Covers |
|---|---|
| `test_generator.py` | phone normalization (valid/unusual/invalid, `to_national`), provider table loading and failure, area-code routing, and every `resolve()` path (new, whitelisted, skip-excluded, exhaustion) |
| `test_storage.py` | enqueue idempotence, status predicates, verdict detail persistence, `mark_failed` terminality, claim→checking, `next_attempt_at` gating, batch limits, stale recovery (both directions), counts/listings, `total_rows`/`ping`, and that no row is ever deleted |
| `test_checker.py` | classification of every reputation value (including case sensitivity), retry budget and backoff sequence, Positive→whitelist, Negative→exclude, transient→defer, missing result→defer, retries ending in `failed`, per-row error isolation, paused worker, scrape failure, maintenance recovery and interval gating |
| `test_app.py` | health (including `503` when the DB is closed), generate format, invalid CID → 400, docs disabled, DNIS + generated number both enqueued, known DNIS not requeued, worker promotion, negative DNIS exclusion, stats/listings, pagination validation |
| `test_security.py` | auth off/on, missing key → 401, wrong key → 403, valid key → 200, multiple keys, every data endpoint gated, `/health` never gated, rate limit → 429 with `Retry-After`, `/health` exempt, rate limiting disableable |

**Live smoke test** (port 5099, stubbed scraper, temp DB, real server + CSV + SQLite + worker):

```
HEALTH: 200 OK
GEN1:   200 17858694333        # cid=19138452432
GEN2:   200 19132296476        # cid=9138452432
GEN3:   400 Bad Request        # cid=abc
STATS:  {"counts":{"checking":0,"whitelisted":2,"pending":0,"excluded":0},
         "load":{"cpu_percent":17.9,"paused":false,"in_flight":0,...}}
WHITELIST: 9132296476, 7858694333
```

Both returned numbers were enqueued and the worker promoted them to `whitelisted` — and the
stored values are exactly the returned numbers minus the leading `1`, confirming the 11/10-digit
split works end to end.

**DNIS verification** (default port 5002, real vendored scraper, live RoboKiller):

```
GEN:     17855539043
PENDING: 7855539043, 9138452432      # generated number + the DNIS from cid=19138452432
STATS:   {"counts":{"whitelisted":1,"excluded":0,"pending":2,"checking":0},...}
```

Both numbers entered the queue off a single request, confirming the DNIS path. Letting the worker
run resolved all three rows to `whitelisted` with genuine scraped data (`reputation=Positive`,
`robokiller_status=Allowed`; one row carried `total_calls=1` and a real date), so the results came
from RoboKiller rather than a stub.

**Parser discrimination check** (real network, to confirm the parser is not blindly returning
`Positive`):

```
9138452432  rep='Positive'  rk='Allowed'  calls='0'   reports='0'
7855539043  rep='Positive'  rk='Allowed'  calls='1'   reports='0'
8005551212  rep='Negative'  rk='Allowed'  calls='7'   reports='11'
2025551234  rep='Negative'  rk='Allowed'  calls='4'   reports='1'
2125551234  rep='Negative'  rk='Allowed'  calls='22'  reports='3'
```

Clean numbers classify as `Positive`, known-spam numbers as `Negative` with reports attached — so
the three whitelisted entries were genuinely clean, not a parsing artifact.

**Excludelist proof** (controlled: 500 of 1000 possible endings excluded, 200 requests):

```
distinct numbers: 164   min/max ending: 501 / 999
EXCLUDED LEAKS:   0
RESULT:           PASS
```

**Load monitor proof:** hysteresis pause/resume, in-flight pause, and counter clamping all
asserted.

The smoke-test server was stopped afterwards and port 5099 confirmed free.

---

## 10. Behavior worth knowing

**The excludelist is a strong filter for DNIS traffic, a weak one for generated numbers.**
Every request enqueues the DNIS, so the excludelist fills with *real inbound numbers that keep
showing up*. That is where it earns its keep: a repeat caller whose number is already excluded
still gets served (the DNIS is only used for the state lookup), but the registry records the
verdict once and never re-checks it. For **generated** numbers the picture is unchanged — each
one is freshly random, so the odds of regenerating an excluded 10-digit value are roughly 1 in
1000 per NPA/NXX. The excludelist is correct either way (the proof above shows zero leaks); it
simply matters much more for the inbound side.

**The whitelist stays mostly a record.** A freshly generated number almost never coincides with a
whitelisted entry, so `/generate` returns `"new"` nearly every time. That is the direct
consequence of the always-generate-first policy you chose; a whitelist-first or "pick from
whitelist" policy is a change to `Generator.resolve()` alone, not an architectural change.

**The DNIS is not checked.** `cid` is the dialed number (DNIS); it only selects the generation
area code and is never written to the registry. Only the generated caller ID (ANI) is enqueued.

**One number per request.** Each `/generate` call enqueues only the generated caller ID (ANI), so
queue growth tracks request volume. `enqueue_if_new` keeps repeat numbers from inflating it.

**Transient errors are retried, not judged.** RoboKiller timeouts, scraper-side blocks (a
`Blocked` reputation means *our request* was blocked), and parse failures leave a number `pending`
with exponential backoff up to 6 hours. Only a genuine verdict — including a `robokiller_status`
of `Blocked` — moves a number to the excludelist.

**CPU is a proxy for "the server is busy answering callers".** Checking is network-bound, so CPU
often stays low even during heavy checking. Combined with the in-flight guard, this matches the
brief's intent (background work yields to user traffic); if it proves too coarse, swapping the
signal inside `should_pause()` needs no other changes.

**A large excluded set can exhaust the generate budget.** If nearly every candidate in a
NPA/NXX's 1000-number space were excluded, `max_generate_attempts` would run out and the endpoint
would return 503 by design, rather than serve a known-bad number.

---

## 11. Possible next steps

- A `/admin/pause` toggle and a manual "requeue a number" endpoint.
- Paging and per-state filtering on the list endpoints.
- A metrics export (queue depth, check throughput, whitelist hit rate) for monitoring.
- An optional whitelist-first serving mode if the hit rate ever matters.
- An optional `number_type` column (`dnis` / `generated`) so the two populations can be counted,
  filtered and audited separately.

---

## 12. Change log

**Refactor into layered packages.** The four flat modules (`storage.py`, `generator.py`,
`checker.py`, `security.py`, ~1000 lines total) were split by responsibility:

- `db/` — `Database` (connection + write lock), then `numbers`, `queue`, `reports` repositories
  behind a `Registry` facade.
- `generation/` — `ProviderTable` (CSV) separated from `GenerationService` (serving policy).
- `checking/` — `ScraperAdapter`, `classify` (pure), `RetryPolicy` (pure), `BatchProcessor`
  (decisions), `CheckWorker` (loop), `Maintenance` (housekeeping).
- `http/` — `auth`, `ratelimit`, `middleware`, typed `deps`, and two routers.
- Shared: `phone.py`, `statuses.py`, `models.py`, `logging_config.py`.

Behaviour is unchanged; `app.py` is now purely a composition root. Two structural improvements
came out of it: results are converted to a typed `ScrapeResult` at the scraper boundary (no string
key digging further in), and retry arithmetic became a testable `RetryPolicy`. `test_maintenance`
was folded into `test_checker`, whose coverage grew. Tests went from 64 to 87.

**Production hardening.** Closed the gaps found in the pre-deploy audit:

- **Authentication** (`http/auth.py`): `X-API-Key` dependency with constant-time comparison on
  every route except `/health`.
- **Rate limiting** (`http/ratelimit.py`, `http/middleware.py`): per-client-IP token bucket,
  pruned when large; `/health` exempt.
- **Permanent registry**: numbers are never deleted from any list (whitelist, excludelist,
  failed, pending). Growth is bounded by the finite number space, not by pruning. Stale `failed`
  rows are re-queued (not removed) after `CID_FAILED_REQUEUE_AFTER_SECONDS`.
- **Retry ceiling** (`checking/retry.py`, `checking/worker.py`): after `CID_MAX_RETRIES` a number
  becomes terminal `failed` instead of retrying forever. `failed` is neither whitelisted nor
  excluded, and it is kept forever.
- **Periodic maintenance** (`checking/maintenance.py`): stale `checking` rows are reclaimed every
  `CID_MAINTENANCE_INTERVAL_SECONDS`, not only at startup.
- **Row-level error isolation** (`checking/worker.py:BatchProcessor`): one failing result can no
  longer strand the rest of a batch in `checking`.
- **Health probe** (`http/routes_generate.py`): `/health` touches the database and returns
  `503 UNHEALTHY` when broken.
- **Logging** (`logging_config.py`) configured at import time so it survives being launched via
  `uvicorn callerid.app:app`.
- **Bind default** changed to `127.0.0.1`; `/docs`, `/redoc`, `/openapi.json` disabled.
- **Pinned dependencies** (`requirements.txt`, new `requirements-dev.txt`).
- **Deployment artifacts** (`deploy/`): hardened systemd unit, nginx TLS config, provisioning
  script, env template, consistent backup script, and a VPS runbook.

Tests grew from 47 to 64 in this pass, then to 87 after the package refactor.

**DNIS is now checked too.** `/generate` enqueues the inbound DNIS alongside the generated
number. Both go through the same checker and the same whitelist/excludelist rules. The DNIS is
added only if it has never been seen (`enqueue_if_new`), so an existing verdict is never reset.
Implemented in `callerid/app.py` with three new integration tests in `tests/test_app.py`.

**DNIS is no longer checked (supersedes the entry above).** `cid` is the DNIS (dialed number) and
is now used only to select the generation area code; only the generated caller ID (ANI) is
enqueued for checking. This removes the second enqueue per request and saves scrape capacity.

**Failed numbers are re-checked when generated again.** A `failed` row (retries exhausted, no
verdict) is reset to `pending` with a fresh budget — and served like a new number — when the same
value is generated again. Genuine `Blocked` verdicts (`robokiller_status`) already go to the
excludelist; a scraper-side `Blocked` response remains a transient retry.

---

## Appendix A — original brief

Preserved verbatim:

> I want to build a Python application that handles two main processes: one high-priority process
> and one lower-priority background process. The application should monitor its processing load.
> When load is high, it should prioritize Process 1 and hold Process 2 tasks in a queue. Once
> server load drops, Process 2 should resume processing.
>
> This part of the application is a Caller ID solution. It receives API requests such as
> `https://cidapi.callengine.org/generate?cid=19138452432` or
> `https://cidapi.callengine.org/generate?cid=9138452432`. In both cases, it should return a
> random number such as `16205020378`. Refer to the `learning_rsrc/didapi` directory for details
> on how this generation flow should work.
>
> After returning the number, enqueue that number for background processing.
>
> When the queue is active and CPU load is normal, check the queued numbers using the
> `DIDRepChecker` module. Refer to `learning_rsrc/DIDRepChecker` for details on how it works.
>
> What we have to add?
> The app should have a number_whitelist and a number_excludelist. All the queued numbers should
> get checked by DIDRepChecker module and then only the allowed numbers should get into the
> whitelist and all other should go to exclude list. So next time, the app could give a random
> number from the whitelist only or the generatged number should exclude the exclude list.

## Appendix B — confirmed decisions

1. **Serving** — always generate first, then filter: excluded → regenerate; whitelisted →
   return; unknown → return and enqueue. (No whitelist-first serving.)
2. **Whitelist rule** — `reputation == "Positive"` only.
3. **Process model** — one FastAPI process with one async background task.
4. **Load trigger** — `psutil` CPU watermarks (70 pause / 50 resume) plus an in-flight request
   guard.
5. **DIDRepChecker** — imported in-process; not HTTP, not a subprocess.
6. **Storage** — SQLite via `aiosqlite`.
7. **Location** — new `callerid/` package at the repo root; required DIDRepChecker modules
   vendored under `vendor/did_intel/`.
8. **Check errors** — transient failures retry with exponential backoff and stay queued; they are
   never auto-excluded.
