# DummE_CID_API (CallerID_API)

A small, single-process FastAPI service that hands out dialable phone numbers which are not on
any block list, backed by a permanent SQLite registry.

## What it does

- `GET /generate?cid=<number>` returns a dialable 11-digit number that is not known to be
  blocked. This path never touches SQLite: an in-memory block index and a non-blocking enqueue
  buffer keep it fast.
- A background worker checks new numbers with RoboKiller and files allow/block verdicts.
- A daily job imports SBC SwitchPortal CDR sources (wireless, DNO, YouMail, Priority) as flag
  bits. Flags are OR-only, so reruns are idempotent.
- Inspection endpoints: `/stats`, `/whitelist`, `/excludelist`, `/pending`, `/failed`,
  `/priority`, plus `/health`.

> **Auth and rate limiting are intentionally disabled** by owner decision. `/generate` and the
> list endpoints are public. Do not add an API key or a rate limiter without an owner decision.

## Run locally

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
CID_LOAD_DOTENV=1 python -m callerid.app
```

`CID_LOAD_DOTENV=1` loads a project-root `.env` for local development only; production uses
`/etc/callerid-api.env` via systemd.

## Test and lint

```bash
python -m pytest -q
python -m ruff check callerid tests
```

The suite blocks real network access, so a test that reaches out to RoboKiller or SwitchPortal
fails instead of making live requests.

## Deploy

```bash
sudo bash linux_deploy.sh
```

The script installs dependencies, syncs to `/opt/callerid-api`, installs the systemd unit and
crons, configures nginx/TLS, and health-checks the result. It is idempotent. See
[`deploy/README.md`](./deploy/README.md) for details.

## Documentation

- [`AGENTS.md`](./AGENTS.md) — authoritative architecture, operations, and review checklist.
- [`deploy/README.md`](./deploy/README.md) — deployment and backup/restore details.
- [`plan.md`](./plan.md) — historical pre-smartAPI design, superseded by `AGENTS.md`.

CI: <https://github.com/siamakanda/CallerID_API/actions>
