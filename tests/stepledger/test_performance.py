"""Scale requirements for the 100,000-step normal book.

A change that only touches one activity's quantiles must not read any
unrelated activity body: the selective reopen stays under one tenth of a full
reopen's read volume and its added resident peak stays below 48 MiB.
"""

from __future__ import annotations

import shutil
import tracemalloc
from decimal import Decimal

import pytest

from stepledger import LedgerService

from .conftest import event, share

ACTIVITIES = 25_000
STEPS_PER_ACTIVITY = 4
MEMORY_LIMIT_BYTES = 48 * 1024 * 1024
TARGET_ACTIVITY = "A000007"


def _big_book_records():
    return [
        event(
            "approval_issue",
            f"e{index}",
            f"A{index:06d}",
            "2026-01",
            shares=[
                share("X", "0.02"),
                share("Y", "0.02"),
                share("Z", "0.01"),
                share("W", "0.01"),
            ],
        )
        for index in range(ACTIVITIES)
    ]


@pytest.fixture(scope="module")
def big_book_dir(tmp_path_factory):
    directory = tmp_path_factory.mktemp("big_book")
    service = LedgerService(directory)
    service.ingest_events(_big_book_records())
    service.close()
    return directory


@pytest.fixture
def service(big_book_dir, tmp_path):
    # each test works on an isolated copy of the once-built big book
    workdir = tmp_path / "book"
    shutil.copytree(big_book_dir, workdir)
    ledger = LedgerService(workdir)
    yield ledger
    ledger.close()


def test_book_holds_one_hundred_thousand_steps(service):
    state = service.reopen()
    assert len(state.positions) == ACTIVITIES * STEPS_PER_ACTIVITY


def test_selective_reopen_reads_under_one_tenth(service):
    service.metrics.reset()
    service.reopen()
    full_reads = service.metrics.records_read
    assert full_reads == ACTIVITIES

    service.metrics.reset()
    selective = service.reopen_activity(TARGET_ACTIVITY)
    selective_reads = service.metrics.records_read
    assert selective_reads == 1
    assert selective_reads < full_reads / 10
    assert selective.events_applied == 1


def test_selective_reopen_added_peak_under_48_mib(service):
    # warm the index without loading any activity body
    service.store.known_activities()

    tracemalloc.start()
    tracemalloc.reset_peak()
    selective = service.reopen_activity(TARGET_ACTIVITY)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert peak < MEMORY_LIMIT_BYTES
    assert selective.activity_total(TARGET_ACTIVITY) == Decimal("0.06")


def test_single_change_isolates_to_its_activity(service):
    before = service.reopen().month_report("2026-01")

    service.ingest_events(
        [
            event(
                "resign",
                "patch-7",
                TARGET_ACTIVITY,
                "2026-01",
                shares=[
                    share("X", "0.03"),
                    share("Y", "0.02"),
                    share("Z", "0.01"),
                ],
            )
        ]
    )
    after = service.reopen().month_report("2026-01")
    changed = [
        activity for activity in before if before[activity] != after[activity]
    ]
    assert changed == [TARGET_ACTIVITY]
    assert after[TARGET_ACTIVITY] == {
        "X": Decimal("0.03"),
        "Y": Decimal("0.02"),
        "Z": Decimal("0.01"),
    }
