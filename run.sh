#!/usr/bin/env bash
# CallerID_API launcher (POSIX). Must run with a single worker.
set -euo pipefail
cd "$(dirname "$0")"
exec python -m callerid.app
