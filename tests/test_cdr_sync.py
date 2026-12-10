"""Tests for the resumable SBC CDR sync job."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from callerid.db.block_index import BlockIndex
from callerid.db.jobs import FAILED, PARTIAL
from callerid.db.registry import Registry
from callerid.flags import BLOCK_MASK, PRIORITY, WIRELESS
from callerid.jobs.cdr_sync import (
    CdrSyncJob,
    next_run_at,
    normalize_records,
    previous_utc_day,
)
from callerid.statuses import DONE

FIXED = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)


class FakeClient:
    def __init__(self, pages=None, raiser: Exception | None = None) -> None:
        self.pages = pages or {}
        self.raiser = raiser
        self.calls: list[tuple[str, str, str, int, int]] = []

    def fetch_page(self, source, dt_from, dt_to, page, per_page):
        self.calls.append((source, dt_from, dt_to, page, per_page))
        if self.raiser:
            raise self.raiser
        return self.pages.get(source, {}).get(page, [])

    def close(self):
        return None


class FakeLoad:
    def __init__(self, paused: bool = False, in_flight: bool = False) -> None:
        self.paused = paused
        self.in_flight = in_flight

    def should_pause(self) -> bool:
        return self.paused or self.in_flight

    def should_pause_cpu(self) -> bool:
        return self.paused


@pytest.fixture
async def registry(tmp_path):
    instance = Registry(tmp_path / "cdr.db")
    await instance.open()
    try:
        yield instance
    finally:
        await instance.close()


def cdr_settings(make_settings, **overrides):
    base = {
        "switchportal_url": "https://portal.test",
        "switchportal_auth": "session",
        "switchportal_username": "user",
        "switchportal_password": "pass",
        "switchportal_per_page": 2,
        "switchportal_ani_field": "",
        "switchportal_records_key": "",
        "cdr_path_wireless": "/cdr/wireless",
    }
    base.update(overrides)
    return make_settings(**base)


def test_previous_utc_day_window():
    day, dt_from, dt_to = previous_utc_day(FIXED)
    assert day == "2026-12-08"
    assert dt_from == "2026-12-08T00:00"
    assert dt_to == "2026-12-08T23:59"


def test_normalize_records_accepts_common_fields_and_counts_invalid():
    numbers, invalid = normalize_records(
        [
            {"ani": "19138452432"},
            {"phone_number": "9138452432"},
            {"caller_id": "123"},
            {},
        ]
    )
    assert numbers == [9138452432, 9138452432]
    assert invalid == 2


def test_normalize_records_honours_configured_field_and_numeric_anis():
    assert normalize_records([{"ani": "9138452432"}], ani_field="caller_id") == ([], 1)
    assert normalize_records([{"ani": 9138452432.0}]) == ([9138452432], 0)


async def test_paginates_flags_and_marks_the_run_done(registry, make_settings):
    settings = cdr_settings(make_settings)
    pages = {
        "wireless": {
            1: [{"ani": "19138452432"}, {"ani": "2015550100"}],
            2: [{"ani": "2025550177"}],
            3: [],
        }
    }
    client = FakeClient(pages)
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results == {"wireless": "done", "dno": "skipped", "youmail": "skipped", "priority": "skipped"}
    assert [call[3] for call in client.calls] == [1, 2, 3]
    assert client.calls[0][1] == "2026-12-08T00:00"
    assert client.calls[0][2] == "2026-12-08T23:59"

    for number in ("9138452432", "2015550100", "2025550177"):
        assert (await registry.numbers.get_flags(number)) & WIRELESS
        assert await registry.numbers.get_state(number) == DONE

    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == "done"
    assert run["last_page"] == 2
    assert run["rows_seen"] == 3
    assert run["rows_imported"] == 3
    assert run["rows_invalid"] == 0


async def test_invalid_anis_are_skipped(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"ani": "123"}, {"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    await job.run(now=FIXED)

    assert await registry.numbers.get_flags("9138452432") == WIRELESS
    assert await registry.reports.total_rows() == 1


async def test_nonempty_page_with_no_valid_anis_fails_loudly(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"unexpected": "value"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "failed"
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == FAILED
    assert "no valid ANIs" in run["error"]
    assert run["last_page"] == 0
    assert run["rows_seen"] == 1
    assert run["rows_invalid"] == 1


async def test_high_invalid_ratio_marks_partial_without_advancing(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_max_invalid_ratio=0.2)
    client = FakeClient(
        {
            "wireless": {
                1: [{"ani": "9138452432"}, {"ani": "123"}, {"ani": "456"}],
                2: [],
            }
        }
    )
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "partial"
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == PARTIAL
    assert "invalid ANI ratio" in run["error"]
    assert run["last_page"] == 0
    assert run["rows_imported"] == 0
    assert await registry.numbers.get_flags("9138452432") is None


async def test_resumes_from_last_committed_page_with_pinned_per_page(registry, make_settings):
    settings = cdr_settings(make_settings, switchportal_per_page=10)
    await registry.jobs.start("cdr_sync", "2026-12-08", "wireless", 2)
    await registry.jobs.set_page("cdr_sync", "2026-12-08", "wireless", 1, PARTIAL)

    client = FakeClient({"wireless": {2: [{"ani": "9138452432"}], 3: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    await job.run(now=FIXED)

    assert client.calls[0][3] == 2
    assert client.calls[0][4] == 2  # pinned at run start, not the new setting


async def test_priority_numbers_are_resolved_without_checking(registry, make_settings):
    settings = cdr_settings(
        make_settings, cdr_path_wireless="", cdr_path_priority="/cdr/priority"
    )
    client = FakeClient({"priority": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["priority"] == "done"
    assert await registry.numbers.get_flags("9138452432") == PRIORITY
    assert await registry.numbers.get_state("9138452432") == DONE
    assert await registry.queue.claim_batch(10) == []


async def test_rerun_is_idempotent_and_never_clears_flags(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    await job.run(now=FIXED)
    await job.run(now=FIXED)

    assert await registry.numbers.get_flags("9138452432") == WIRELESS
    assert await registry.reports.total_rows() == 1


async def test_high_load_at_deadline_returns_partial(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad(paused=True))

    results = await job.run(now=FIXED, deadline_minutes=0)

    assert results["wireless"] == "partial"
    assert client.calls == []
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == PARTIAL


async def test_client_failure_marks_the_run_failed(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient(raiser=RuntimeError("portal down"))
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "failed"
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == FAILED
    assert "portal down" in run["error"]


async def test_unconfigured_job_returns_empty(registry, make_settings):
    job = CdrSyncJob(registry, FakeClient(), make_settings(), FakeLoad())
    assert await job.run() == {}


def test_job_name_is_scoped_by_customer(registry, make_settings):
    unscoped = CdrSyncJob(registry, FakeClient(), cdr_settings(make_settings), FakeLoad())
    scoped = CdrSyncJob(
        registry,
        FakeClient(),
        cdr_settings(make_settings, switchportal_customer_id="204"),
        FakeLoad(),
    )

    assert unscoped._job_name() == "cdr_sync"
    assert scoped._job_name() == "cdr_sync:c204"


async def test_in_flight_requests_do_not_block_cdr(registry, make_settings):
    # CPU load is fine; the API being busy must not starve the sync.
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad(in_flight=True))

    results = await job.run(now=FIXED)

    assert results["wireless"] == "done"
    assert client.calls


async def test_run_due_catches_up_an_incomplete_day(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_catchup_days=1)
    await registry.jobs.start("cdr_sync", "2026-12-07", "wireless", 2)
    await registry.jobs.set_page("cdr_sync", "2026-12-07", "wireless", 1, PARTIAL)

    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run_due(now=FIXED)

    assert results["2026-12-07"]["wireless"] == "done"
    assert results["2026-12-08"]["wireless"] == "done"
    windows = {(call[1], call[2]) for call in client.calls}
    assert ("2026-12-07T00:00", "2026-12-07T23:59") in windows
    assert ("2026-12-08T00:00", "2026-12-08T23:59") in windows


async def test_run_due_skips_a_completed_day(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_catchup_days=0)
    await registry.jobs.start("cdr_sync", "2026-12-08", "wireless", 2)
    await registry.jobs.finish("cdr_sync", "2026-12-08", "wireless", "done")

    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run_due(now=FIXED)

    assert results["2026-12-08"]["wireless"] == "skipped"
    assert client.calls == []


async def test_max_pages_bounds_a_misbehaving_portal(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_max_pages=2)
    # A portal that ignores `page` and never returns an empty page.
    client = FakeClient(
        {
            "wireless": {
                1: [{"ani": "9138452432"}],
                2: [{"ani": "9138452433"}],
                3: [{"ani": "9138452434"}],
                4: [{"ani": "9138452435"}],
            }
        }
    )
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "partial"
    assert [call[3] for call in client.calls] == [1, 2]
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert run["status"] == PARTIAL
    assert "max pages" in run["error"]


async def test_run_daily_catches_up_before_sleeping(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_catchup_days=0)
    client = FakeClient({"wireless": {1: [{"ani": "9138452432"}], 2: []}})
    job = CdrSyncJob(registry, client, settings, FakeLoad())
    job.clock = lambda: FIXED

    sleeps: list[float] = []

    async def stop_after_sleep(delay):
        sleeps.append(delay)
        raise asyncio.CancelledError

    job.sleep = stop_after_sleep
    with pytest.raises(asyncio.CancelledError):
        await job.run_daily()

    assert client.calls, "startup catch-up should run immediately"
    assert sleeps == [30 * 60.0]  # 06:30 -> 07:00


async def test_run_with_retries_recovers_from_a_transient_failure(
    registry, make_settings
):
    settings = cdr_settings(
        make_settings, cdr_retry_minutes=1, cdr_retry_attempts=2
    )
    job = CdrSyncJob(registry, FakeClient(), settings, FakeLoad())
    calls: list[int] = []
    outcomes = [
        {"2026-12-08": {"wireless": FAILED}},
        {"2026-12-08": {"wireless": "done"}},
    ]

    async def fake_run_due():
        calls.append(1)
        return outcomes[len(calls) - 1]

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    job.run_due = fake_run_due  # type: ignore[method-assign]
    job.sleep = fake_sleep

    result = await job._run_with_retries()

    assert result == {"2026-12-08": {"wireless": "done"}}
    assert len(calls) == 2
    assert sleeps == [60]


def test_next_run_at():
    assert next_run_at(FIXED, 7).isoformat() == "2026-12-09T07:00:00+00:00"
    after = datetime(2026, 12, 9, 7, 30, tzinfo=UTC)
    assert next_run_at(after, 7).isoformat() == "2026-12-10T07:00:00+00:00"


def test_block_mask_covers_all_cdr_block_sources():
    assert WIRELESS & BLOCK_MASK


async def test_cdr_updates_the_live_block_index(registry, make_settings):
    settings = cdr_settings(make_settings)
    client = FakeClient({"wireless": {1: [{"ani": "19138452432"}], 2: []}})
    index = BlockIndex()
    job = CdrSyncJob(registry, client, settings, FakeLoad(), index)

    results = await job.run(now=FIXED)

    assert results["wireless"] == "done"
    assert index.contains(9138452432)


async def test_non_advancing_portal_stops_instead_of_looping(registry, make_settings):
    settings = cdr_settings(make_settings)
    # A portal that ignores `page` and returns the same payload forever.
    client = FakeClient(
        {
            "wireless": {
                1: [{"ani": "9138452432"}],
                2: [{"ani": "9138452432"}],
                3: [],
            }
        }
    )
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "partial"
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert "did not advance" in run["error"]
    assert run["last_page"] == 1
    assert [call[3] for call in client.calls] == [1, 2]


async def test_poison_page_is_skipped_and_the_rest_imports(registry, make_settings):
    settings = cdr_settings(make_settings, cdr_retry_attempts=1)
    client = FakeClient(
        {
            "wireless": {
                1: [{"unexpected": "value"}],
                2: [{"ani": "9138452432"}],
                3: [],
            }
        }
    )
    job = CdrSyncJob(registry, client, settings, FakeLoad())

    results = await job.run(now=FIXED)

    assert results["wireless"] == "partial"
    run = await registry.jobs.get("cdr_sync", "2026-12-08", "wireless")
    assert "skipped unparseable pages 1" in run["error"]
    assert run["last_page"] == 2
    assert (await registry.numbers.get_flags("9138452432")) & WIRELESS
