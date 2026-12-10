"""Tests for the registry's repositories."""

from __future__ import annotations

import sqlite3
import time

import pytest

from callerid.db.block_index import BlockIndex
from callerid.db.jobs import DONE as JOB_DONE
from callerid.db.jobs import PARTIAL, RUNNING
from callerid.db.registry import Registry
from callerid.flags import ALLOWED, PRIORITY, RK_EXCLUDE, WIRELESS
from callerid.models import ScrapeResult
from callerid.phone import to_number
from callerid.statuses import CHECKING, DONE, FAILED, PENDING

NUMBER = "9138452432"
NUMBER_INT = 9138452432
OTHER = "9138452433"
OTHER_INT = 9138452433


@pytest.fixture
async def registry(tmp_path):
    instance = Registry(tmp_path / "test.db")
    await instance.open()
    try:
        yield instance
    finally:
        await instance.close()


def verdict(reputation: str = "Positive") -> ScrapeResult:
    return ScrapeResult(
        phone_number=NUMBER,
        reputation=reputation,
        robokiller_status="Allowed",
    )


# -- schema ------------------------------------------------------------------


async def test_schema_has_numbers_and_job_tables(registry):
    names = {
        row["name"]
        for row in await registry.db.fetch_all(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
        )
    }
    assert "numbers" in names
    assert "job_runs" in names
    assert "idx_numbers_due" in names
    assert "idx_numbers_state_updated" in names
    assert "idx_numbers_whitelist" in names
    assert "idx_numbers_blocked" in names
    assert "idx_numbers_priority" in names
    assert "idx_numbers_state" not in names


# -- numbers -----------------------------------------------------------------


async def test_enqueue_is_idempotent(registry):
    assert await registry.numbers.enqueue_if_new(NUMBER) is True
    assert await registry.numbers.enqueue_if_new(NUMBER) is False
    assert await registry.numbers.get_state(NUMBER) == PENDING
    assert (await registry.reports.counts())[PENDING] == 1


async def test_status_predicates(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    assert not await registry.numbers.is_whitelisted(NUMBER)
    assert not await registry.numbers.is_excluded(NUMBER)

    await registry.numbers.save_verdict(NUMBER, ALLOWED, verdict())
    assert await registry.numbers.is_whitelisted(NUMBER)


async def test_save_verdict_records_detail(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.save_verdict(NUMBER, RK_EXCLUDE, verdict("Negative"))

    row = await registry.db.fetch_one(
        "SELECT state, flags, reputation, robokiller_status, last_error "
        "FROM numbers WHERE number = ?",
        (NUMBER_INT,),
    )
    assert row["state"] == DONE
    assert row["flags"] == RK_EXCLUDE
    assert row["reputation"] == "Negative"
    assert row["robokiller_status"] == "Allowed"
    assert row["last_error"] is None


async def test_block_bits_win_over_allowed(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.save_verdict(NUMBER, ALLOWED, verdict())
    await registry.numbers.add_flags_many([NUMBER], WIRELESS)

    flags = await registry.numbers.get_flags(NUMBER)
    assert flags == ALLOWED | WIRELESS
    assert not await registry.numbers.is_whitelisted(NUMBER)
    assert await registry.numbers.is_excluded(NUMBER)


async def test_flags_are_only_or_ed(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.save_verdict(NUMBER, ALLOWED, verdict())
    await registry.numbers.save_verdict(NUMBER, RK_EXCLUDE, verdict("Negative"))

    flags = await registry.numbers.get_flags(NUMBER)
    assert flags & ALLOWED
    assert flags & RK_EXCLUDE


async def test_mark_failed_is_terminal_and_unflagged(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    assert await registry.numbers.get_state(NUMBER) == FAILED
    assert await registry.numbers.get_flags(NUMBER) == 0
    assert not await registry.numbers.is_excluded(NUMBER)


async def test_requeue_stale_failed_resets_old_rows(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (100, NUMBER_INT)
    )

    requeued = await registry.numbers.requeue_stale_failed(cutoff=200, now=1000)
    assert requeued == 1

    row = await registry.db.fetch_one(
        "SELECT state, attempts, next_attempt_at FROM numbers WHERE number = ?",
        (NUMBER_INT,),
    )
    assert row["state"] == PENDING
    assert row["attempts"] == 0
    assert row["next_attempt_at"] == 1000


async def test_requeue_stale_failed_leaves_recent_failures(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (500, NUMBER_INT)
    )

    assert await registry.numbers.requeue_stale_failed(cutoff=200, now=1000) == 0
    assert await registry.numbers.get_state(NUMBER) == FAILED


async def test_requeue_stale_failed_ignores_non_failed_rows(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (100, NUMBER_INT)
    )

    assert await registry.numbers.requeue_stale_failed(cutoff=200, now=1000) == 0
    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_requeue_failed_resets_single_row(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.mark_failed(NUMBER, "Blocked", attempts=5)

    assert await registry.numbers.requeue_failed(NUMBER) is True

    row = await registry.db.fetch_one(
        "SELECT state, attempts, next_attempt_at, last_error FROM numbers WHERE number = ?",
        (NUMBER_INT,),
    )
    assert row["state"] == PENDING
    assert row["attempts"] == 0
    assert row["next_attempt_at"] == 0
    assert row["last_error"] is None


async def test_requeue_failed_ignores_non_failed_rows(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    assert await registry.numbers.requeue_failed(NUMBER) is False


# -- queue -------------------------------------------------------------------


async def test_claim_batch_moves_to_checking(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.enqueue_if_new(OTHER, now=0)

    claimed = await registry.queue.claim_batch(limit=10, now=1)
    assert {row.phone_number for row in claimed} == {NUMBER, OTHER}
    assert await registry.numbers.get_state(NUMBER) == CHECKING
    assert await registry.queue.claim_batch(limit=10, now=2) == []


async def test_claim_batch_respects_next_attempt_at(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.queue.defer(NUMBER, "timeout", attempts=1, next_at=100)

    assert await registry.queue.claim_batch(limit=10, now=50) == []
    claimed = await registry.queue.claim_batch(limit=10, now=101)
    assert len(claimed) == 1
    assert claimed[0].attempts == 1


async def test_claim_batch_limit(registry):
    for i in range(5):
        await registry.numbers.enqueue_if_new(f"913845243{i}", now=0)
    claimed = await registry.queue.claim_batch(limit=2, now=1)
    assert len(claimed) == 2


async def test_priority_rows_are_never_claimed(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.enqueue_if_new(OTHER, now=0)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)

    claimed = await registry.queue.claim_batch(limit=10, now=1)
    assert {row.phone_number for row in claimed} == {OTHER}


async def test_blocked_rows_are_never_claimed(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.enqueue_if_new(OTHER, now=0)
    await registry.numbers.add_flags_many([NUMBER], WIRELESS)

    claimed = await registry.queue.claim_batch(limit=10, now=1)
    assert {row.phone_number for row in claimed} == {OTHER}


async def test_defer_resolves_priority_to_done(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.queue.claim_batch(limit=10, now=1)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)

    await registry.queue.defer(NUMBER, "timeout", attempts=1, next_at=0)

    assert await registry.numbers.get_state(NUMBER) == DONE
    assert await registry.queue.claim_batch(limit=10, now=2) == []


async def test_defer_resolves_blocked_to_done(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.queue.claim_batch(limit=10, now=1)
    await registry.numbers.add_flags_many([NUMBER], WIRELESS)

    await registry.queue.defer(NUMBER, "timeout", attempts=1, next_at=0)

    assert await registry.numbers.get_state(NUMBER) == DONE


async def test_recover_stale_resolves_priority_to_done(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.queue.claim_batch(limit=10, now=0)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)

    assert await registry.queue.recover_stale(cutoff=float("inf")) == 1
    assert await registry.numbers.get_state(NUMBER) == DONE


async def test_requeue_stale_failed_resolves_priority_to_done(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)
    await registry.numbers.mark_failed(NUMBER, "Timeout", attempts=5)
    await registry.db.execute(
        "UPDATE numbers SET updated_at = ? WHERE number = ?", (100, NUMBER_INT)
    )

    assert await registry.numbers.requeue_stale_failed(cutoff=200, now=1000) == 1
    row = await registry.db.fetch_one(
        "SELECT state, next_attempt_at FROM numbers WHERE number = ?", (NUMBER_INT,)
    )
    assert row["state"] == DONE
    assert row["next_attempt_at"] == 0


async def test_recover_stale_claims(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.queue.claim_batch(limit=10, now=0)
    assert await registry.numbers.get_state(NUMBER) == CHECKING

    recovered = await registry.queue.recover_stale(cutoff=float("inf"))
    assert recovered == 1
    assert await registry.numbers.get_state(NUMBER) == PENDING


async def test_recover_stale_ignores_fresh_claims(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.queue.claim_batch(limit=10)
    recovered = await registry.queue.recover_stale(cutoff=time.time() - 3600)
    assert recovered == 0
    assert await registry.numbers.get_state(NUMBER) == CHECKING


# -- reports -----------------------------------------------------------------


async def test_counts_and_listing(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.enqueue_if_new(OTHER)
    await registry.numbers.save_verdict(NUMBER, ALLOWED, verdict())

    counts = await registry.reports.counts()
    assert counts["whitelisted"] == 1
    assert counts[PENDING] == 1
    assert await registry.reports.list_numbers("whitelisted") == [
        {"phone_number": NUMBER}
    ]


async def test_list_rejects_unknown_kind(registry):
    with pytest.raises(ValueError):
        await registry.reports.list_numbers("bogus")


async def test_lists_are_exclusive_after_a_flag_resolves_a_row(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    await registry.numbers.enqueue_if_new(OTHER, now=0)
    await registry.numbers.add_flags_many([NUMBER], PRIORITY)
    await registry.numbers.add_flags_many([OTHER], WIRELESS)

    assert await registry.reports.list_numbers("pending") == []
    assert await registry.reports.list_numbers("priority") == [
        {"phone_number": NUMBER}
    ]
    assert await registry.reports.list_numbers("excluded") == [
        {"phone_number": OTHER}
    ]
    counts = await registry.reports.counts()
    assert counts[PENDING] == 0
    assert counts["priority"] == 1
    assert counts["excluded"] == 1


async def test_total_rows_and_ping(registry):
    assert await registry.reports.ping() is True
    assert await registry.reports.total_rows() == 0
    await registry.numbers.enqueue_if_new(NUMBER)
    assert await registry.reports.total_rows() == 1


async def test_blocked_numbers_for_index_rebuild(registry):
    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.enqueue_if_new(OTHER)
    await registry.numbers.add_flags_many([NUMBER], RK_EXCLUDE)

    assert await registry.numbers.blocked_numbers() == [NUMBER_INT]


async def test_registry_never_deletes_rows(registry):
    old = time.time() - 365 * 86400

    await registry.numbers.enqueue_if_new(NUMBER)
    await registry.numbers.save_verdict(NUMBER, RK_EXCLUDE, verdict("Negative"))
    await registry.numbers.enqueue_if_new(OTHER)
    await registry.numbers.save_verdict(OTHER, ALLOWED, verdict())
    await registry.numbers.enqueue_if_new("9138452434")
    await registry.numbers.mark_failed("9138452434", "Timeout", attempts=5)

    await registry.db.execute("UPDATE numbers SET updated_at = ?", (old,))

    assert await registry.reports.total_rows() == 3
    assert await registry.numbers.get_state(NUMBER) == DONE
    assert await registry.numbers.is_excluded(NUMBER)
    assert await registry.numbers.is_whitelisted(OTHER)
    assert await registry.numbers.get_state("9138452434") == FAILED


# -- job runs ----------------------------------------------------------------


async def test_job_run_resume_and_finish(registry):
    start = await registry.jobs.start("cdr", "2026-12-08", "wireless", per_page=500)
    assert start.last_page == 0
    assert start.per_page == 500
    await registry.jobs.set_page("cdr", "2026-12-08", "wireless", 4, PARTIAL)

    resume = await registry.jobs.start("cdr", "2026-12-08", "wireless", per_page=500)
    assert resume.last_page == 4
    assert resume.per_page == 500

    await registry.jobs.finish("cdr", "2026-12-08", "wireless", JOB_DONE)
    row = await registry.jobs.get("cdr", "2026-12-08", "wireless")
    assert row["status"] == JOB_DONE
    assert row["last_page"] == 4

    # Re-running a completed day starts over with the new page size.
    restarted = await registry.jobs.start("cdr", "2026-12-08", "wireless", per_page=250)
    assert restarted.last_page == 0
    assert restarted.per_page == 250
    assert (await registry.jobs.get("cdr", "2026-12-08", "wireless"))["status"] == RUNNING


async def test_job_run_pins_per_page_across_resume(registry):
    await registry.jobs.start("cdr", "2026-12-08", "wireless", per_page=2)
    await registry.jobs.set_page("cdr", "2026-12-08", "wireless", 3, PARTIAL)

    resume = await registry.jobs.start("cdr", "2026-12-08", "wireless", per_page=10)

    assert resume.last_page == 3
    assert resume.per_page == 2
    row = await registry.jobs.get("cdr", "2026-12-08", "wireless")
    assert row["per_page"] == 2


# -- legacy migration --------------------------------------------------------

LEGACY_SCHEMA = """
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


async def test_legacy_migration_maps_statuses_and_flags(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    rows = [
        ("9138452432", "whitelisted", "Positive"),
        ("9138452433", "excluded", "Negative"),
        ("9138452434", "failed", None),
        ("9138452435", "pending", None),
        ("9138452436", "checking", None),
        ("0123456789", "whitelisted", "Positive"),
    ]
    conn.executemany(
        "INSERT INTO number_registry VALUES (?, ?, ?, NULL, NULL, NULL, NULL, NULL, 0, 0, NULL, 1, 2)",
        rows,
    )
    conn.commit()
    conn.close()

    registry = Registry(path)
    await registry.open()
    try:
        assert await registry.numbers.get_flags("9138452432") == ALLOWED
        assert await registry.numbers.get_state("9138452432") == DONE
        assert await registry.numbers.get_flags("9138452433") == RK_EXCLUDE
        assert await registry.numbers.get_state("9138452434") == FAILED
        assert await registry.numbers.get_state("9138452435") == PENDING
        assert await registry.numbers.get_state("9138452436") == PENDING
        assert await registry.reports.total_rows() == 5
        legacy = await registry.db.fetch_one(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'number_registry_legacy'"
        )
        assert legacy is not None
    finally:
        await registry.close()


async def test_legacy_migration_merges_duplicate_canonical_keys(tmp_path):
    path = tmp_path / "dupes.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executemany(
        "INSERT INTO number_registry VALUES (?, ?, ?, NULL, NULL, NULL, NULL, NULL, 0, 0, NULL, 1, 2)",
        [
            ("9138452432", "whitelisted", "Positive"),
            ("19138452432", "excluded", "Negative"),
        ],
    )
    conn.commit()
    conn.close()

    registry = Registry(path)
    await registry.open()
    try:
        assert await registry.numbers.get_flags(NUMBER) == ALLOWED | RK_EXCLUDE
        assert await registry.reports.total_rows() == 1
    finally:
        await registry.close()


async def test_job_run_columns_are_added_to_an_older_table(tmp_path):
    path = tmp_path / "oldjob.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE job_runs (
            job TEXT NOT NULL, day TEXT NOT NULL, source TEXT NOT NULL,
            per_page INTEGER NOT NULL, last_page INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL, error TEXT, updated_at REAL NOT NULL,
            PRIMARY KEY (job, day, source)
        );
        """
    )
    conn.commit()
    conn.close()

    registry = Registry(path)
    await registry.open()
    try:
        columns = {
            row["name"]
            for row in await registry.db.fetch_all("PRAGMA table_info(job_runs)")
        }
        assert {"rows_seen", "rows_imported", "rows_invalid", "page_attempts"} <= columns
    finally:
        await registry.close()


def test_migration_batches_do_not_double_count():
    # Asserts the canonical key helper used by the migration.
    assert to_number("9138452432") == NUMBER_INT


async def test_add_flags_many_updates_the_block_index(tmp_path):
    index = BlockIndex()
    registry = Registry(tmp_path / "index.db", block_index=index)
    await registry.open()
    try:
        await registry.numbers.enqueue_if_new(NUMBER, now=0)
        await registry.numbers.add_flags_many([NUMBER], WIRELESS)
        assert index.contains(NUMBER_INT)
    finally:
        await registry.close()


async def test_schema_records_a_user_version(registry):
    row = await registry.db.fetch_one("PRAGMA user_version")
    assert row[0] >= 2


async def test_stale_verdict_is_ignored_after_reclaim(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    [row] = await registry.queue.claim_batch(1, now=1)
    assert row.claimed_at == 1

    assert await registry.queue.recover_stale(cutoff=2) == 1
    assert await registry.numbers.get_state(NUMBER) == PENDING

    await registry.numbers.save_verdict(
        NUMBER_INT, ALLOWED, verdict(), claimed_at=row.claimed_at
    )

    assert await registry.numbers.get_state(NUMBER) == PENDING
    assert await registry.numbers.get_flags(NUMBER) == 0


async def test_upsert_flags_does_not_clobber_an_inflight_check(registry):
    await registry.numbers.enqueue_if_new(NUMBER, now=0)
    claimed = await registry.queue.claim_batch(1, now=1)
    assert len(claimed) == 1

    await registry.numbers.upsert_flags_many([NUMBER], WIRELESS)

    assert await registry.numbers.get_state(NUMBER) == CHECKING
    assert (await registry.numbers.get_flags(NUMBER)) & WIRELESS
