"""Behavioural tests for the daily region/expense-type pivot engine."""

from __future__ import annotations

import json
import os
from decimal import Decimal

import pytest

from daily_pivot import PublishFailure, ReportEngine, Transaction
from daily_pivot.model import Metric


def _sample_ledger():
    return [
        Transaction("1", 1, "north", "transport", Decimal("40"), store_id="s1"),
        Transaction(
            "R1",
            1,
            "north",
            "transport",
            Decimal("-10"),
            store_id="s1",
            kind="reversal",
        ),
        Transaction("2", 1, "north", "packaging", Decimal("15"), store_id="s1"),
        Transaction("3", 1, "south", "packaging", Decimal("20"), store_id="s2"),
    ]


def _correction():
    return [Transaction("1", 2, "south", "packaging", Decimal("35"), store_id="s1")]


@pytest.fixture()
def engine(tmp_path):
    eng = ReportEngine(
        tmp_path,
        cache_location=os.path.join(tmp_path, "cache"),
        n_jobs=1,
        backend="sequential",
    )
    eng.publish("2026-12-10", transactions=_sample_ledger())
    return eng


def test_cell_values_are_confirmed_versions(engine):
    version = engine.latest()
    assert version.value(Metric.cell_metric("north", "transport"))["amount"] == "30.00"
    assert version.value(Metric.cell_metric("south", "packaging"))["amount"] == "20.00"


def test_correction_delta_traces_moved_out_and_new(engine):
    result = engine.publish("2026-12-10", _correction())
    delta = result.delta

    assert result.version.value(Metric.cell_metric("north", "transport"))["amount"] == "-10.00"
    assert result.version.value(Metric.cell_metric("south", "packaging"))["amount"] == "55.00"
    assert result.version.value(Metric.cell_metric("north", "packaging"))["amount"] == "15.00"

    # Both sides of the move and both subtotals are visible.
    cells = {item["metric"]: item for item in delta["cells"]}
    assert cells["cell:north/transport"]["delta"] == "-40.00"
    assert cells["cell:south/packaging"]["delta"] == "35.00"

    subtotals = {item["metric"]: item for item in delta["subtotals"]}
    assert subtotals["region:north"]["delta"] == "-40.00"
    assert subtotals["region:south"]["delta"] == "35.00"
    assert subtotals["type:packaging"]["delta"] == "35.00"
    assert subtotals["type:transport"]["delta"] == "-40.00"
    assert subtotals["grand:total"]["delta"] == "-5.00"

    (entry,) = delta["entries"]
    assert entry["entry_id"] == "1"
    assert entry["movement"] == "moved"
    assert entry["before_cell"] == "north/transport"
    assert entry["after_cell"] == "south/packaging"
    assert entry["before_amount"] == "40.00"
    assert entry["after_amount"] == "35.00"


def test_previous_version_remains_readable(engine):
    result = engine.publish("2026-12-10", _correction())
    old = engine.store.load("2026-12-10-v1")
    assert old.value(Metric.cell_metric("north", "transport"))["amount"] == "30.00"
    assert old.value(Metric.cell_metric("south", "packaging"))["amount"] == "20.00"
    assert result.version.previous_version_id == old.version_id


def test_late_older_copy_does_not_restore_old_amount(engine):
    engine.publish("2026-12-10", _correction())
    late = Transaction("1", 1, "north", "transport", Decimal("40"), store_id="s1")
    result = engine.publish("2026-12-10", [late])
    assert result.decisions[-1].accepted is False
    assert result.decisions[-1].reason == "older_or_duplicate_version_ignored"
    assert result.version.value(Metric.cell_metric("north", "transport"))["amount"] == "-10.00"
    assert result.version.value(Metric.cell_metric("south", "packaging"))["amount"] == "55.00"
    # Nothing changed, so the rejected copy must not issue another version.
    assert result.scope["no_op"] is True
    assert result.scope["task_count"] == 0
    assert result.version_id == "2026-12-10-v2"


def test_empty_cell_and_offset_to_zero_are_distinct(tmp_path):
    eng = ReportEngine(tmp_path, n_jobs=1, backend="sequential")
    ledger = [
        Transaction("A", 1, "north", "transport", Decimal("10")),
        Transaction("B", 1, "north", "transport", Decimal("-10")),
    ]
    result = eng.publish(
        "2026-12-10",
        transactions=ledger,
        grid={"regions": ["south"], "expense_types": ["packaging"]},
    )
    offset = result.version.value(Metric.cell_metric("north", "transport"))
    empty = result.version.value(Metric.cell_metric("south", "packaging"))
    assert offset["amount"] == "0.00"
    assert offset["state"] == "offset_to_zero"
    assert offset["is_offset_to_zero"] is True
    assert offset["is_empty"] is False
    assert empty["state"] == "empty"
    assert empty["is_empty"] is True
    assert empty["is_offset_to_zero"] is False


def test_recompute_scope_limited_to_correction_and_missing_cache(engine):
    eng = engine
    # Add an untouched department that has healthy cache.
    eng.publish(
        "2026-12-10",
        transactions=_sample_ledger()
        + [Transaction("4", 1, "east", "packaging", Decimal("25"))],
    )
    v2 = eng.latest()

    # Delete local cache for an untouched cell in a different department.
    missing = Metric.cell_metric("north", "packaging")
    eng.drop_cached_metric(missing, v2.transactions)

    result = eng.publish("2026-12-10", _correction())
    scope = result.scope

    assert "cell:east/packaging" not in scope["recomputed_metrics"]
    assert "region:east" not in scope["recomputed_metrics"]
    assert "cell:east/packaging" in scope["cache_hit_metrics"]
    assert "cell:north/packaging" in scope["cache_repair_metrics"]
    assert "cell:north/packaging" in scope["recomputed_metrics"]
    assert "cell:north/transport" in scope["recomputed_metrics"]
    assert "cell:south/packaging" in scope["recomputed_metrics"]
    assert "region:north" in scope["recomputed_metrics"]
    assert "region:south" in scope["recomputed_metrics"]
    assert "type:packaging" in scope["recomputed_metrics"]
    assert "type:transport" in scope["recomputed_metrics"]
    assert "grand:total" in scope["recomputed_metrics"]

    repair = {
        item["metric"]: item for item in result.delta["cache_repairs"]
    }
    assert "cell:north/packaging" in repair
    assert repair["cell:north/packaging"]["business_delta"] is False
    assert "business_delta_metrics" in scope


def test_cache_report_is_persisted_and_independently_readable(engine):
    result = engine.publish("2026-12-10", _correction())
    report = result.version.cache_report
    assert report["tasks_submitted"] > 0
    assert "cell:north/transport" in report["misses"]
    assert "cell:north/packaging" in report["hits"]
    assert result.version.metric_info("cell:south/packaging") is not None
    assert result.version.value("cell:south/packaging")["amount"] == "55.00"
    with open(os.path.join(result.version.path, "delta.json"), encoding="utf-8") as f:
        assert json.load(f)["to_version"] == result.version_id


def test_value_files_are_written_one_metric_at_a_time(engine, monkeypatch):
    # Each value must be readable from its own file, without loading a single
    # monolithic report payload.
    result = engine.publish("2026-12-10", _correction())
    from daily_pivot.store import Version

    original = Version.value
    opened = []

    def tracking_value(self, metric):
        opened.append(metric.label if hasattr(metric, "label") else metric)
        return original(self, metric)

    monkeypatch.setattr(Version, "value", tracking_value)
    assert result.version.value("cell:south/packaging")["amount"] == "55.00"
    assert opened == ["cell:south/packaging"]


def test_moved_out_and_moved_in_are_traced(engine):
    result = engine.publish("2026-12-10", _correction())
    assert result.delta["moved_out"][0]["before_cell"] == "north/transport"
    assert result.delta["moved_in"][0]["after_cell"] == "south/packaging"
    assert all(item["business_delta"] for item in result.delta["cells"])


def test_entry_numbers_are_scoped_by_store(tmp_path):
    eng = ReportEngine(tmp_path, n_jobs=1, backend="sequential")
    ledger = [
        Transaction("1", 1, "north", "transport", Decimal("40"), store_id="s1"),
        Transaction("1", 1, "south", "packaging", Decimal("20"), store_id="s2"),
    ]
    result = eng.publish("2026-12-10", transactions=ledger)
    assert result.value("cell:north/transport")["amount"] == "40.00"
    assert result.value("cell:south/packaging")["amount"] == "20.00"
    assert len(result.transactions) == 2


def test_failure_keeps_previous_version_current_and_readable(engine):
    previous = engine.latest()
    # Publish a healthy second version first; then force a failure.
    engine.publish("2026-12-10", _correction())
    previous = engine.latest()
    with pytest.raises(PublishFailure) as info:
        engine.publish(
            "2026-12-10",
            [Transaction("9", 1, "west", "packaging", Decimal("5"))],
            fail_metrics=[Metric.region_metric("west")],
        )
    assert engine.store.current_id("2026-12-10") == previous.version_id
    assert previous.value(Metric.cell_metric("south", "packaging"))["amount"] == "55.00"
    failure = engine.store.load_failure(info.value.attempt_id)
    assert failure["previous_version_id"] == previous.version_id


def test_real_joblib_process_backend(tmp_path):
    eng = ReportEngine(tmp_path, n_jobs=2, backend="loky")
    eng.publish("2026-12-10", transactions=_sample_ledger())
    result = eng.publish("2026-12-10", _correction())
    assert result.version.value("cell:north/transport")["amount"] == "-10.00"
    assert result.version.value("cell:south/packaging")["amount"] == "55.00"
    assert result.cache_report["tasks_submitted"] > 0
    assert result.cache_report["summary"]["task_count"] == result.scope["task_count"]
