"""Regression tests for the rename-aware fact table (task GSB1109-62949).

These tests exercise the standalone ``fact_table`` package shipped at the
repository root.  The fuller acceptance suite lives in ``factledger_tests/``.
The tests are self-contained: they drive scripted change-stream events and
SQLite persistence, so no live MongoDB server is required.
"""

from __future__ import annotations

import pytest

from fact_table import FactTable
from fact_table.scenario import run_narrative, run_recovery_demo
from fact_table.sources import make_change


@pytest.mark.default
def test_rename_reuse_dual_listener_narrative(tmp_path) -> None:
    report = run_narrative(
        str(tmp_path / "state"),
        old_count=120,
        continuation_count=60,
        new_count=60,
        run_recovery=False,
        run_performance=False,
    )
    assert report.ok, report.checks
    assert report.fact_count == 240
    assert report.total_delivery_rows == 480
    assert report.lineage_count == 2
    assert report.invalid_credential_ranges >= 1
    assert report.twins_have_distinct_facts
    assert report.same_origin_confirmed_once


@pytest.mark.default
def test_crash_recovery_rereads_under_ten_percent(tmp_path) -> None:
    report = run_recovery_demo(tmp_path / "recovery", total=2_000, confirmed=1_900)
    assert report.passes()
    assert report.reread_ratio == 0.05
    assert report.gap_recovered


@pytest.mark.default
def test_duplicate_deliveries_confirm_one_fact(tmp_path) -> None:
    table = FactTable(path=tmp_path / "ledger.sqlite3")
    events = [
        make_change(
            index,
            "insert",
            db="db",
            coll="coll",
            document_key={"_id": index},
            full_document={"_id": index},
            origin_id=f"origin-{index}",
        )
        for index in range(1, 31)
    ]
    assert table.apply_batch(events, watcher_id="w1").confirmed == 30
    second = table.apply_batch(events, watcher_id="w2")
    assert second.duplicates == 30
    assert table.fact_count() == 30
    assert all(fact["delivery_count"] == 2 for fact in table.facts())
    table.close()
