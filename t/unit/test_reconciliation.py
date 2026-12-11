"""Acceptance tests for GSB1109-PERSONAL-63113 reconciliation scenario.

Every numeric invariant from the task narrative is pinned here:

* morning paper 12 with genuine confirmations 3 + 4 -> actual 7 / pending 5;
* afternoon paper 7, confirmed 4, scope unconfirmed -> scope pending;
* the legacy fabricated 5-item order is preserved as a marked legacy version
  but never created by current reconciliation;
* a third valid confirmation (5) with a duplicated old 4 -> morning 12 / 0;
* another official paper edition printing 11 -> discrepancy conflict (+1);
* month slips 1-20 (A) and 15-31 (B); A: 30/27 before the day-10 revision
  4 -> 6, then 29/1; B keeps its own edition and misses the shared 18th batch;
* 200,000 out-of-window messages are excluded by a pushed-down range query;
* staged abort / interruption recovery is idempotent and every version opens.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reconciliation as recon  # noqa: E402
from reconciliation import (  # noqa: E402
    DateWindow,
    IncomingItem,
    Reconciler,
    ReportStatus,
    VersionRepository,
    build_canonical_scenario,
    build_daily_world,
    build_monthly_world,
    seed_message_library,
)
from reconciliation.cli import main as cli_main  # noqa: E402
from reconciliation.engine import ReconciliationService  # noqa: E402


DAY = date(2026, 12, 12)


def _morning_line(report):
    return next(line for line in report.lines if line.scope == "morning")


def _afternoon_line(report):
    return next(line for line in report.lines if line.scope == "afternoon")


# --------------------------------------------------------------------------- #
# Daily morning / afternoon
# --------------------------------------------------------------------------- #


def test_faithful_morning_is_7_actual_5_pending_and_adds_no_orders():
    world = build_daily_world()
    line = _morning_line(world.faithful)

    assert line.paper_total == 12
    assert line.actual == 7
    assert line.pending == 5
    assert line.status is ReportStatus.PENDING_SUPPLEMENT
    assert line.status_zh == "待补"
    assert [(item.key, item.quantity) for item in line.counted] == [
        ("order-3", 3),
        ("order-4", 4),
    ]
    assert world.faithful.adjustments == ()
    assert world.faithful.summary["morning"]["business_orders_added"] == 0
    counted_keys = {item.key for item in line.counted}
    assert "order-5" not in counted_keys
    assert all(item.quantity != 5 for item in line.counted)


def test_afternoon_is_actual_4_with_scope_pending():
    world = build_daily_world()
    line = _afternoon_line(world.faithful)

    assert line.paper_total == 7
    assert line.actual == 4
    assert line.scope_confirmed is False
    assert line.status is ReportStatus.SCOPE_PENDING
    assert line.status_zh == "范围待核"
    assert line.pending is None
    assert line.arithmetic_gap == 3
    assert [item.quantity for item in line.counted] == [4]


def test_legacy_fabricated_five_order_is_openable_but_quarantined_from_new_reports(tmp_path):
    world = build_daily_world()
    repo = VersionRepository(tmp_path / "store")
    repo.save_version(world.legacy)
    repo.save_version(world.faithful)

    legacy = repo.open_version(world.legacy.version_id)
    assert len(legacy.adjustments) == 1
    fake = legacy.adjustments[0]
    assert fake.quantity == 5
    assert fake.fabricated is True
    assert "不存在" in fake.description
    assert _morning_line(legacy).actual == 7

    faithful = repo.open_version(world.faithful.version_id)
    assert faithful.adjustments == ()
    assert faithful.summary["morning"]["business_orders_added"] == 0


def test_third_valid_confirmation_closes_morning_and_drops_duplicate_old_four():
    world = build_daily_world()
    line = _morning_line(world.with_third)

    assert line.paper_total == 12
    assert line.actual == 12
    assert line.pending == 0
    assert line.status is ReportStatus.CONFIRMED
    assert line.status_zh == "对账确认"
    assert [(item.key, item.quantity) for item in line.counted] == [
        ("order-3", 3),
        ("order-4", 4),
        ("order-5", 5),
    ]
    duplicates = [item for item in line.excluded if item.reason == "duplicate"]
    assert len(duplicates) == 1
    assert duplicates[0].source_id == "MSG-4-OLD-DUP"
    assert duplicates[0].quantity == 4
    assert duplicates[0].kept_id == "MSG-4"
    assert world.with_third.provenance.incoming_ids == (
        "MSG-3",
        "MSG-4",
        "MSG-5-THIRD",
    )
    afternoon = _afternoon_line(world.with_third)
    assert afternoon.status is ReportStatus.SCOPE_PENDING
    assert afternoon.actual == 4


def test_official_paper_edition_11_shows_conflict_and_keeps_three_real_items():
    world = build_daily_world()
    line = _morning_line(world.official_conflict)

    assert line.paper_edition_id == "PAPER-AM-OFFICIAL-11"
    assert line.paper_total == 11
    assert line.actual == 12
    assert line.status is ReportStatus.DISCREPANCY_CONFLICT
    assert line.status_zh == "差额冲突"
    assert line.conflict_delta == 1
    assert line.pending == -1
    assert [item.quantity for item in line.counted] == [3, 4, 5]
    assert world.official_conflict.provenance.incoming_ids == (
        "MSG-3",
        "MSG-4",
        "MSG-5-THIRD",
    )
    assert _afternoon_line(world.official_conflict).status is ReportStatus.SCOPE_PENDING


def test_daily_versions_each_open_independently_with_stable_hashes(tmp_path):
    world = build_daily_world()
    repo = VersionRepository(tmp_path / "store")
    reports = [world.legacy, world.faithful, world.with_third, world.official_conflict]
    for report in reports:
        repo.save_version(report)

    summaries = repo.list_versions()
    assert [item.version_id for item in summaries] == [r.version_id for r in reports]
    for report in reports:
        opened = repo.open_version(report.version_id)
        assert opened.version_id == report.version_id
        assert opened.content_hash() == report.content_hash()
        serialized = json.loads(json.dumps(report.to_dict()))
        roundtrip = recon.ReportVersion.from_dict(serialized)
        assert roundtrip.content_hash() == report.content_hash()
        relationship = repo.coverage_relationship(report.version_id)
        assert relationship["version_id"] == report.version_id
        assert relationship["lines"]


# --------------------------------------------------------------------------- #
# Staging, interruption recovery and idempotency
# --------------------------------------------------------------------------- #


def test_staged_abort_keeps_committed_versions_and_hides_staged_one(tmp_path):
    repo = VersionRepository(tmp_path / "store")
    world = build_daily_world()
    repo.save_version(world.faithful)

    staged_id = repo.stage(world.with_third)
    assert repo.list_staging() == [staged_id]
    repo.abort_staging(staged_id)

    assert repo.list_staging() == []
    assert repo.has_version(world.with_third.version_id) is False
    assert repo.has_version(world.faithful.version_id) is True
    recovery = repo.recover()
    assert recovery.quarantined_staging == ()
    assert world.faithful.version_id in recovery.committed


def test_interrupted_recovery_replays_without_double_confirmation(tmp_path):
    repo = VersionRepository(tmp_path / "store")
    world = build_daily_world()
    committed, first_new = repo.save_version(
        world.faithful, idempotency_key="key-faithful"
    )
    assert first_new is True

    interrupted_id = repo.stage(world.official_conflict)

    recovered_repo = VersionRepository(tmp_path / "store")
    recovery = recovered_repo.recover()
    assert interrupted_id in recovery.quarantined_staging
    assert world.official_conflict.version_id not in recovery.committed
    assert world.faithful.version_id in recovery.committed

    third, third_new = recovered_repo.save_version(
        world.with_third, idempotency_key="key-third"
    )
    assert third_new is True
    _, replay_new = recovered_repo.save_version(
        world.with_third, idempotency_key="key-third"
    )
    assert replay_new is False

    opened = recovered_repo.open_version(world.with_third.version_id)
    morning = _morning_line(opened)
    assert morning.actual == 12
    assert morning.pending == 0
    assert morning.status is ReportStatus.CONFIRMED
    assert len([item for item in morning.counted if item.key == "order-5"]) == 1
    assert recovered_repo.ledger.applied_ids() == ("key-faithful", "key-third")
    assert committed.version_id == world.faithful.version_id

    conflict_first, conflict_new = recovered_repo.save_version(
        world.official_conflict, idempotency_key="key-conflict-11"
    )
    assert conflict_new is True
    _, conflict_replay_new = recovered_repo.save_version(
        world.official_conflict, idempotency_key="key-conflict-11"
    )
    assert conflict_replay_new is False
    conflict_opened = recovered_repo.open_version(world.official_conflict.version_id)
    conflict_line = _morning_line(conflict_opened)
    assert conflict_line.status is ReportStatus.DISCREPANCY_CONFLICT
    assert conflict_line.conflict_delta == 1
    assert len([item for item in conflict_line.counted if item.key == "order-5"]) == 1
    conflict_files = list(
        (tmp_path / "store" / "versions").glob("R-DAILY-03-OFFICIAL-EDITION-11.json")
    )
    assert len(conflict_files) == 1


def test_ledger_apply_once_runs_producer_single_time(tmp_path):
    from reconciliation import IdempotencyLedger

    ledger = IdempotencyLedger(tmp_path / "ledger.json")
    calls = 0

    def producer():
        nonlocal calls
        calls += 1
        return "result"

    first, applied_first = ledger.apply_once("evt-1", producer)
    second, applied_second = ledger.apply_once("evt-1", producer)
    assert (first, applied_first) == ("result", True)
    assert (second, applied_second) == (None, False)
    assert calls == 1

    reloaded = IdempotencyLedger(tmp_path / "ledger.json")
    assert reloaded.was_applied("evt-1") is True


def test_service_publish_is_idempotent(tmp_path):
    repo = VersionRepository(tmp_path / "store")
    service = ReconciliationService(repo)
    world = build_daily_world()
    _, created = service.publish(world.faithful, idempotency_key="svc-key")
    assert created is True
    _, created_again = service.publish(world.faithful, idempotency_key="svc-key")
    assert created_again is False


# --------------------------------------------------------------------------- #
# Month-end overlapping slips and revisions
# --------------------------------------------------------------------------- #


def test_slip_a_before_revision_has_27_actual_and_3_pending():
    world = build_monthly_world()
    line = world.report_a_old.lines[0]
    assert line.paper_edition_id == "JIA-202612-v1"
    assert line.paper_total == 30
    assert line.actual == 27
    assert line.pending == 3
    assert line.status is ReportStatus.PENDING_SUPPLEMENT
    d10 = next(item for item in line.counted if item.key == "D10")
    assert d10.quantity == 4
    assert d10.source_ids == ("COV-A-D10-R0",)


def test_late_revision_supersedes_day10_four_to_six_giving_29_and_1():
    world = build_monthly_world()
    line = world.report_a_new.lines[0]

    assert line.paper_edition_id == "JIA-202612-v2"
    assert line.paper_total == 30
    assert line.actual == 29
    assert line.pending == 1
    assert line.status is ReportStatus.PENDING_SUPPLEMENT

    d10 = next(item for item in line.counted if item.key == "D10")
    assert d10.quantity == 6
    assert d10.revision == 1
    assert d10.source_ids == ("COV-A-D10-R1",)

    superseded = [item for item in line.excluded if item.reason == "superseded_revision"]
    assert len(superseded) == 1
    assert superseded[0].source_id == "COV-A-D10-R0"
    assert superseded[0].quantity == 4

    # Re-running the revision resolution must not add 4 + 6.
    again, excluded_again = Reconciler.resolve_voucher_revisions(world.vouchers_a_new)
    d10_canonical = [v for v in again if v.record_key == "D10"]
    assert len(d10_canonical) == 1
    assert d10_canonical[0].quantity == 6
    assert len(excluded_again) == 1


def test_slip_b_uses_own_official_edition_excludes_day10_and_keeps_d18_gap(tmp_path):
    world = build_monthly_world()
    line = world.report_b.lines[0]

    assert line.paper_edition_id == "YI-202612-v1"
    assert world.report_b.provenance.paper_edition_ids == ("YI-202612-v1",)
    assert world.slip_b_v1.window == DateWindow.from_strings("2026-12-15", "2026-12-31")
    assert world.slip_b_v1.window.contains(date(2026, 12, 10)) is False

    assert line.paper_total == 23
    assert line.actual == 18
    assert line.pending == 5
    assert line.status is ReportStatus.PENDING_SUPPLEMENT
    assert line.uncovered_keys == ("D18-SHARED",)
    counted_keys = {item.key for item in line.counted}
    assert "D10" not in counted_keys
    assert "D18-SHARED" not in counted_keys
    assert all(not source.startswith("COV-A-") for item in line.counted for source in item.source_ids)

    repo = VersionRepository(tmp_path / "store")
    repo.save_version(world.report_b)
    relationship = repo.coverage_relationship(world.report_b.version_id)
    rel_line = relationship["lines"][0]
    assert rel_line["paper_slip_id"] == "B"
    assert rel_line["window"]["start"] == "2026-12-15"
    assert rel_line["uncovered_keys"] == ["D18-SHARED"]


def test_shared_day18_batch_coverage_is_scoped_and_intersection_is_not_confirmed():
    world = build_monthly_world()
    overlap = world.overlap

    assert overlap.window == DateWindow.from_strings("2026-12-15", "2026-12-20")
    assert overlap.confirmed is False
    row = overlap.rows[0]
    assert row.batch_key == "D18-SHARED"
    assert row.day == date(2026, 12, 18)
    assert row.quantity == 5
    assert row.coverage["A"].startswith("covered:COV-A-D18:")
    assert row.coverage["B"] == "missing"
    assert row.confirmed is False

    line_a = world.report_a_new.lines[0]
    d18_a = next(item for item in line_a.counted if item.key == "D18-SHARED")
    assert d18_a.quantity == 5
    assert d18_a.source_ids == ("COV-A-D18",)

    assert "COV-A-D18" not in world.report_b.provenance.voucher_ids
    assert world.report_overlap.summary["intersection_confirmed"] is False


def test_window_intersection_math():
    a = DateWindow.from_strings("2026-12-01", "2026-12-20")
    b = DateWindow.from_strings("2026-12-15", "2026-12-31")
    assert a.intersection(b) == DateWindow.from_strings("2026-12-15", "2026-12-20")
    assert a.overlaps(b)
    disjoint = DateWindow.from_strings("2026-11-01", "2026-11-30")
    assert a.intersection(disjoint) is None
    assert not a.overlaps(disjoint)


# --------------------------------------------------------------------------- #
# 200k out-of-window library and pushed-down range query
# --------------------------------------------------------------------------- #


def test_sqlite_window_query_excludes_200000_out_of_window_rows(tmp_path):
    in_window = [
        IncomingItem(
            item_id="RAW-D10-ORIG",
            business_key="record-D10",
            day=date(2026, 12, 10),
            quantity=4,
            record_key="D10",
        ),
        IncomingItem(
            item_id="RAW-D18",
            business_key="batch-D18",
            day=date(2026, 12, 18),
            quantity=5,
            record_key="D18-SHARED",
        ),
    ]
    db_path = tmp_path / "messages.sqlite"
    store, outside_seeded, in_seeded = seed_message_library(
        db_path, outside_count=200_000, in_window_messages=in_window
    )
    try:
        assert outside_seeded == 200_000
        assert in_seeded == 2
        assert store.count() == 200_002
        assert store.count_outside("2026-12-01", "2026-12-31") == 200_000

        delivered = store.window("2026-12-01", "2026-12-31")
        assert {message.item_id for message in delivered} == {"RAW-D10-ORIG", "RAW-D18"}
        assert all(date(2026, 12, 1) <= message.day <= date(2026, 12, 31) for message in delivered)
        assert store.last_params == ("2026-12-01", "2026-12-31")
        plan = " ".join(store.query_plan("2026-12-01", "2026-12-31"))
        assert "idx_messages_day" in plan or "USING INDEX" in plan
    finally:
        store.close()


def test_inmemory_window_store_uses_bounds_not_full_scan():
    from reconciliation import InMemoryMessageStore

    store = InMemoryMessageStore(
        [
            IncomingItem("IN-1", "k1", date(2026, 11, 1), 1),
            IncomingItem("IN-2", "k2", date(2026, 12, 10), 4),
            IncomingItem("IN-3", "k3", date(2027, 1, 2), 2),
        ]
    )
    delivered = store.window("2026-12-01", "2026-12-31")
    assert [item.item_id for item in delivered] == ["IN-2"]
    assert store.last_bounds == ("2026-12-01", "2026-12-31")
    assert store.window_calls == 1
    assert store.full_reads == 0


# --------------------------------------------------------------------------- #
# End-to-end builder + CLI artifacts
# --------------------------------------------------------------------------- #


def test_canonical_builder_artifacts_match_every_pinned_number(tmp_path):
    out = tmp_path / "reconciliation_output"
    result = build_canonical_scenario(out, outside_count=200_000)

    summary = result.summary
    assert summary["daily"]["morning_faithful"] == {
        "paper_total": 12,
        "actual": 7,
        "pending": 5,
        "status": "pending_supplement",
        "status_zh": "待补",
        "real_confirmations": {"order-3": 3, "order-4": 4},
        "fabricated_business_orders_added": 0,
    }
    assert summary["daily"]["afternoon"]["actual"] == 4
    assert summary["daily"]["afternoon"]["status"] == "scope_pending"
    third = summary["daily"]["morning_with_third_confirmation"]
    assert third["actual"] == 12 and third["pending"] == 0
    assert third["duplicate_old_four_not_counted"] == 4
    conflict = summary["daily"]["morning_official_edition_11"]
    assert conflict["paper_total"] == 11 and conflict["actual"] == 12
    assert conflict["conflict_delta"] == 1
    assert conflict["status"] == "discrepancy_conflict"

    assert summary["monthly"]["slip_a_old"] == {
        "slip": "甲单",
        "edition": "JIA-202612-v1",
        "window": ["2026-12-01", "2026-12-20"],
        "paper_total": 30,
        "received": 27,
        "pending": 3,
        "day10_original": 4,
    }
    assert summary["monthly"]["slip_a_new"]["actual_received"] == 29
    assert summary["monthly"]["slip_a_new"]["pending"] == 1
    assert summary["monthly"]["slip_a_new"]["day10_revision"] == {"from": 4, "to": 6}
    assert summary["monthly"]["slip_b_official"]["uses_own_official_edition"] is True
    assert summary["monthly"]["slip_b_official"]["uncovered_keys"] == ["D18-SHARED"]
    assert summary["monthly"]["intersection_day18"]["reconciliation_confirmed"] is False

    assert result.recovery_check["ok"] is True
    assert result.library_stats["total_messages"] == 200_003
    assert result.library_stats["outside_window"] == 200_000

    for relative in (
        "summary.json",
        "reconciliation_report.json",
        "overlap.json",
        "window_delivery.json",
        "recovery_check.json",
        "index.json",
        "versions/R-DAILY-01-FAITHFUL.json",
        "versions/R-MONTH-A-NEW-V2.json",
        "versions/R-MONTH-B-OFFICIAL-V1.json",
        "data/messages.sqlite",
    ):
        assert (out / relative).exists(), relative

    master = json.loads((out / "reconciliation_report.json").read_text(encoding="utf-8"))
    assert len(master["versions"]) == 8
    delivery = json.loads((out / "window_delivery.json").read_text(encoding="utf-8"))
    assert delivery["delivered_count"] == 3
    assert {m["item_id"] for m in delivery["delivered_messages"]} == {
        "RAW-D10-ORIG",
        "RAW-D10-REV",
        "RAW-D18",
    }

    repo = VersionRepository(out)
    assert len(repo.list_versions()) == 8
    relationship = repo.coverage_relationship("R-MONTH-A-NEW-V2")
    a_line = relationship["lines"][0]
    assert (a_line["paper_total"], a_line["actual"], a_line["pending"]) == (30, 29, 1)


def test_cli_demo_versions_open_and_relationship(tmp_path, capsys):
    out = tmp_path / "cli-output"
    exit_code = cli_main(["demo", "--output", str(out), "--outside-count", "3"])
    assert exit_code == 0
    printed = capsys.readouterr().out
    assert "actual=7 pending=5 status=待补" in printed
    assert "actual=12 pending=0 status=对账确认" in printed
    assert "delta=1 status=差额冲突" in printed
    assert "actual=29 pending=1" in printed
    assert "confirmed=False" in printed
    assert "Recovery self-check     : ok=True" in printed

    assert cli_main(["versions", "--root", str(out)]) == 0
    versions_output = capsys.readouterr().out
    assert "R-MONTH-A-NEW-V2" in versions_output

    assert cli_main(["open", "--root", str(out), "--id", "R-DAILY-02-THIRD-CONFIRMATION"]) == 0
    opened = json.loads(capsys.readouterr().out)
    assert opened["version_id"] == "R-DAILY-02-THIRD-CONFIRMATION"

    assert cli_main(
        ["relationship", "--root", str(out), "--id", "R-MONTH-B-OFFICIAL-V1"]
    ) == 0
    relationship = json.loads(capsys.readouterr().out)
    assert relationship["lines"][0]["uncovered_keys"] == ["D18-SHARED"]


def test_cli_module_subprocess_runs_from_workspace(tmp_path):
    out = tmp_path / "subprocess-output"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "reconciliation",
            "demo",
            "--output",
            str(out),
            "--outside-count",
            "2",
            "--skip-recovery-check",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert (out / "summary.json").exists()
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["daily"]["morning_faithful"]["pending"] == 5


def test_root_reconcile_shim_exposes_same_api():
    import reconcile as shim

    assert shim.Reconciler is Reconciler
    assert shim.VersionRepository is VersionRepository
    assert shim.build_canonical_scenario is build_canonical_scenario
    assert recon.ReconciliationReport is recon.ReportVersion
