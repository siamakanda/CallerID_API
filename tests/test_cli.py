"""Tests for the read-only list inspection CLI."""

from __future__ import annotations

import sqlite3

import pytest

from callerid import cli

SCHEMA = """
CREATE TABLE number_registry (
    phone_number TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reputation TEXT,
    robokiller_status TEXT,
    user_reports TEXT,
    total_calls TEXT,
    last_call TEXT,
    scraped_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "callerid.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO number_registry "
        "(phone_number, status, reputation, attempts, updated_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("9138452432", "whitelisted", "Positive", 0, 100.0, 100.0),
            ("9138452433", "whitelisted", "Positive", 0, 200.0, 100.0),
            ("2025550177", "pending", None, 0, 300.0, 300.0),
            ("4155559999", "excluded", "Negative", 1, 400.0, 400.0),
        ],
    )
    conn.commit()
    conn.close()
    return path


def test_summary_counts(db, capsys):
    assert cli.main(["--db", str(db), "summary"]) == 0
    out = capsys.readouterr().out
    assert "whitelisted" in out
    assert "excluded" in out
    assert "total: 4" in out


def test_list_shows_only_matching_status(db, capsys):
    assert cli.main(["--db", str(db), "whitelist"]) == 0
    out = capsys.readouterr().out
    assert "9138452432" in out
    assert "9138452433" in out
    assert "2025550177" not in out
    assert "showing 2 of 2" in out


def test_search_filters_results(db, capsys):
    assert cli.main(["--db", str(db), "whitelist", "--search", "433"]) == 0
    out = capsys.readouterr().out
    assert "9138452433" in out
    assert "9138452432" not in out


def test_csv_header_and_rows(db, capsys):
    assert cli.main(["--db", str(db), "pending", "--csv"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "phone_number,reputation,updated_at"
    assert lines[1].startswith("2025550177,")


def test_missing_database_errors(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "nope.db"), "summary"])
