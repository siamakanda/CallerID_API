"""Read-only inspection CLI for the CallerID_API registry lists.

Usage:
    python -m callerid.cli                     # summary of every list
    python -m callerid.cli pending --limit 20
    python -m callerid.cli whitelist --search 913
    python -m callerid.cli excludelist --details
    python -m callerid.cli failed --csv > failed.csv

It reads the SQLite database directly (``PRAGMA query_only=ON``) so it needs no HTTP
server, no API key, and cannot modify data.
"""

from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from callerid.flags import ALLOWED, BLOCK_MASK, NO_CHECK_MASK, PRIORITY

# Display name -> SQL predicate over the new schema. Must match ReportRepository: a row that
# is already blocked or Priority is not counted as pending/checking/failed work.
LIST_KIND = {
    "whitelist": f"(flags & {ALLOWED}) != 0 AND (flags & {BLOCK_MASK}) = 0",
    "excludelist": f"(flags & {BLOCK_MASK}) != 0",
    "pending": f"state = 'pending' AND (flags & {NO_CHECK_MASK}) = 0",
    "checking": f"state = 'checking' AND (flags & {NO_CHECK_MASK}) = 0",
    "failed": f"state = 'failed' AND (flags & {NO_CHECK_MASK}) = 0",
    "priority": f"(flags & {PRIORITY}) != 0",
}

STATE_ORDER = ["pending", "checking", "done", "failed"]
FLAG_ORDER = ["whitelisted", "excluded", "priority"]

_PHONE = "printf('%010d', number) AS phone_number"
_FETCH_COLUMNS = (
    "phone_number",
    "state",
    "flags",
    "reputation",
    "robokiller_status",
    "user_reports",
    "attempts",
    "last_error",
    "updated_at",
)
_DEFAULT_COLUMNS = ("phone_number", "reputation", "updated_at")
_DETAIL_COLUMNS = _FETCH_COLUMNS


def resolve_db(explicit: str | None) -> Path:
    """Pick the database path: explicit flag, then CID_DB_PATH, then production/default."""
    if explicit:
        return Path(explicit)
    env = os.environ.get("CID_DB_PATH")
    if env:
        return Path(env)
    production = Path("/var/lib/callerid-api/callerid.db")
    if production.exists():
        return production
    return Path("callerid/data/callerid.db")


def connect(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"Database not found: {path}")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _format_ts(value: object) -> str:
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return "" if value is None else str(value)


def _cell(column: str, value: object) -> str:
    if column == "updated_at":
        return _format_ts(value)
    return "" if value is None else str(value)


def _format_table(headers: tuple[str, ...], rows) -> str:
    rendered = [[_cell(h, row[h]) for h in headers] for row in rows]
    widths = [len(h) for h in headers]
    for row in rendered:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def line(cells) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    out = [line(list(headers)), "  ".join("-" * w for w in widths)]
    out.extend(line(row) for row in rendered)
    return "\n".join(out)


def _summary(conn: sqlite3.Connection) -> int:
    state_counts = {state: 0 for state in STATE_ORDER}
    for row in conn.execute("SELECT state, COUNT(*) FROM numbers GROUP BY state"):
        state_counts[row[0]] = row[1]

    whitelisted, excluded, priority = conn.execute(
        "SELECT "
        f"COALESCE(SUM(CASE WHEN (flags & {ALLOWED}) != 0 AND (flags & {BLOCK_MASK}) = 0 "
        "THEN 1 ELSE 0 END), 0), "
        f"COALESCE(SUM(CASE WHEN (flags & {BLOCK_MASK}) != 0 THEN 1 ELSE 0 END), 0), "
        f"COALESCE(SUM(CASE WHEN (flags & {PRIORITY}) != 0 THEN 1 ELSE 0 END), 0) "
        "FROM numbers"
    ).fetchone()

    rows = [{"status": state, "count": count} for state, count in state_counts.items()]
    rows += [
        {"status": "whitelisted", "count": whitelisted},
        {"status": "excluded", "count": excluded},
        {"status": "priority", "count": priority},
    ]
    print(_format_table(("status", "count"), rows))
    print("-" * 18)
    print(f"total: {sum(state_counts.values())}")
    return 0


def _list(conn: sqlite3.Connection, kind: str, args: argparse.Namespace) -> int:
    where = LIST_KIND[kind]
    params: list[object] = []
    if args.search:
        where += " AND printf('%010d', number) LIKE ?"
        params.append(f"%{args.search}%")

    total = conn.execute(f"SELECT COUNT(*) FROM numbers WHERE {where}", params).fetchone()[0]

    columns = _DETAIL_COLUMNS if args.details else _DEFAULT_COLUMNS
    query = (
        f"SELECT {_PHONE}, {', '.join(c for c in columns if c != 'phone_number')} "
        f"FROM numbers WHERE {where} ORDER BY updated_at DESC LIMIT ? OFFSET ?"
    )
    rows = conn.execute(query, [*params, args.limit, args.offset]).fetchall()

    if args.csv:
        writer = csv.writer(sys.stdout)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([_cell(c, row[c]) for c in columns])
        return 0

    print(f"{kind}: showing {len(rows)} of {total} (offset {args.offset})")
    if rows:
        print(_format_table(columns, rows))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="callerid-lists", description="Inspect the CallerID_API registry lists."
    )
    parser.add_argument(
        "list", nargs="?", default="summary", choices=["summary", *LIST_KIND]
    )
    parser.add_argument("--db", help="path to callerid.db (default: auto-detect)")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--search", help="filter phone_number containing this substring")
    parser.add_argument("--details", action="store_true", help="show extra columns")
    parser.add_argument("--csv", action="store_true", help="emit CSV instead of a table")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.limit = max(1, args.limit)
    args.offset = max(0, args.offset)

    conn = connect(resolve_db(args.db))
    try:
        if args.list == "summary":
            return _summary(conn)
        return _list(conn, args.list, args)
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
