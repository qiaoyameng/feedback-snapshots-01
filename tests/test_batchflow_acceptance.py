"""Acceptance tests for the auditable batch delivery capability.

These tests encode the scenario in the task statement: dozens of interleaved
pages, a three-page resident ceiling, out-of-order batch delivery, checkpoint
crashes with in-doubt receipts, recovery without duplicate deliveries or
lost unsent batches, resend handling, and the preserved legacy XLS intake.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import xlrd
from xlrd.batchflow import (
    BatchFlow,
    CrashSimulated,
    FileReceiver,
    load_manifest,
    page_key,
)
from xlrd.batchflow.model import read_json, read_jsonl

from tests.batchflow_support import (
    build_crash_mix_scenario,
    build_interleaved_scenario,
    write_biff4_xls,
    write_manifest,
    write_page_file,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_RAGGED = REPO_ROOT / "tests" / "samples" / "ragged.xls"


# ---------------------------------------------------------------------------
# Manifest / identity unit behavior
# ---------------------------------------------------------------------------

def test_page_key_normalizes_original_numbers_and_labels():
    assert page_key(7) == "7"
    assert page_key("07") == "7"
    assert page_key("7.0") == "7"
    assert page_key("工作页07") == "7"
    assert page_key("Page 12") == "12"
    assert page_key("P-03") == "3"
    assert page_key("A1") == "a1"


def test_manifest_accepts_chinese_keys_and_csv(tmp_path):
    manifest_json = tmp_path / "manifest.json"
    manifest_json.write_text(json.dumps({
        "batches": [
            {"批号": "B-CN-1", "工作页原号": [1, "02", "工作页3"], "重送标识": "是"},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    manifest = load_manifest(manifest_json)
    spec = manifest.get("B-CN-1")
    assert spec is not None
    assert spec.page_keys == ["1", "2", "3"]
    assert spec.resend is True
    assert manifest.page_to_batches["2"] == ["B-CN-1"]

    csv_path = tmp_path / "batches.csv"
    csv_path.write_text(
        "batch_id,page_numbers,resend\n"
        "B-CSV-1,10;11;12,true\n"
        "B-CSV-2,20|21,0\n",
        encoding="utf-8",
    )
    csv_manifest = load_manifest(csv_path)
    assert csv_manifest.get("B-CSV-1").page_keys == ["10", "11", "12"]
    assert csv_manifest.get("B-CSV-1").resend is True
    assert csv_manifest.get("B-CSV-2").resend is False


def test_identity_resolution_ignores_default_sheet_name():
    from xlrd.batchflow.pages import resolve_identity

    raw, key, source = resolve_identity(
        filename="normal_order.xls",
        sheet_names=["Sheet 1"],
        marker_pairs=[("ORDER_ID", "WO-1"), ("ITEM", "WIDGET")],
    )
    assert key == "" and source == "unresolved"

    raw, key, source = resolve_identity(
        filename="work_page_07.xls", sheet_names=["Sheet 1"],
        marker_pairs=[("PAGE_NO", 7)],
    )
    assert (raw, key, source) == (7, "7", "filename")

    raw, key, source = resolve_identity(
        filename="transmission_alpha.xls", sheet_names=["Sheet 1"],
        marker_pairs=[("WORK_PAGE_NO", 9)],
    )
    assert (raw, key, source) == (9, "9", "marker-cell")

    raw, key, source = resolve_identity(
        filename="named.xls", sheet_names=["页04"], marker_pairs=[]
    )
    assert (key, source) == ("4", "sheet-name")


def test_fixture_files_are_real_xls_readable_by_xlrd(tmp_path):
    path = write_page_file(tmp_path, 13)
    book = xlrd.open_workbook(str(path), logfile=open(os.devnull, "w"))
    assert book.biff_version == 40
    sheet = book.sheet_by_index(0)
    assert sheet.cell_value(0, 1) == 13.0
    assert sheet.cell_value(2, 1) == "interleaved-page-13-payload"
    book.release_resources()


# ---------------------------------------------------------------------------
# The headline scenario: dozens of interleaved pages, bounded residents,
# early out-of-order delivery, full auditability against real artifacts.
# ---------------------------------------------------------------------------

def test_dozens_interleaved_pages_bound_residents_and_deliver_early(tmp_path):
    scenario = build_interleaved_scenario(tmp_path)
    inbox = scenario["inbox"]
    workdir = scenario["workdir"]
    receiver_dir = scenario["receiver"]
    batches = scenario["batches"]
    order = scenario["arrival_order"]

    flow = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir,
                     resident_limit=3)

    resident_samples: list[int] = []
    delivery_milestones: list[tuple[int, list[str]]] = []
    waiting_snapshots_with_delivery = 0

    for position, page_no in enumerate(order, start=1):
        result = flow.ingest_file(inbox / ("work_page_%02d.xls" % page_no))
        assert result.kind == "batch-page"
        resident_samples.append(flow.pages.resident_count)
        if result.delivered:
            delivery_milestones.append((position, list(result.delivered)))
        delivered_ids = set(flow.deliveries)
        incomplete = [
            bid for bid in flow._known_batch_ids()
            if not flow.coverage(bid)["complete"]
        ]
        if delivered_ids and incomplete:
            waiting_snapshots_with_delivery += 1
        assert flow.pages.resident_count <= 3

    # At least one complete batch was handed downstream before the last page
    # of the whole transmission arrived, and overlap moments existed.
    assert delivery_milestones, "no batch was delivered"
    assert any(position < len(order) for position, _ in delivery_milestones)
    assert waiting_snapshots_with_delivery > 0

    flow.pump()
    recovery = flow.recover()
    assert recovery.already_delivered == [spec["batch_id"] for spec in batches]

    audit = flow.audit()
    assert audit["ok"], audit["problems"]
    assert audit["counts"]["max_resident"] <= 3
    assert audit["counts"]["pages"] == PAGE_COUNT
    assert audit["counts"]["deliveries"] == len(batches)
    intake_ledger = read_jsonl(flow.pages_dir / "intake_receipts.jsonl")
    assert len(intake_ledger) == PAGE_COUNT
    assert all(record["receipt_type"] == "collection-intake" for record in intake_ledger)

    # Resource records prove the three-page resident ceiling held throughout.
    assert max(resident_samples) <= 3
    assert flow.resources.max_resident_observed() <= 3
    resource_records = read_jsonl(flow.logs_dir / "resources.jsonl")
    assert resource_records
    assert max(int(record["resident"]) for record in resource_records) <= 3
    resource_report = read_json(workdir / "resource_report.json")
    assert resource_report["peak_resident"] <= 3
    assert resource_report["resident_limit"] == 3

    # Every batch delivered exactly once with a persistent station receipt.
    delivery_list = read_json(workdir / "delivery_manifest.json")["deliveries"]
    assert len(delivery_list) == len(batches) == 7
    listed_ids = [entry["batch_id"] for entry in delivery_list]
    assert len(set(listed_ids)) == len(listed_ids)
    for spec in batches:
        bid = spec["batch_id"]
        receipt = flow.receiver.query(bid)
        assert receipt is not None, "missing persistent receipt for %s" % bid
        entry = flow.deliveries[bid]
        assert entry["digest"] == receipt["digest"]
        assert entry["receipt"]["receipt_id"] == receipt["receipt_id"]
        assert flow.receiver.accept_count(bid) == 1

    # Real bundle products carry exactly the declared original pages in order
    # and the content matches the original XLS files byte-for-content.
    for spec in batches:
        bid = spec["batch_id"]
        bundle_path = flow._artifact_dir(bid) / "bundle.json"
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        assert [page["page_no"] for page in bundle["pages"]] == spec["pages"]
        for page_view in bundle["pages"]:
            original_number = page_view["page_no"]
            original_xls = inbox / ("work_page_%02d.xls" % original_number)
            book = xlrd.open_workbook(str(original_xls), logfile=open(os.devnull, "w"))
            sheet = book.sheet_by_index(0)
            expected_payload = sheet.cell_value(2, 1)
            book.release_resources()
            assert page_view["rows"][2][1] == expected_payload
            assert page_view["rows"][0][1] == float(original_number) or \
                page_view["rows"][0][1] == original_number
        origin_files = list((flow._artifact_dir(bid) / "origin").iterdir())
        assert len(origin_files) == len(spec["pages"])
        for origin_file in origin_files:
            assert origin_file.stat().st_size > 0

    # The original standalone XLS work order still used the legacy intake.
    legacy_result = flow.ingest_file(scenario["legacy_file"])
    assert legacy_result.kind == "legacy"
    assert legacy_result.legacy_order_id
    ledger = flow.legacy.ledger()
    assert any(item["source_name"] == "normal_single_order.xls" for item in ledger)
    legacy_record = read_json(
        flow.legacy.legacy_dir / ("%s.json" % legacy_result.legacy_order_id)
    )
    assert "ACME LEGACY" in json.dumps(legacy_record, ensure_ascii=False)

    # Audit trail and spilled artifacts are present for review.
    events = read_jsonl(flow.logs_dir / "events.jsonl")
    assert sum(1 for event in events if event["event"] == "page_received") == PAGE_COUNT
    assert sum(1 for event in events if event["event"] == "batch_delivered") == len(batches)
    assert flow.pages.spilled_count == PAGE_COUNT
    assert (flow.reports_dir / "delivery_list.md").exists()
    assert (flow.reports_dir / "status.json").exists()
    assert (flow.reports_dir / "coverage.json").exists()

    # A brand-new process against the same directories reconciles cleanly and
    # never re-sends accepted batches.
    restarted = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir,
                          resident_limit=3)
    second_recovery = restarted.recover()
    assert second_recovery.already_delivered == [spec["batch_id"] for spec in batches]
    assert restarted.audit()["ok"]
    for spec in batches:
        assert restarted.receiver.accept_count(spec["batch_id"]) == 1


PAGE_COUNT = 40


# ---------------------------------------------------------------------------
# Checkpoint crash mix: in-doubt with receipt, in-doubt without receipt,
# and a genuinely unsent complete batch — all reconciled without duplicates.
# ---------------------------------------------------------------------------

def test_recovery_reconciles_mixed_checkpoint_without_duplicates(tmp_path):
    scenario = build_crash_mix_scenario(tmp_path)
    inbox, workdir, receiver_dir = scenario["inbox"], scenario["workdir"], scenario["receiver"]

    def hook_accepted(point, context):
        if point == "after_receiver_accept" and context["batch_id"] == "B-DOUBT-ACCEPTED":
            raise CrashSimulated(point, context)

    flow_crash_accepted = BatchFlow(
        workdir, inbox=inbox, receiver_dir=receiver_dir, fault_hook=hook_accepted
    )
    with pytest.raises(CrashSimulated):
        flow_crash_accepted.ingest_file(inbox / "work_page_01.xls")
        flow_crash_accepted.ingest_file(inbox / "work_page_02.xls")

    assert (receiver_dir / "receipts" / "B-DOUBT-ACCEPTED.json").exists()
    checkpoint = read_json(workdir / "state" / "checkpoint.json")
    assert checkpoint["batches"]["B-DOUBT-ACCEPTED"]["state"] == "dispatching"
    if (workdir / "delivery_manifest.json").exists():
        listed = [e["batch_id"] for e in
                  read_json(workdir / "delivery_manifest.json")["deliveries"]]
        assert "B-DOUBT-ACCEPTED" not in listed
    assert FileReceiver(receiver_dir).accept_count("B-DOUBT-ACCEPTED") == 1

    def hook_lost(point, context):
        if point == "before_receiver_accept" and context["batch_id"] == "B-DOUBT-LOST":
            raise CrashSimulated(point, context)

    flow_crash_lost = BatchFlow(
        workdir, inbox=inbox, receiver_dir=receiver_dir, fault_hook=hook_lost
    )
    with pytest.raises(CrashSimulated):
        flow_crash_lost.ingest_file(inbox / "work_page_03.xls")
        flow_crash_lost.ingest_file(inbox / "work_page_04.xls")

    assert not (receiver_dir / "receipts" / "B-DOUBT-LOST.json").exists()
    checkpoint = read_json(workdir / "state" / "checkpoint.json")
    assert checkpoint["batches"]["B-DOUBT-LOST"]["state"] == "dispatching"
    assert FileReceiver(receiver_dir).accept_count("B-DOUBT-LOST") == 0

    # A third lifetime finishes page registration but never pumps delivery,
    # leaving a complete but genuinely unsent batch at the checkpoint.
    flow_unsent = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir,
                            auto_deliver=False)
    result_5 = flow_unsent.ingest_file(inbox / "work_page_05.xls")
    result_6 = flow_unsent.ingest_file(inbox / "work_page_06.xls")
    assert result_5.kind == "batch-page" and result_6.kind == "batch-page"
    assert result_6.delivered == []
    checkpoint = read_json(workdir / "state" / "checkpoint.json")
    assert checkpoint["batches"]["B-UNSENT"]["state"] == "complete"
    assert not (receiver_dir / "receipts" / "B-UNSENT.json").exists()

    # Restart and recover: query the persistent station receipts first.
    recovered = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir)
    report = recovered.recover()
    assert report.adopted == ["B-DOUBT-ACCEPTED"]
    assert report.resent == ["B-DOUBT-LOST"]
    assert report.delivered == ["B-UNSENT"]

    delivery_list = read_json(workdir / "delivery_manifest.json")["deliveries"]
    listed_ids = [entry["batch_id"] for entry in delivery_list]
    assert sorted(listed_ids) == [
        "B-DOUBT-ACCEPTED", "B-DOUBT-LOST", "B-UNSENT",
    ]
    assert len(listed_ids) == len(set(listed_ids)) == 3

    station = FileReceiver(receiver_dir)
    for batch_id in listed_ids:
        assert station.query(batch_id) is not None
    assert station.accept_count("B-DOUBT-ACCEPTED") == 1
    assert station.accept_count("B-DOUBT-LOST") == 1
    assert station.accept_count("B-UNSENT") == 1
    accepted_events = [r for r in station.history() if r.get("event") == "accepted"]
    assert len(accepted_events) == 3

    audit = recovered.audit()
    assert audit["ok"], audit["problems"]

    # Recovery is idempotent: another restart changes nothing and sends none.
    second_restart = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir)
    second_report = second_restart.recover()
    assert set(second_report.already_delivered) == {
        "B-DOUBT-ACCEPTED", "B-DOUBT-LOST", "B-UNSENT",
    }
    second_restart.pump()
    assert len(read_json(workdir / "delivery_manifest.json")["deliveries"]) == 3
    assert len([r for r in station.history() if r.get("event") == "accepted"]) == 3
    assert second_restart.audit()["ok"]


# ---------------------------------------------------------------------------
# Resend marker: revised page content is re-delivered but the delivery list
# keeps exactly one row per stable batch id.
# ---------------------------------------------------------------------------

def test_resend_flag_redelivers_revision_without_duplicate_list_row(tmp_path):
    inbox = tmp_path / "inbox"
    workdir = tmp_path / "work"
    receiver_dir = tmp_path / "receiver"
    inbox.mkdir()
    write_manifest(inbox, [{"batch_id": "B-RESEND", "pages": [1], "resend": True}])
    write_page_file(inbox, 1, rows=[["PAGE_NO", 1], ["PAGE_CONTENT", "version-one"]])

    flow = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir)
    first = flow.ingest_file(inbox / "work_page_01.xls")
    assert first.delivered == ["B-RESEND"]
    assert flow.deliveries["B-RESEND"]["attempts"] == 1

    revised = write_biff4_xls(inbox / "work_page_01_revised.xls", [
        ["PAGE_NO", 1], ["PAGE_CONTENT", "version-two-retransmission"],
    ])
    second = flow.ingest_file(revised)
    assert second.delivered == ["B-RESEND"]

    entry = flow.deliveries["B-RESEND"]
    assert entry["attempts"] == 2
    delivery_rows = read_json(workdir / "delivery_manifest.json")["deliveries"]
    assert len(delivery_rows) == 1
    assert delivery_rows[0]["batch_id"] == "B-RESEND"

    station = FileReceiver(receiver_dir)
    accepts = [r for r in station.history() if r.get("event") == "accepted"]
    assert len(accepts) == 2
    assert all(record["batch_id"] == "B-RESEND" for record in accepts)
    receipt = station.query("B-RESEND")
    assert receipt["digest"] == entry["digest"]
    assert "version-two-retransmission" in json.dumps(
        json.loads((flow._artifact_dir("B-RESEND") / "bundle.json").read_text())
    )
    assert flow.audit()["ok"]

    restarted = BatchFlow(workdir, inbox=inbox, receiver_dir=receiver_dir)
    report = restarted.recover()
    assert report.already_delivered == ["B-RESEND"]
    assert station.accept_count("B-RESEND") == 2
    assert restarted.audit()["ok"]


# ---------------------------------------------------------------------------
# The original XLS single-page intake path remains available and unchanged.
# ---------------------------------------------------------------------------

def test_normal_sample_xls_goes_through_original_xlrd_intake(tmp_path):
    flow = BatchFlow(tmp_path / "work", receiver_dir=tmp_path / "receiver")
    result = flow.ingest_file(SAMPLE_RAGGED)
    assert result.kind == "legacy"
    assert result.legacy_order_id

    direct_book = xlrd.open_workbook(str(SAMPLE_RAGGED), logfile=open(os.devnull, "w"))
    direct_sheet = direct_book.sheet_by_index(0)
    record = read_json(flow.legacy.legacy_dir / ("%s.json" % result.legacy_order_id))
    recorded_sheet = record["sheets"][0]
    assert recorded_sheet["nrows"] == direct_sheet.nrows
    assert recorded_sheet["ncols"] == direct_sheet.ncols
    assert recorded_sheet["rows"][0] == [
        direct_sheet.cell_value(0, col) for col in range(direct_sheet.row_len(0))
    ]
    direct_book.release_resources()

    from xlrd.batchflow.legacy import dump_xls_text

    dump = dump_xls_text(SAMPLE_RAGGED)
    assert "file:" in dump and "sheet:" in dump


# ---------------------------------------------------------------------------
# CLI end-to-end across real process restarts, including an injected crash.
# ---------------------------------------------------------------------------

def _run_cli(*args: str, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "xlrd.batchflow", *args],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120,
    )


def test_cli_collect_crash_then_recover_and_collect(tmp_path):
    scenario = build_crash_mix_scenario(tmp_path)
    # The crash-mix manifest has three two-page batches; the CLI scans sorted
    # files, so the first completed batch is B-DOUBT-ACCEPTED (pages 1,2).
    workdir = scenario["workdir"]
    inbox = scenario["inbox"]
    receiver_dir = scenario["receiver"]

    first_run = _run_cli(
        "collect", "--workdir", str(workdir), "--inbox", str(inbox),
        "--receiver", str(receiver_dir), "--max-resident", "3",
        "--inject-fault", "after-accept", "--json",
    )
    assert first_run.returncode == 75, first_run.stderr
    assert "after_receiver_accept" in first_run.stderr
    assert (receiver_dir / "receipts" / "B-DOUBT-ACCEPTED.json").exists()

    recovery_run = _run_cli(
        "recover", "--workdir", str(workdir), "--inbox", str(inbox),
        "--receiver", str(receiver_dir), "--json",
    )
    assert recovery_run.returncode == 0, recovery_run.stdout + recovery_run.stderr
    recovery_payload = json.loads(recovery_run.stdout)
    assert recovery_payload["recovery"]["adopted"] == ["B-DOUBT-ACCEPTED"]

    second_collect = _run_cli(
        "collect", "--workdir", str(workdir), "--inbox", str(inbox),
        "--receiver", str(receiver_dir), "--json",
    )
    assert second_collect.returncode == 0, second_collect.stdout + second_collect.stderr
    collect_payload = json.loads(second_collect.stdout)
    assert collect_payload["audit_ok"] is True
    assert sorted(item["batch_id"] for item in collect_payload["deliveries"]) == [
        "B-DOUBT-ACCEPTED", "B-DOUBT-LOST", "B-UNSENT",
    ]
    assert collect_payload["resources"]["peak_resident"] <= 3

    audit_run = _run_cli(
        "audit", "--workdir", str(workdir), "--receiver", str(receiver_dir), "--json"
    )
    assert audit_run.returncode == 0, audit_run.stdout + audit_run.stderr
    audit_payload = json.loads(audit_run.stdout)
    assert audit_payload["ok"] is True
    assert audit_payload["counts"]["max_resident"] <= 3
    assert audit_payload["counts"]["deliveries"] == 3

    receipt_run = _run_cli(
        "receipt", "--receiver", str(receiver_dir), "--batch", "B-UNSENT", "--json"
    )
    assert receipt_run.returncode == 0
    assert json.loads(receipt_run.stdout)["found"] is True

    status_run = _run_cli(
        "status", "--workdir", str(workdir), "--receiver", str(receiver_dir)
    )
    assert status_run.returncode == 0
    assert "B-DOUBT-ACCEPTED" in status_run.stdout
    assert "delivered" in status_run.stdout


def test_cli_legacy_dump_command():
    run = _run_cli("legacy", str(SAMPLE_RAGGED))
    assert run.returncode == 0, run.stderr
    assert "file:" in run.stdout and "== sheet:" in run.stdout


def test_compatibility_import_surface_and_run_alias(tmp_path):
    import importlib

    import xlrd.batchflow as canonical
    import xlrd.batch as batch_shim
    import xlrd.batch_delivery as delivery_shim
    import xlrd.batch_collector as collector_shim
    import xlrd.batch_pipeline as pipeline_shim

    assert batch_shim.BatchFlow is canonical.BatchFlow
    assert delivery_shim.BatchDeliveryService is canonical.BatchFlow
    assert collector_shim.BatchCollector is canonical.BatchFlow
    assert pipeline_shim.DeliveryManager is canonical.BatchFlow
    assert canonical.BatchCollection is canonical.BatchFlow
    assert canonical.ResourceMonitor is canonical.ResourceLedger
    assert callable(canonical.run_collection)
    assert callable(canonical.recover_workdir)

    root_module = importlib.import_module("batch_delivery")
    collector_module = importlib.import_module("batch_collector")
    top_package = importlib.import_module("batchflow")
    assert root_module.BatchFlow is canonical.BatchFlow
    assert collector_module.BatchCollector is canonical.BatchFlow
    assert top_package.BatchFlow is canonical.BatchFlow

    scenario = build_crash_mix_scenario(tmp_path / "alias")
    flow = canonical.BatchFlow(
        scenario["workdir"], inbox=scenario["inbox"], receiver_dir=scenario["receiver"]
    )
    results = flow.run()
    assert len(results) == 6
    assert len(flow.deliveries) == 3
    assert flow.audit()["ok"]
