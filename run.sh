#!/usr/bin/env bash
# CallerID_API launcher (POSIX). Must run with a single worker.
set -euo pipefail
cd "$(dirname "$0")"
# Local development convenience: allow a project-root .env. Never set this in production.
export CID_LOAD_DOTENV="${CID_LOAD_DOTENV:-1}"
exec python -m callerid.app
