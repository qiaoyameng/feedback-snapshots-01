"""End-to-end and unit tests for the supplier weekly XLS reconciliation package.

These tests build real legacy ``.xls`` fixtures with
:mod:`weekly_close.biffwriter` (readable by the repository's ``xlrd``) and
exercise the exact scenario from the task brief:

* signed complete Monday v2: A cancels, B corrects, N adds;
* original Tuesday C stays queryable on its own edition;
* the blank first-page region supplement is rejected and cannot cancel accounts;
* tail-total transaction-number look-alikes are excluded with coordinates;
* byte-identical re-uploads are idempotent;
* a crash before commit leaves the complete old published version visible;
* detail updates merge per day without whole-day replacement;
* every original row and tail total reconciles with the ledger.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest
import xlrd

from weekly_close import (
    Pipeline,
    build_reconciliation,
    build_canonical_workspace,
    parse_report,
    run_scripted_demo,
)
from weekly_close.biffwriter import write_xls
from weekly_close.model import find_txn_like, sha256_file
from weekly_close.scenario import write_order_manifest
from weekly_close.store import SimulatedInterruption

REPO_ROOT = Path(__file__).resolve().parent.parent
MON = "2026-12-07"
TUE = "2026-12-08"


@pytest.fixture()
def scenario(tmp_path):
    return build_canonical_workspace(tmp_path / "canonical")


def _view_ids(pipeline: Pipeline, supplier: str, day: str) -> list[str]:
    view = pipeline.store.published_view(supplier, day)
    assert view is not None
    return sorted(record["record_id"] for record in view["records"])


def _field(pipeline: Pipeline, supplier: str, day: str, record_id: str, field: str):
    view = pipeline.store.published_view(supplier, day)
    for record in view["records"]:
        if record["record_id"] == record_id:
            return record["fields"].get(field)
    raise KeyError(record_id)


# ---------------------------------------------------------------------------
# Fixture writer / parser fundamentals
# ---------------------------------------------------------------------------

def test_biffwriter_emits_real_xls_readable_by_xlrd(tmp_path):
    path = tmp_path / "mini.xls"
    write_xls(
        path,
        [("报表", [
            ["供应方：TEST", "版次：v1"],
            ["记录号", "服务日", "数量", "金额"],
            ["T-1", "2026-12-07", 3, 300],
            ["尾部总计", "", 3, 300],
        ])],
    )
    assert path.read_bytes()[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    assert xlrd.inspect_format(path=str(path)) == "xls"
    book = xlrd.open_workbook(str(path))
    sheet = book.sheet_by_name("报表")
    assert sheet.cell_value(2, 0) == "T-1"
    assert sheet.cell_value(2, 2) == 3.0
    assert sheet.cell_value(1, 1) == "服务日"


@pytest.mark.parametrize("text,expected", [
    ("TXN-20261208-TAIL-0007", "TXN-20261208"),
    ("流水号 202612070001 附", "202612070001"),
    ("TRX20261207009", "TRX20261207009"),
])
def test_transaction_like_detection(text, expected):
    hits = find_txn_like(text)
    assert hits
    assert expected in hits[0].text or any(expected in hit.text for hit in hits)


@pytest.mark.parametrize("text", ["ALPHA-A-001", "REC-001", "合计", "2026-12-07", "BETA-R3-01"])
def test_normal_record_ids_are_not_transaction_lookalikes(text):
    assert find_txn_like(text) == []


# ---------------------------------------------------------------------------
# Canonical fixture parsing and coverage proof
# ---------------------------------------------------------------------------

def test_canonical_reports_parse_with_verified_coverage(scenario):
    parsed = {path.name: parse_report(path) for path in scenario.all_files()}

    alpha_w1 = parsed[scenario.alpha_w1.name]
    assert alpha_w1.report_kind == "full"
    assert alpha_w1.coverage.complete is True
    assert alpha_w1.coverage.digest_verified is True
    assert len(alpha_w1.coverage.segments) == 2
    assert [segment.page_no for segment in alpha_w1.coverage.segments] == [1, 2]
    assert [record.record_id for record in alpha_w1.records] == [
        "ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004", "ALPHA-C-003", "ALPHA-E-005",
    ]
    assert [record.segment_index for record in alpha_w1.records] == [0, 0, 0, 1, 1]
    assert alpha_w1.tail_totals[0].lookalike_cells[0]["value"] == "TXN-20261208-TAIL-0007"
    assert alpha_w1.tail_totals[0].label_coord.label() == "ALPHA周报W1!R19C1"

    alpha_v2 = parsed[scenario.alpha_mon_v2.name]
    assert alpha_v2.coverage.complete is True
    assert alpha_v2.coverage.declared_days == [dt.date(2026, 12, 7)]
    assert [r.record_id for r in alpha_v2.records] == [
        "ALPHA-B-002", "ALPHA-D-004", "ALPHA-N-009",
    ]

    blank = parsed[scenario.beta_r3_blank.name]
    assert blank.report_kind == "full"
    assert blank.records == []
    assert blank.coverage.complete is False
    for reason in ("missing_signature", "incomplete_page_boundaries", "blank_first_page"):
        assert reason in blank.coverage.reasons

    detail = parsed[scenario.gamma_detail.name]
    assert detail.report_kind == "detail"
    assert detail.coverage.signed is True
    assert detail.coverage.digest_verified is True
    assert detail.records[0].fields["op"] == "更正"


# ---------------------------------------------------------------------------
# Core business invariants
# ---------------------------------------------------------------------------

def test_alpha_monday_v2_replaces_only_monday_and_keeps_tuesday_c(scenario):
    with Pipeline(scenario.workdir / "state") as pipe:
        w1 = pipe.process_file(scenario.alpha_w1)
        assert w1.status == "accepted"
        assert _view_ids(pipe, "ALPHA", MON) == ["ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004"]
        assert _field(pipe, "ALPHA", MON, "ALPHA-B-002", "amount") == "1000"
        assert _view_ids(pipe, "ALPHA", TUE) == ["ALPHA-C-003", "ALPHA-E-005"]

        v2 = pipe.process_file(scenario.alpha_mon_v2)
        assert v2.status == "accepted"
        monday = next(scope for scope in v2.scopes if scope.service_day == MON)
        assert {item.record_id for item in monday.additions} == {"ALPHA-N-009"}
        corrections = {item.record_id: item for item in monday.corrections}
        assert set(corrections) == {"ALPHA-B-002"}
        assert corrections["ALPHA-B-002"].changed_fields == ["quantity", "amount"]
        assert corrections["ALPHA-B-002"].before["amount"] == "1000"
        assert corrections["ALPHA-B-002"].after["amount"] == "1200"
        assert {item.record_id for item in monday.cancellations} == {"ALPHA-A-001"}
        # The Monday-only file has no Tuesday scope at all.
        assert all(scope.service_day != TUE for scope in v2.scopes)

        assert _view_ids(pipe, "ALPHA", MON) == ["ALPHA-B-002", "ALPHA-D-004", "ALPHA-N-009"]
        assert _field(pipe, "ALPHA", MON, "ALPHA-B-002", "quantity") == "12"
        assert _field(pipe, "ALPHA", MON, "ALPHA-B-002", "amount") == "1200"
        assert pipe.store.published_view("ALPHA", MON)["edition_label"] == "v2"
        assert pipe.store.published_view("ALPHA", MON)["seq"] == 2

        # Original Tuesday C remains queryable on the original v1 edition.
        tuesday = pipe.store.published_view("ALPHA", TUE)
        assert sorted(r["record_id"] for r in tuesday["records"]) == ["ALPHA-C-003", "ALPHA-E-005"]
        assert tuesday["edition_label"] == "v1"
        assert tuesday["seq"] == 1
        assert _field(pipe, "ALPHA", TUE, "ALPHA-C-003", "amount") == "700"


def test_blank_first_page_supplement_is_rejected_and_cannot_cancel(scenario):
    with Pipeline(scenario.workdir / "state") as pipe:
        pipe.process_file(scenario.beta_w1)
        before = pipe.store.published_view("BETA", TUE)
        before_uid = before["current_edition_uid"]
        assert set(_view_ids(pipe, "BETA", TUE)) == {"BETA-R3-01", "BETA-R3-02"}

        outcome = pipe.process_file(scenario.beta_r3_blank)
        assert outcome.status == "rejected"
        batch_reasons = [code for rejection in outcome.rejections if rejection.level == "batch"
                         for code in rejection.reason_codes]
        assert "blank_first_page" in batch_reasons
        assert "missing_signature" in batch_reasons

        after = pipe.store.published_view("BETA", TUE)
        assert after["current_edition_uid"] == before_uid
        assert set(_view_ids(pipe, "BETA", TUE)) == {"BETA-R3-01", "BETA-R3-02"}
        edition = pipe.store.current_edition("BETA", TUE)
        assert edition["seq"] == 1
        assert edition["edition_label"] == "v1"
        recorded = pipe.store.get_batch(sha256_file(scenario.beta_r3_blank))
        assert recorded["status"] == "rejected"


def test_duplicate_upload_does_not_increase_editions_or_transactions(scenario):
    with Pipeline(scenario.workdir / "state") as pipe:
        pipe.process_file(scenario.alpha_w1)
        pipe.process_file(scenario.alpha_mon_v2)
        batches_before = len(pipe.store.list_batches())
        monday_editions_before = pipe.store.conn.execute(
            "SELECT COUNT(*) AS n FROM editions WHERE supplier='ALPHA' AND service_day=?", (MON,)
        ).fetchone()["n"]
        record_rows_before = pipe.store.conn.execute("SELECT COUNT(*) AS n FROM edition_records").fetchone()["n"]

        duplicate = pipe.process_file(scenario.alpha_mon_v2)
        assert duplicate.status == "duplicate"
        assert duplicate.original_status == "accepted"
        # Re-uploading the original baseline bytes is also a duplicate.
        duplicate_w1 = pipe.process_file(scenario.alpha_w1)
        assert duplicate_w1.status == "duplicate"

        assert len(pipe.store.list_batches()) == batches_before
        monday_editions_after = pipe.store.conn.execute(
            "SELECT COUNT(*) AS n FROM editions WHERE supplier='ALPHA' AND service_day=?", (MON,)
        ).fetchone()["n"]
        assert monday_editions_after == monday_editions_before == 2
        record_rows_after = pipe.store.conn.execute("SELECT COUNT(*) AS n FROM edition_records").fetchone()["n"]
        assert record_rows_after == record_rows_before


def test_interrupted_commit_leaves_complete_old_version_visible(scenario):
    state_dir = scenario.workdir / "state"
    with Pipeline(state_dir) as pipe:
        pipe.process_file(scenario.alpha_w1)
        old_view_path = state_dir / "published" / "ALPHA__2026-12-07.json"
        old_snapshot = json.loads(old_view_path.read_text(encoding="utf-8"))
        assert [r["record_id"] for r in old_snapshot["records"]] == [
            "ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004",
        ]

        with pytest.raises(SimulatedInterruption):
            pipe.process_file(scenario.alpha_mon_v2, fault="before_commit")

        # The batch was rolled back and no fingerprint row exists.
        assert pipe.store.get_batch(sha256_file(scenario.alpha_mon_v2)) is None

        # External published view file and DB pointer still show the old v1.
        current = json.loads(old_view_path.read_text(encoding="utf-8"))
        assert [r["record_id"] for r in current["records"]] == [
            "ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004",
        ]
        assert current["edition_label"] == "v1"
        assert next(r["fields"]["amount"] for r in current["records"]
                    if r["record_id"] == "ALPHA-B-002") == "1000"
        assert _view_ids(pipe, "ALPHA", TUE) == ["ALPHA-C-003", "ALPHA-E-005"]

        # A clean retry of the same bytes now commits the new edition.
        outcome = pipe.process_file(scenario.alpha_mon_v2)
        assert outcome.status == "accepted"
        assert _view_ids(pipe, "ALPHA", MON) == ["ALPHA-B-002", "ALPHA-D-004", "ALPHA-N-009"]


def test_detail_update_merges_one_day_without_whole_replacement(scenario):
    with Pipeline(scenario.workdir / "state") as pipe:
        pipe.process_file(scenario.gamma_w1)
        outcome = pipe.process_file(scenario.gamma_detail)
        assert outcome.status == "accepted"
        scope = next(s for s in outcome.scopes if s.service_day == TUE)
        assert scope.mode == "detail"
        assert [item.record_id for item in scope.corrections] == ["GAMMA-G-01"]
        assert not scope.cancellations  # detail never removes unseen rows

        tuesday = pipe.store.published_view("GAMMA", TUE)
        assert tuesday["kind"] == "detail"
        assert tuesday["seq"] == 2
        assert sorted(r["record_id"] for r in tuesday["records"]) == ["GAMMA-G-01", "GAMMA-G-02"]
        assert _field(pipe, "GAMMA", TUE, "GAMMA-G-01", "quantity") == "9"
        assert _field(pipe, "GAMMA", TUE, "GAMMA-G-01", "amount") == "900"
        assert _field(pipe, "GAMMA", TUE, "GAMMA-G-02", "amount") == "50"
        # Monday scope is untouched by the Tuesday detail.
        monday = pipe.store.published_view("GAMMA", MON)
        assert monday["edition_label"] == "v1" and monday["seq"] == 1
        assert sorted(r["record_id"] for r in monday["records"]) == ["GAMMA-M-01"]


def test_supplier_scopes_are_isolated(scenario):
    evidence = run_scripted_demo(scenario.workdir / "demo")
    assert evidence["all_checks_passed"] is True
    with Pipeline(scenario.workdir / "demo" / "state") as pipe:
        recon = build_reconciliation(pipe)
        suppliers = {scope["supplier"] for scope in recon["ledger_scopes"]}
        assert suppliers == {"ALPHA", "BETA", "GAMMA"}
        for scope in recon["ledger_scopes"]:
            for record_id in scope["record_ids"]:
                assert record_id.startswith(scope["supplier"] + "-")


# ---------------------------------------------------------------------------
# Reconciliation completeness
# ---------------------------------------------------------------------------

def test_reconciliation_accounts_every_row_and_tie_out_totals(scenario):
    with Pipeline(scenario.workdir / "state") as pipe:
        pipe.process_file(scenario.alpha_w1)
        pipe.process_file(scenario.alpha_mon_v2)
        recon = build_reconciliation(pipe)

    assert recon["all_checks_passed"] is True
    alpha_w1 = next(batch for batch in recon["batches"] if batch["file_name"] == scenario.alpha_w1.name)
    assert alpha_w1["source_reread"] is True
    assert alpha_w1["record_row_count"] == 5
    record_entries = [entry for entry in alpha_w1["row_accounting"] if entry["kind"] == "record"]
    assert all(entry["disposition"].startswith("ledger_") for entry in record_entries)
    assert {entry["record_id"] for entry in record_entries} == {
        "ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004", "ALPHA-C-003", "ALPHA-E-005",
    }
    tail = next(entry for entry in alpha_w1["row_accounting"] if entry["kind"] == "tail_total")
    assert tail["disposition"] == "tail_total_excluded_from_records"
    assert tail["txn_lookalike_cells"][0]["value"] == "TXN-20261208-TAIL-0007"
    assert all(check["matches"] for check in alpha_w1["total_tie_checks"])

    alpha_v2 = next(batch for batch in recon["batches"] if batch["file_name"] == scenario.alpha_mon_v2.name)
    b_row = next(entry for entry in alpha_v2["row_accounting"] if entry.get("record_id") == "ALPHA-B-002")
    assert b_row["disposition"] == "ledger_correct"
    n_row = next(entry for entry in alpha_v2["row_accounting"] if entry.get("record_id") == "ALPHA-N-009")
    assert n_row["disposition"] == "ledger_add"


def test_unsigned_unknown_layout_full_like_workbook_is_rejected(tmp_path):
    path = tmp_path / "mystery.xls"
    write_xls(path, [("Sheet1", [
        ["报告类型：全量"],
        ["记录号", "服务日", "金额"],
        ["X-1", "2026-12-07", 10],
        ["尾部总计", "", 10],
    ])])
    with Pipeline(tmp_path / "state") as pipe:
        outcome = pipe.process_file(path)
        assert outcome.status == "rejected"
        reasons = [code for rejection in outcome.rejections if rejection.level == "batch"
                   for code in rejection.reason_codes]
        assert "missing_signature" in reasons
        assert reasons  # and at least one coverage/proof defect
        batches = pipe.store.list_batches()
        assert len(batches) == 1
        assert batches[0]["fingerprint"] == sha256_file(path)
        assert pipe.store.conn.execute("SELECT COUNT(*) AS n FROM editions").fetchone()["n"] == 0


# ---------------------------------------------------------------------------
# CLI entry points
# ---------------------------------------------------------------------------

def test_cli_demo_command_runs_and_writes_evidence(tmp_path):
    workdir = tmp_path / "cli-demo"
    result = subprocess.run(
        [sys.executable, "-m", "weekly_close", "demo", "--workdir", str(workdir)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads((workdir / "demo-evidence.json").read_text(encoding="utf-8"))
    assert evidence["all_checks_passed"] is True
    assert (workdir / "out" / "outgoing.md").exists()
    outgoing = (workdir / "out" / "outgoing.md").read_text(encoding="utf-8")
    for section in ("一、真实新增", "二、更正", "三、撤销", "四、拒绝范围", "五、重复上传"):
        assert section in outgoing
    assert "ALPHA-C-003" in outgoing


def test_cli_run_status_reconcile_commands(tmp_path):
    workspace = build_canonical_workspace(tmp_path / "ws")
    write_order_manifest(workspace.inbox)
    state = tmp_path / "state"
    out = tmp_path / "out"

    run = subprocess.run(
        [sys.executable, "-m", "weekly_close", "run", "--inbox", str(workspace.inbox),
         "--state", str(state), "--out", str(out)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    summary = json.loads(run.stdout[run.stdout.index("{"): run.stdout.rindex("}") + 1])
    assert summary["batches_accepted"] == 5
    assert summary["batches_rejected"] == 1
    assert summary["cancellations"] == 1
    assert (out / "outgoing.md").exists()
    assert (out / "reconciliation.md").exists()

    status = subprocess.run(
        [sys.executable, "-m", "weekly_close", "status", "--state", str(state), "--json"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert status.returncode == 0, status.stderr
    views = json.loads(status.stdout)
    alpha_monday = next(view for view in views if view["supplier"] == "ALPHA"
                        and view["service_day"] == MON)
    assert alpha_monday["edition_label"] == "v2"
    alpha_tuesday = next(view for view in views if view["supplier"] == "ALPHA"
                         and view["service_day"] == TUE)
    assert any(record["record_id"] == "ALPHA-C-003" for record in alpha_tuesday["records"])

    reconcile = subprocess.run(
        [sys.executable, "-m", "weekly_close", "reconcile", "--state", str(state),
         "--out", str(tmp_path / "recon")],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert reconcile.returncode == 0, reconcile.stdout + reconcile.stderr
    recon = json.loads((tmp_path / "recon" / "reconciliation.json").read_text(encoding="utf-8"))
    assert recon["all_checks_passed"] is True
