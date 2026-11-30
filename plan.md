# CallerID_API

> **Status: implemented, tested, smoke-verified.** This document is the living description of
> how the application works and how it was built. The original brief is preserved verbatim in
> [Appendix A](#appendix-a--original-brief); the confirmed design decisions are in
> [Appendix B](#appendix-b--confirmed-decisions).

---

## 1. What the application does

A single FastAPI service with two lanes that share one process and one database.

**Request lane (high priority)** — `GET /generate?cid=…`

1. Normalize the caller's `cid` (strip non-digits, drop a leading `1`, require 10 digits).
2. **Queue the DNIS itself** via `enqueue_if_new` — it is checked like any other number, but only
   added if it has never been seen before. An existing whitelist/excludelist/pending/checking row
   keeps its status and is not reset.
3. Generate a candidate number, biased to the state of the caller's area code.
4. Look the candidate up in the registry:

   | Registry state | Action |
   |---|---|
   | `excluded` | discard it, generate another candidate |
   | `whitelisted` | return it |
   | unknown | return it **and** enqueue it for checking |

5. Return the 11-digit number as plain text.

So a single request can enqueue **two** numbers: the DNIS and the generated number. Both then
flow through the same background lane and the same reputation rules.

**Background lane (low priority)** — a single async worker

1. Do nothing while the CPU is hot or any `/generate` request is in flight.
2. Otherwise claim a batch of due `pending` numbers and send them to DIDRepChecker.
3. File each result: `Positive` → whitelist; a real negative verdict → excludelist;
   transient failures → back into the queue with exponential backoff.

The point of the split: the caller-facing path never waits on reputation checks, and checks
only consume spare capacity.

---

## 2. Project layout

```
CallerID_API/
├─ plan.md                      this document
├─ requirements.txt             runtime + test dependencies
├─ pytest.ini                   asyncio_mode=auto, testpaths=tests
├─ run.bat / run.sh             launchers (single worker by design)
├─ callerid/                    the application package
│  ├─ __init__.py
│  ├─ settings.py               env-driven configuration (CID_* variables)
│  ├─ generator.py              CSV table + CID normalization + serving policy
│  ├─ storage.py                SQLite registry: queue, whitelist, excludelist
│  ├─ loadmonitor.py            CPU hysteresis + in-flight counter
│  ├─ checker.py                background worker + result classification
│  ├─ app.py                    FastAPI app, routes, lifespan
│  └─ data/
│     └─ filtered_providers.csv NPA/NXX/Thousands/State/OCN table (copied from didapi)
├─ tests/
│  ├─ conftest.py               shared Settings fixture (tiny CSV + temp DB)
│  ├─ test_generator.py         22 cases
│  ├─ test_storage.py           8 cases
│  ├─ test_checker.py           12 cases
│  └─ test_app.py               7 integration cases
├─ vendor/
│  └─ did_intel/                vendored DIDRepChecker engine (scraper/cache/utils)
└─ .gitignore
```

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
| `CID_HOST` / `CID_PORT` | `0.0.0.0` / `5002` | uvicorn bind (5002 matches the old didapi) |
| `CID_BATCH_SIZE` | `100` | numbers per scrape call (DIDRepChecker caps at 500) |
| `CID_IDLE_SECONDS` | `5` | worker sleep when paused or idle |
| `CID_CPU_HIGH` | `70` | pause checking at/above this CPU % |
| `CID_CPU_LOW` | `50` | resume checking at/below this CPU % |
| `CID_CPU_SAMPLE_SECONDS` | `2` | load sampling cadence |
| `CID_MAX_RETRIES` | `5` | documented ceiling for transient retries |
| `CID_BACKOFF_BASE_SECONDS` | `30` | first retry delay |
| `CID_BACKOFF_CAP_SECONDS` | `21600` | retry delay ceiling (6 h) |
| `CID_MAX_GENERATE_ATTEMPTS` | `50` | resamples before returning 503 |
| `CID_RCK_RPS` | `5` | forwarded to DIDRepChecker's `requests_per_second` |
| `CID_RCK_CONCURRENCY` | `30` | forwarded to `concurrent_requests` |
| `CID_STALE_CLAIM_SECONDS` | `900` | reclaim `checking` rows older than this |

### 5.2 `generator.py` — the generation flow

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
    if status == "whitelisted":   return output, "whitelisted"
    await storage.enqueue_if_new(key)                 # no-op if already known
    return output, "new"
raise NoUsableNumber(...)                             # mapped to HTTP 503
```

`StatusLookup` is a small `Protocol`, so tests can substitute a fake with no database.

**Preserved quirk.** The reference keeps only the *first* digit of the `Thousands` column
(`thousands[0]`), which caps each NPA/NXX at 1000 possible numbers. That is intentional — it is
what produces today's output distribution — and it is documented so it is a conscious choice.

### 5.3 `storage.py` — the registry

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
                                 └──── defer (backoff) ◄─────┤
                                                             └─ transient error
   stale recovery: checking ──(updated_at older than cutoff)──► pending
```

`whitelisted` and `excluded` are terminal. `claim_batch` selects only `pending` rows whose
`next_attempt_at <= now`, so backoff is expressed purely in data — there is no in-memory timer
to lose on restart.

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

### 5.5 `checker.py` — the background worker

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
- a real negative verdict → `mark_excluded`
- transient, or a number missing from the response → `defer`

**Backoff**

```python
delay = min(base * (2 ** (attempts - 1)), cap)
```

A number that keeps failing simply stays `pending` with a distant `next_attempt_at`. It is never
silently dropped and never wrongly excluded. If the whole `scrape_async` call raises, every row
in the batch is deferred — no row is left stuck in `checking`.

### 5.6 `app.py` — wiring and HTTP

**Lifespan** does, in order: `storage.init()` → `recover_stale_claims()` → build the scraper from
`did_intel` (importing it via `sys.path` from `CID_DIDRC_SRC`) → `scraper.start()` → create the
`LoadMonitor` and `CheckWorker` as background tasks. Shutdown reverses it: stop both tasks, cancel
and await them, close the scraper, close storage.

| Route | Returns |
|---|---|
| `GET /generate?cid=` | plain text 11-digit number; 400 invalid CID; 503 if resampling is exhausted |
| `GET /health` | `OK` |
| `GET /stats` | per-status counts + load snapshot (CPU, paused, in_flight, thresholds) |
| `GET /whitelist?limit=&offset=` | page of whitelisted numbers |
| `GET /excludelist?limit=&offset=` | page of excluded numbers |
| `GET /pending?limit=&offset=` | page of queued numbers |

`/generate` increments the in-flight counter before generating and decrements it in a `finally`,
so the worker is guaranteed to see the request as active for its whole duration.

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
5. **Crash safety** — `pending` rows persist; `checking` rows are reclaimed after
   `CID_STALE_CLAIM_SECONDS`.
6. **Idempotent enqueue** — `INSERT OR IGNORE`; no duplicate queue entries.
7. **Transient errors never become exclusions** — only a real verdict can exclude.

---

## 8. Configuration and running

```bash
pip install -r requirements.txt
python -m callerid.app          # or run.bat / run.sh
```

Then:

```bash
curl "http://localhost:5002/health"                        # OK
curl "http://localhost:5002/generate?cid=19138452432"      # 11-digit number
curl "http://localhost:5002/generate?cid=9138452432"       # 11-digit number
curl "http://localhost:5002/stats"                         # counts + load
```

`workers=1` is not optional: the worker task and the in-memory load state are per-process.

---

## 9. Verification performed

**Unit and integration tests — 47 passing.**

| File | Cases | Covers |
|---|---|---|
| `test_generator.py` | 22 | CID normalization (valid/unusual/invalid), CSV loading, output format, state routing, fallback for unknown area codes, and all four `resolve()` paths (new, whitelisted, skip-excluded, exhaustion) |
| `test_storage.py` | 8 | enqueue idempotence, claim moves pending→checking, `next_attempt_at` respected, whitelist/exclude filing, defer increments attempts, stale-claim recovery, counts and listing |
| `test_checker.py` | 12 | classification of every reputation value, Positive→whitelist, Negative→excludelist, Timeout→deferred with backoff, missing result→deferred, scraper exception→whole batch deferred, paused worker performs no work |
| `test_app.py` | 7 | live ASGI app with a stubbed scraper: health, generate returns an 11-digit number and enqueues, invalid CID → 400, worker promotes pending → whitelisted, DNIS + generated number both enqueued, a known DNIS is not reset to `pending`, and a DNIS with a negative reputation lands in the excludelist |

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

**The DNIS is queued but does not influence serving.** It is enqueued before generation and
checked like any other number, but it is not part of the candidate/exclusion decision for the
returned number. A DNIS that comes back `Negative` goes to the excludelist and is never re-checked;
subsequent requests with that same `cid` still generate and return a number as usual.

**Two numbers per request.** Each `/generate` call can enqueue the DNIS plus the generated
number, so queue growth tracks request volume roughly 2×. `enqueue_if_new` keeps repeat callers
and repeat numbers from inflating it.

**Transient errors are retried, not judged.** RoboKiller timeouts, blocks, and parse failures
leave a number `pending` with exponential backoff up to 6 hours. Only a genuine verdict moves a
number to the excludelist. In practice this is what keeps the app correct when RoboKiller rate
limits us.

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

**DNIS is now checked too.** `/generate` enqueues the inbound DNIS alongside the generated
number. Both go through the same checker and the same whitelist/excludelist rules. The DNIS is
added only if it has never been seen (`enqueue_if_new`), so an existing verdict is never reset.
Implemented in `callerid/app.py` with three new integration tests in `tests/test_app.py`
(47 tests total).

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
