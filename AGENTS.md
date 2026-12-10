# AGENTS.md — CallerID_API "smartAPI"

This file is the implementation contract for coding agents working on this branch
(`smartAPI`). It supersedes `plan.md` where they disagree.

Read this before changing code. Keep it current when decisions change.

---

## 1. Mission

Evolve the existing CallerID_API service — do **not** rewrite it — so that it:

1. Adds a daily SBC CDR sync that imports Wireless, DNO, YouMail, and Priority Good Numbers.
2. Replaces the single-valued `status` model with a flags bitmask so one number can carry
   several reasons and a Priority mark at once.
3. Moves the `/generate` hot path off the database entirely (in-memory block index + buffered
   enqueue).
4. Keeps the existing load gate, retry/backoff, and "only a real verdict excludes" safeguard.
5. Raises the load thresholds to 75% pause / 60% resume, configurable.

The existing layered `callerid/` package stays. The target layout below is a **logical**
mapping onto it; do not rename or move packages wholesale.

### Non-goals (do not build)

- Postgres or a separate worker process. One process, one writer, `workers=1`.
- Multiple API instances or horizontal scaling.
- Whitelist-first or weighted Priority serving. (Priority is "skip checks only" — see §5.)
- Bloom filter / `pyroaring`. Stay on `set[int]` until blocked numbers exceed ~5M.
- APScheduler. Use one plain asyncio loop plus `job_runs`.
- Changing the CSV `Thousands[0]` distribution quirk.
- Deleting rows. The registry is permanent; flags are OR-ed only.

---

## 2. Current state (baseline)

- Package: `callerid/` (FastAPI + aiosqlite + psutil + vendored `did_intel` scraper).
- One table `number_registry`, statuses `pending|checking|whitelisted|excluded|failed`.
- `/generate` does one `get_status` DB read per candidate, then `enqueue_if_new`.
- Background `CheckWorker` scrapes `pending` rows, classifies, retries with backoff.
- Production DB (as of this spec): ~855k rows, ~834k whitelisted, ~20.5k excluded,
  ~123 failed, ~87k new rows/day, ~152 MB.
- Load defaults are 70/50. Single systemd service, nginx reverse proxy on `127.0.0.1:5002`.
- Tests: `python -m pytest tests -q`; lint: `ruff check callerid tests`.

Capture a latency baseline of `/generate` before starting step 2.

---

## 3. Target stack

| Concern | Choice |
|---|---|
| Language/API | Existing Python + FastAPI + uvicorn, `workers=1` |
| Store | SQLite WAL via `aiosqlite` (single connection + write lock) |
| Hot-path lookup | In-memory `BlockIndex` (`set[int]`) |
| Hot-path enqueue | Bounded `asyncio.Queue` + background batched writer |
| Scheduler | Plain asyncio daily job (no APScheduler) |
| HTTP client | `requests` (sync; run via `asyncio.to_thread`) |
| Load sampling | `psutil` (existing) |
| Config | Extend the existing frozen-dataclass `callerid/settings.py` |
| Deploy | Existing systemd + nginx; add modest `Nice=`/`CPUWeight=` |

Add `requests` to `requirements.txt`. Do **not** add `pydantic-settings`; extend the
existing settings dataclass.

`load_settings()` also reads a local `.env` (without overriding real environment variables) so
development can use `PORTAL_USERNAME`/`PORTAL_PASSWORD`. Production still uses systemd's
`EnvironmentFile`.

### Module mapping (logical layer → existing path)

| Logical layer | Path |
|---|---|
| `api` | `callerid/http/` (`routes_generate.py`, `routes_inspect.py`, `auth.py`, `ratelimit.py`, `middleware.py`) |
| `domain` | `callerid/phone.py`, `callerid/statuses.py`, new `callerid/flags.py` |
| `generation` | `callerid/generation/provider_table.py`, `service.py` |
| `registry` | `callerid/db/` + new `callerid/db/block_index.py`, `callerid/db/buffer.py` |
| `workers` | `callerid/checking/worker.py`, `callerid/loadmonitor.py` |
| `jobs` | new `callerid/jobs/cdr_sync.py`; move `checking/maintenance.py` under `callerid/jobs/` only if it stays a pure move |
| `adapters` | `callerid/checking/scraper.py` (RoboKiller), new `callerid/adapters/switchportal.py` |
| `config` | `callerid/settings.py` |

---

## 4. Data model

### 4.1 Flags

`callerid/flags.py`:

```python
ALLOWED    = 1 << 0   # 1   verified good (or trusted)
PRIORITY   = 1 << 1   # 2   Priority Good Number (skip checks only)
RK_EXCLUDE = 1 << 2   # 4   RoboKiller says exclude
WIRELESS   = 1 << 3   # 8   SBC CDR wireless ANI
DNO        = 1 << 4   # 16  SBC CDR Do-Not-Originate
YOUMAIL    = 1 << 5   # 32  SBC CDR YouMail
BLOCK_MASK = RK_EXCLUDE | WIRELESS | DNO | YOUMAIL  # 60
```

Rules:

- The block/allow reason is the bitmask. `state` is lifecycle only.
- **Serving rule: blocked iff `flags & BLOCK_MASK != 0`. Any block bit wins over ALLOWED/PRIORITY.**
- Flags are **only ever OR-ed in**. Nothing clears a flag. CDR sync and the RoboKiller worker
  cannot clobber each other.
- These flags are independent; a number may be `PRIORITY|WIRELESS` (still blocked, because
  block wins).

### 4.2 Schema

Rename the physical table to `numbers` and add `flags`/`state`. Keep the existing verdict
columns for audit and `/stats`.

```sql
CREATE TABLE IF NOT EXISTS numbers (
    number            INTEGER PRIMARY KEY,   -- national 10-digit, no leading 1
    flags             INTEGER NOT NULL DEFAULT 0,
    state             TEXT    NOT NULL DEFAULT 'pending',  -- pending|checking|done|failed
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   REAL    NOT NULL DEFAULT 0,
    reputation        TEXT,
    robokiller_status TEXT,
    user_reports      TEXT,
    total_calls       TEXT,
    last_call         TEXT,
    scraped_at        TEXT,
    last_error        TEXT,
    created_at        REAL    NOT NULL,
    updated_at        REAL    NOT NULL
);

-- Queue index: only pending rows are claimable.
CREATE INDEX IF NOT EXISTS idx_numbers_due
    ON numbers(next_attempt_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS idx_numbers_state ON numbers(state);
```

`job_runs` (for resumable, idempotent CDR sync):

```sql
CREATE TABLE IF NOT EXISTS job_runs (
    job        TEXT NOT NULL,
    day        TEXT NOT NULL,        -- YYYY-MM-DD (UTC window)
    source     TEXT NOT NULL,        -- wireless | dno | youmail | priority
    per_page   INTEGER NOT NULL,     -- pinned for the run so resume aligns
    last_page  INTEGER NOT NULL DEFAULT 0,
    status     TEXT NOT NULL,        -- running | partial | done | failed
    error      TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (job, day, source)
);
```

Optional (only if audit/provenance is requested): an append-only
`number_events(number, source, flag, occurred_at)` table. Do not add it speculatively.

### 4.3 Canonical key and validation

- Canonical internal key is `int` (10-digit national).
- Accept input only if, after stripping non-digits and a leading `1`, it is exactly 10 digits
  and the NPA starts with 2–9. Reject leading-zero / invalid NPAs and count them per source.
- `normalize_cid` stays for the `/generate` query parameter. Add a helper that returns the
  canonical `int`; format back to dialable with `"1" + f"{number:010d}"`.
- Before migrating, audit `number_registry` for values that cannot be represented as a valid
  10-digit integer. Log them and keep them in the legacy table; do not silently lose rows.

### 4.4 Migration from `number_registry`

Create `numbers`, backfill in batches (~5k) during an off-peak window, after a backup:

| Old status | New state | Flags |
|---|---|---|
| `whitelisted` | `done` | `ALLOWED` |
| `excluded` | `done` | `RK_EXCLUDE` |
| `failed` | `failed` | none |
| `pending` | `pending` | none |
| `checking` | `pending` | none (reclaimed) |

- Idempotent: `INSERT ... ON CONFLICT(number) DO UPDATE SET flags = numbers.flags | excluded.flags`.
  Duplicate canonical keys (e.g. a 10-digit and an 11-digit legacy spelling of the same number)
  merge their flags instead of dropping one.
- Preserve all verdict columns and `created_at`/`updated_at`.
- The migration runs automatically inside `Database.connect()` on first start with the new
  build, inside the write lock. `linux_deploy.sh` stops the service and takes a
  `pre-migration-*.db` backup first.
- Invalid rows are counted, sampled (masked) in the log, and left in
  `number_registry_legacy`; `numbers` therefore holds the *valid* subset. Verify
  `processed + invalid == legacy total` and the flag distribution in the startup log.
- Keep `number_registry_legacy` as the audit/rollback source. Do not drop it while it holds
  invalid rows; never write to both tables after cutover.

### 4.5 Compatibility views / queries

Membership is exclusive: a row already resolved by a flag is not queued work.

- `/whitelist` → `(flags & 1) != 0 AND (flags & 60) = 0`
- `/excludelist` → `(flags & 60) != 0`
- `/priority` → `(flags & 2) != 0`
- `/pending` → `state = 'pending' AND (flags & 62) = 0`
- `/failed` → `state = 'failed' AND (flags & 62) = 0`
- Update `ReportRepository.counts()` and `callerid/cli.py` (`callerid-lists`) to query the new
  columns with the same predicates. Keep the existing endpoint shapes.

---

## 5. Priority policy (LOCKED)

**Priority = "skip checks only."**

- Priority numbers are **not** preferred, weighted, or reordered during generation. Normal
  random selection applies.
- When a row carries `PRIORITY`, it must **never** be sent to RoboKiller.
  - `claim_batch` excludes `(flags & 2) != 0`.
  - If CDR sync sets `PRIORITY` on a `pending`/`checking` row, resolve it to
    `state='done', next_attempt_at=0` without network I/O.
  - A worker that claimed a row before the Priority bit landed must re-read flags at filing
    time and must not scrape it.
- Priority does not imply `ALLOWED`; it only suppresses checking. Block bits still win.
- Do not add reuse caps or weighted selection. Those are out of scope for this decision.
- Leave a single, documented extension point if weighted serving is wanted later
  (`RangeTable.sample` + a priority-aware selector), but do not implement it.

---

## 6. Hot path (no database)

Target flow for `GET /generate?cid=`:

```
normalize cid -> area code
loop up to CID_MAX_GENERATE_ATTEMPTS:
    candidate = RangeTable.sample(area_code)         # in-memory, bisect
    if block_index.contains(candidate): continue     # in-memory set
    buffer.put_nowait(candidate)                     # non-blocking
    return "1" + f"{candidate:010d}"
503
```

- **No DB read or write on this path.** No `await` on SQLite, no status lookup.
- Serving only needs "is it blocked?" — never "is it whitelisted?".
- `note_request(±1)` still wraps the handler in `try/finally` so the load gate sees in-flight
  requests.

### 6.1 RangeTable

- Load `filtered_providers.csv` once into per-state arrays of `(npa, nxx, thousands)`.
- Precompute cumulative weights per state; `sample()` uses `bisect` + `random`.
- Preserve the current `Thousands[0]` quirk.
- Fall back to all rows for an unknown area code.
- Keep it pure/in-memory so it is unit-testable.

### 6.2 BlockIndex

`callerid/db/block_index.py`, protocol:

```python
class BlockIndex(Protocol):
    def contains(self, number: int) -> bool: ...
    def add_many(self, numbers: Iterable[int]) -> None: ...
    def rebuild(self, numbers: Iterable[int]) -> None: ...
```

- Implementation: `set[int]` (default).
- Startup order: open DB → `SELECT number FROM numbers WHERE flags & 60 != 0` → `rebuild()` →
  start buffer flusher → start worker.
- **Write ordering for every writer:** commit DB first, then `add_many()` the newly blocked
  numbers. A crash between the two is healed by the startup rebuild.
- Never remove from the index (flags are never cleared).

### 6.3 Buffered writer

`callerid/db/buffer.py`:

- `asyncio.Queue[int]`, capacity `CID_BUFFER_MAX` (default 100_000).
- `put_nowait`; if full, drop the newest, increment a counter, and log a rate-limited warning.
  Never block the request.
- Flusher task: take one item (await), then drain up to `CID_BUFFER_BATCH` (default 1_000);
  one transaction of `INSERT OR IGNORE INTO numbers(number, flags, state, ...)
  VALUES (?, 0, 'pending', ...)`.
- Expose `dropped`/`flushed` counters via `/stats`.
- On shutdown: stop accepting, flush remaining items with a bounded deadline (e.g. 5s), then
  close the DB.

---

## 7. Load gate

- Extend existing `LoadMonitor`; keep hysteresis and the in-flight guard.
- New defaults: `CID_CPU_HIGH=75`, `CID_CPU_LOW=60`, `CID_CPU_SAMPLE_SECONDS=1`.
- Validation stays: `cpu_low < cpu_high`.
- Worker checks `should_pause()` every iteration, as today.
- systemd: add modest `Nice=5` and `CPUWeight=100`. Note in comments that the worker shares
  the process with the API, so the in-process gate — not `Nice` — is the real control.

---

## 8. Checking and classification (keep behavior)

- `Positive` → `ALLOWED` (state `done`).
- `Negative|Neutral|Not Found|No Data Available`, or `robokiller_status == "Blocked"` →
  `RK_EXCLUDE` (state `done`).
- Everything else (timeouts, our request blocked, HTTP errors, parse errors, missing result)
  → defer with exponential backoff, then terminal `failed`. **Never exclude on a transient.**
- Filing writes OR the flag and must be idempotent:
  `UPDATE numbers SET flags = flags | ?, state='done', ... WHERE number=?`.
- One bad row must not abandon the rest of the batch.
- A row that gained `PRIORITY` or a block bit while claimed is resolved to `done`; defer,
  stale-claim recovery, and failed-row requeue must not put it back into `pending`.
- Reclaim stale `checking` rows periodically and at startup (existing behavior).
- Re-queue old `failed` rows after `CID_FAILED_REQUEUE_AFTER_SECONDS` (existing behavior).
  The old "requeue immediately when generated again" path is intentionally gone: the hot path
  cannot read the database. A `failed` row is still served (it is not blocked) and is
  re-checked by the periodic maintenance pass.

---

## 9. SBC CDR sync

Adapter: `callerid/adapters/switchportal.py`, behind a small protocol so tests can fake it.

```python
class CdrClient(Protocol):
    def fetch_page(self, source: str, dt_from: str, dt_to: str,
                   page: int, per_page: int) -> list[dict]: ...
```

The protocol is **synchronous** because it is backed by `requests`. The job calls it as
`await asyncio.to_thread(client.fetch_page, ...)` so the blocking socket never stalls the API.
All responses are JSON; accept a bare list or a `data`/`results`/`rows`/`items`/`records`
envelope. `CID_SWITCHPORTAL_RECORDS_KEY` pins the envelope and
`CID_SWITCHPORTAL_ANI_FIELD` pins the ANI field once documented. An unrecognized non-empty
payload, a non-empty page with no valid ANIs, or an invalid ratio above
`CID_CDR_MAX_INVALID_RATIO` marks the run failed/partial instead of silently importing nothing.

The live portal is `https://switchportal.instacall.digital` with
`/api/admin/v1/cdrs/search` for all four sources. The default auth is a **session login**:
`POST /api/admin/v1/session/login` with `{"username", "password"}`; the resulting
`__Host-nx_adm` cookie authenticates subsequent CDR requests. The login requires a same-origin
`Origin` header. The API's `401 ... expect Authorization: Bearer nvx_adm_...` message is
misleading — a logged-in session is accepted. `CID_SWITCHPORTAL_AUTH` is `session` by default;
`token` (Bearer API key) and `basic` remain available. Credentials come from
`CID_SWITCHPORTAL_USERNAME`/`PASSWORD` or `PORTAL_USERNAME`/`PORTAL_PASSWORD`.

The response has a top-level `rows` list; the caller ANI is `src_number`, so
`CID_SWITCHPORTAL_RECORDS_KEY=rows` and `CID_SWITCHPORTAL_ANI_FIELD=src_number` are the
defaults. Requests use `direction=outbound`, `block_type` for `wireless`/`dno`/`youmail`,
`dur_min=120` for `priority`, and the portal's `YYYY-MM-DDTHH:MM` window (`00:00`–`23:59`).
`CID_SWITCHPORTAL_CUSTOMER_ID` scopes every source to one customer; when set, the job key is
`cdr_sync:c<id>` so changing scope re-imports cleanly. The portal caps `per_page` at 100.

### Sources

| Source | Flag | Notes |
|---|---|---|
| `wireless` | `WIRELESS` (8) | block |
| `dno` | `DNO` (16) | block |
| `youmail` | `YOUMAIL` (32) | block |
| `priority` (`dur_min=120`) | `PRIORITY` (2) | skip checks only |

- **Do not invent endpoint paths or hostnames.** Base URL and paths come from configuration
  (`CID_SWITCHPORTAL_URL`, `CID_SWITCHPORTAL_TOKEN`) and the SBC API documentation. If a path
  is unknown, stop and ask; do not guess.
- Credentials come from the environment only; never log the password/token or the query
  string. Preserve the existing redacted access-log posture.

### Job behavior (`callerid/jobs/cdr_sync.py`)

- Runs daily at `CID_CDR_SYNC_HOUR_UTC` (default 07:00 UTC). It also runs a catch-up
  immediately on startup, so a restart after 07:00 cannot lose the previous day.
- Window = **previous UTC day**: `[00:00, 24:00)`, computed per day as ISO-8601
  `dt_from`/`dt_to`. Never hardcode dates. In addition to the previous day, retry
  `partial`/`failed`/`running` days and backfill missing days within
  `CID_CDR_CATCHUP_DAYS` (default 7).
- Use the configured `CID_SWITCHPORTAL_PER_PAGE` (default 100; portal max 100) and pin it in
  `job_runs.per_page`. A resume must reuse the pinned value even if configuration changed.
- Paginate until a page returns empty. Before fetching page `p`, read `job_runs`; if the run
  is `done` and this is a scheduled run, skip; if `partial`/`running`/`failed`, resume at
  `last_page + 1`. Update `last_page` after each committed batch.
- Normalize ANIs → canonical `int`; persist `rows_seen`/`rows_imported`/`rows_invalid` in
  `job_runs` and skip invalid rows with a per-page log line.
- Upsert in batches (~1,000) with OR semantics:
  `INSERT ... ON CONFLICT(number) DO UPDATE SET flags = numbers.flags | excluded.flags, ...`.
- After each committed batch, add newly blocked numbers to `BlockIndex`.
- If `PRIORITY` is set, resolve pending/checking rows to `done` without scraping.
- Gate on CPU pressure only (`load.should_pause_cpu()`), not the in-flight request guard:
  otherwise a busy API starves the sync. Wait until `CID_CDR_SYNC_DEADLINE_MINUTES` while
  paused, then mark the run `partial`.
- Hard bounds: `CID_CDR_RUN_MAX_MINUTES` and `CID_CDR_MAX_PAGES` stop a slow or misbehaving
  portal; both mark the run `partial`.
- Transient failures and `partial` runs retry `CID_CDR_RETRY_MINUTES` apart, up to
  `CID_CDR_RETRY_ATTEMPTS` times, before waiting for the next daily tick.
- HTTP: `requests.Session` with a retrying `HTTPAdapter`, timeouts, exponential backoff, and
  honoring `429` `Retry-After`. Call it via `asyncio.to_thread`. Error messages must not include
  the request URL/query string.
- One run per source at a time (`job_runs` + an asyncio lock).
- Status transitions: `running` → `done` | `partial` | `failed`, with `error` recorded.
  `partial` means resumable and is retried by the catch-up pass.

---

## 10. Configuration additions

Extend `callerid/settings.py` (keep validation in `__post_init__`):

| Variable | Default | Meaning |
|---|---|---|
| `CID_CPU_HIGH` | `75` | pause checking at/above |
| `CID_CPU_LOW` | `60` | resume checking at/below |
| `CID_CPU_SAMPLE_SECONDS` | `1` | sample cadence |
| `CID_BUFFER_MAX` | `100000` | enqueue queue capacity |
| `CID_BUFFER_BATCH` | `1000` | rows per flush transaction |
| `CID_SWITCHPORTAL_URL` | *(empty)* | SBC base URL; empty disables sync |
| `CID_SWITCHPORTAL_AUTH` | `session` | `session` (login), `token` (Bearer), or `basic` |
| `CID_SWITCHPORTAL_USERNAME` / `PORTAL_USERNAME` | *(empty)* | session/basic username |
| `CID_SWITCHPORTAL_PASSWORD` / `PORTAL_PASSWORD` | *(empty)* | session/basic password; never log |
| `CID_SWITCHPORTAL_TOKEN` | *(empty)* | optional Bearer API key; never log |
| `CID_SWITCHPORTAL_PER_PAGE` | `100` | page size (portal max 100), pinned per run |
| `CID_SWITCHPORTAL_DIRECTION` | `outbound` | portal `direction` filter |
| `CID_SWITCHPORTAL_CUSTOMER_ID` | *(empty)* | optional customer scope; empty = all |
| `CID_SWITCHPORTAL_ANI_FIELD` | `src_number` | caller ANI field |
| `CID_SWITCHPORTAL_RECORDS_KEY` | `rows` | response record list key |
| `CID_SWITCHPORTAL_ANI_FIELD` | *(empty)* | portal ANI field; set it in production |
| `CID_SWITCHPORTAL_RECORDS_KEY` | *(empty)* | response envelope key; set it in production |
| `CID_CDR_MAX_INVALID_RATIO` | `0.5` | mark a page partial above this invalid fraction |
| `CID_CDR_SYNC_HOUR_UTC` | `7` | daily hour (0–23) |
| `CID_CDR_SYNC_DEADLINE_MINUTES` | `60` | load-pause retry deadline |
| `CID_CDR_CATCHUP_DAYS` | `7` | retry/backfill incomplete days (deploy template starts at 1) |
| `CID_CDR_RETRY_MINUTES` | `15` | delay between transient-failure retries |
| `CID_CDR_RETRY_ATTEMPTS` | `3` | retries per scheduled/startup run |
| `CID_CDR_RUN_MAX_MINUTES` | `180` | hard wall-clock bound per run (0 disables) |
| `CID_CDR_MAX_PAGES` | `10000` | hard page bound per source |
| `CID_BLOCK_INDEX` | `set` | index implementation name (future: `roaring`, `bloom`) |
| `CID_MAX_GENERATE_ATTEMPTS` | `50` | unchanged |

Update `deploy/callerid-api.env.example` and the systemd documentation. Keep existing
variables and defaults unless listed here.

---

## 11. Build order (make one commit per step on `smartAPI`)

1. **Flags + schema + migration.** `callerid/flags.py`; `numbers` DDL; data migration with
   counts; update repositories, reports, CLI; compatibility views. Tests for flag precedence
   and migration mapping.
2. **Hot path.** `RangeTable`, `BlockIndex`, buffered writer; refactor `GenerationService` and
   `/generate`. Tests: no DB access on the hot path (close/patch the DB and assert 200),
   drop-on-full, startup rebuild.
3. **Load gate.** 75/60 defaults, 1s sampling, worker wiring. Tests for hysteresis/in-flight.
4. **CDR sync.** `switchportal` adapter, `job_runs`, pagination/resume, OR-upsert, block-index
   update, priority resolution. Tests with a fake client (including mid-run failure resume).
5. **Priority + polish.** Enforce skip-checks in `claim_batch` and filing; update docs, env
   example, and `plan.md`; run the load test.

Do not proceed to the next step while tests or lint are failing.

---

## 12. Acceptance criteria

Functional:

- [ ] One PK lookup by `number` returns flags/state; a single number can hold multiple reasons.
- [ ] `flags & BLOCK_MASK != 0` blocks serving; block wins over `ALLOWED`/`PRIORITY`.
- [ ] Flags are never cleared; a test proves OR-only semantics across worker + CDR writes.
- [ ] `/generate` performs zero DB reads/writes and returns 200 with the DB connection closed
      after startup.
- [ ] Excluded candidates are resampled; exhaustion returns 503.
- [ ] Priority rows are never sent to RoboKiller and are resolved without network I/O.
- [ ] Transient scraper errors defer with backoff and never exclude.
- [ ] CDR sync imports the previous UTC day, paginates to empty, resumes after a crash, and is
      idempotent on re-run (same flags, no duplicates, no cleared bits).
- [ ] A restart after the scheduled hour catches up the previous/incomplete days.
- [ ] A non-empty page with no valid ANIs fails the run instead of marking it done.
- [ ] `job_runs` reflects `running`/`partial`/`done`/`failed` correctly and records
      seen/imported/invalid counters.
- [ ] Migration accounts for every legacy row (`processed + invalid == total`), merges
      duplicate canonical keys, and maps statuses/flags exactly as §4.4. `numbers` holds all
      valid rows; invalid rows remain in `number_registry_legacy`.

Non-functional:

- [ ] `ruff check callerid tests` is clean; `python -m pytest tests -q` is green.
- [ ] `/generate` p99 is no worse than baseline and meets the agreed target RPS while the
      worker runs (use `wrk` or `locust`; document the command and result).
- [ ] No secrets in logs or committed files; access logs remain redacted.
- [ ] `deploy/callerid-api.env.example` documents every new variable.
- [ ] `plan.md` and this `AGENTS.md` are updated with final behavior.

---

## 13. Test plan (minimum)

- `tests/test_flags.py` — bit values, precedence, OR-only.
- `tests/test_generator.py` — RangeTable state bias, distribution parity, exhaustion.
- `tests/test_block_index.py` — add/contains/rebuild, no removal.
- `tests/test_buffer.py` — batch flush, drop-on-full, shutdown flush, stop accepting.
- `tests/test_storage.py` — migration mapping/duplicates, partial-index claim, priority/block
  exclusion, stuck-row resolution, job resume/pinning.
- `tests/test_cdr_sync.py` — window computation, pagination, resume/pinned page size,
  idempotency, invalid ANI, fail-loud schema drift, catch-up, bounds, priority resolution.
- `tests/test_switchportal.py` — envelope/field extraction, auth, redacted HTTP errors.
- `tests/test_settings.py` — dotenv opt-in.
- `tests/test_app.py` — hot path with DB unavailable, list endpoints over flags, `/priority`,
  buffer stats, 503 on exhaustion.
- `tests/test_cli.py` — new columns/queries.

---

## 14. Commands

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
ruff check callerid tests
python -m callerid.app            # dev server, single worker

# backup before the automatic startup migration (linux_deploy.sh does this)
sqlite3 DB '.backup /var/backups/callerid-api/pre-migration.db'

# verify the live portal shape without writing
python -m callerid.jobs.cdr_sync --env-file /etc/callerid-api.env \
    --source wireless --day YYYY-MM-DD
```

## 15. Implementation status (smartAPI)

- [x] Flags model + `numbers`/`job_runs` schema + legacy migration (keyset, idempotent,
  verified, duplicate-merging).
- [x] In-memory `BlockIndex`, bounded buffer, DB-free `/generate`.
- [x] Load gate 75/60 @ 1s, worker priority/block skip, OR-only filing.
- [x] `requests` SwitchPortal client (session login, Bearer/Basic fallback), resumable CDR
  sync, daily scheduler, startup catch-up, pinned page size, retries, hard run bounds,
  fail-loud schema checks.
- [x] Deploy hardening: pre-migration backup, `TimeoutStartSec`, `.env` excluded, rollback doc.
- [x] Real portal URL/paths, session login, `rows` envelope, `src_number` ANI; full-day
  all-source sync verified in a temp DB: 21,786 unique rows, all four sources `done` (168.9s).
- [x] Production-DB migration rehearsed on a `.backup` copy: 873,774 rows migrated in 26.6s,
  0 invalid, 20,970 blocked loaded into the index.
- [x] Indicative load test: sequential 1,000 requests p50 3.2ms / p99 16.2ms; 5,000 requests at
  concurrency 20 = 231 rps, p99 311ms (Python client, auth/rate limit off).
- [x] Deployed to production on 2026-12-10: 901,364-row migration, health OK, TLS active,
  nginx access logs redacted, pre-migration backup retained.
- [x] First production CDR catch-up: 2026-12-08 and 2026-12-09, all four sources `done`
  (56,766 rows seen); blocked index 53,768; priority 10,445.
- [ ] Enable `CID_API_KEY_REQUIRED` and `CID_RATE_LIMIT_ENABLED` (owner deferred; currently
  matching the previous production behavior).
- [ ] Agree the target RPS/p99 and compare against a production baseline.
- [x] Pushed `smartAPI` to origin; CI runs on the branch.

## 16. Guardrails

- Branch is `smartAPI`. Do not force-push or rewrite `main`.
- Do not edit `vendor/did_intel/`; treat it as third-party.
- Never guess external URLs, credentials, or API schemas. Ask or read local docs.
- Keep the single-worker constraint: no in-memory state that assumes multiple processes.
- Prefer small, reviewable commits; one build step per commit.
- `.env` is dev-only (`CID_LOAD_DOTENV=1`) and must never be deployed; production config lives
  in `/etc/callerid-api.env`.
