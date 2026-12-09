"""Scale and latency acceptance tests for 120,000 continuous events."""

from __future__ import annotations

import time

import pytest

from fact_table import FactTable
from fact_table.scenario import run_performance_demo, run_recovery_demo
from fact_table.sources import ScriptedChangeLog, make_change

pytestmark = pytest.mark.default


def test_engine_ingests_120k_events_in_seconds(tmp_path) -> None:
    db_path = tmp_path / "throughput.sqlite3"
    table = FactTable(path=db_path)
    log = ScriptedChangeLog()
    total = 120_000
    for index in range(1, total + 1):
        log.add(
            make_change(
                index,
                "insert",
                db="perf",
                coll="throughput",
                document_key={"_id": index},
                full_document={"_id": index, "i": index},
                origin_id=f"perf-{index:06d}",
            )
        )
    started = time.perf_counter()
    batch_size = 4_000
    entries = log.entries
    for start in range(0, len(entries), batch_size):
        result = table.apply_batch(entries[start : start + batch_size], watcher_id="engine")
        assert result.confirmed == len(entries[start : start + batch_size])
    elapsed = time.perf_counter() - started

    assert table.fact_count() == total
    assert elapsed < 20.0, f"120k ingestion took {elapsed:.1f}s"
    rate = total / elapsed
    assert rate > 10_000, f"throughput only {rate:.0f} events/s"
    table.close()


def test_dual_path_fast_path_lands_while_other_listener_delayed(tmp_path) -> None:
    report = run_performance_demo(tmp_path / "perf", event_count=120_000, gate_delay_seconds=0.5)
    assert report["engine_fact_count"] == 120_000
    assert report["fast_fact_count"] == 120_000
    assert report["slow_fact_count"] == 200
    assert report["runner_drained"] is True
    assert report["slow_worker_finished"] is True
    assert report["fast_path_seconds"] is not None
    assert report["fast_path_seconds"] < 20.0
    assert report["engine_seconds"] < 20.0


def test_full_scale_recovery_reread_below_ten_percent(tmp_path) -> None:
    report = run_recovery_demo(tmp_path / "rec", total=120_000, confirmed=117_000)
    assert report.passes()
    assert report.reread_ratio < 0.1
    assert report.gap_recovered
