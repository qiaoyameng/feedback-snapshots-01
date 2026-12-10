"""Tests for the GSB1109-PERSONAL-63014 claims migration scenario.

These tests exercise the exact business rules from the migration brief:

* 10.00 yuan across three equal-weight details splits 3.34/3.33/3.33 with the
  residual cent on the earliest source detail;
* a mirrored sheet with matching row numbers/item names and one empty amount
  cell stays pending;
* weekly re-collection and amount-sorted export preserve tail attribution and
  full source provenance;
* duplicate incoming files in one period count once;
* a formal all-zero-weight approval suspends one group in the latest ledger
  while other groups remain publishable;
* cross-month corrections book to the designated original period and the
  historical snapshot keeps the original allocation.
"""

from __future__ import annotations

import json
import zipfile
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from claims_ledger import (
    Ledger,
    allocate_cents,
    allocate_yuan,
    extract_workbook,
    format_yuan,
    run_demo,
    to_cents,
)
from claims_ledger.allocate import ZeroWeightGroupError
from claims_ledger.models import ZeroWeightApproval
from claims_ledger.reports import export_rows, sort_postings_by_amount
from claims_ledger.tables import parse_corrections

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "claims_ledger" / "fixtures"
FIRST_XLS = FIXTURES / "claims_202611_first.xls"
RECOLLECT_XLS = FIXTURES / "claims_202611_recollect.xls"
CORRECTION_XLS = FIXTURES / "correction_202612.xls"
APPROVAL_JSON = FIXTURES / "approval_G3_zero_weights.json"


def test_money_conversion_exact():
    assert to_cents(10.0) == 1000
    assert to_cents("10.00") == 1000
    assert to_cents(Decimal("3.34")) == 334
    assert format_yuan(334) == "3.34"
    assert format_yuan(-105) == "-1.05"


def test_headline_ten_yuan_three_equal_weights():
    allocation = allocate_cents(1000, [1, 1, 1])
    assert allocation.amounts_cents == (334, 333, 333)
    assert allocation.sum_cents == 1000
    assert allocation.tail_indices == (0,)
    assert allocation.tail_index == 0
    assert allocate_yuan("10.00", [1, 1, 1]) == ["3.34", "3.33", "3.33"]


def test_weighted_split_two_to_one_balances():
    allocation = allocate_cents(600, [2, 1])
    assert allocation.amounts_cents == (400, 200)
    assert allocation.tail_indices == ()
    assert allocation.sum_cents == 600


def test_two_remainder_cents_go_to_earliest_lines():
    allocation = allocate_cents(500, [1, 1, 1])
    assert allocation.amounts_cents == (167, 167, 166)
    assert allocation.tail_indices == (0, 1)
    assert allocation.sum_cents == 500


@pytest.mark.parametrize("total,weights", [
    (1, [1, 1, 1]),
    (100, [3, 1, 4, 1, 5, 9]),
    (999, [7, 11, 13]),
    (12345, [1, 2, 3, 5, 8]),
])
def test_allocation_always_balances_and_non_negative(total, weights):
    allocation = allocate_cents(total, weights)
    assert sum(allocation.amounts_cents) == total
    assert all(amount >= 0 for amount in allocation.amounts_cents)
    assert len(allocation.amounts_cents) == len(weights)


def test_zero_weights_raise_suspension_signal():
    with pytest.raises(ZeroWeightGroupError):
        allocate_cents(1000, [0, 0])


def test_fixture_workbook_structure_and_headline_provenance():
    extraction = extract_workbook(FIRST_XLS, default_period="2026-11")
    assert extraction.file_name == FIRST_XLS.name
    assert [sheet.sheet_name for sheet in extraction.sheets] == ["理赔明细", "同名对照"]

    main_sheet = extraction.sheet("理赔明细")
    g1 = main_sheet.group("G1")
    assert g1 is not None
    assert g1.amount_cents == 1000
    assert g1.anchor.coordinate == "E2"
    assert g1.anchor.source_ref == "claims_202611_first.xls!理赔明细!E2"
    assert [detail.line_no for detail in g1.details] == ["101", "102", "103"]
    assert [detail.row for detail in g1.details] == [2, 3, 4]
    assert all(detail.weight == 1 for detail in g1.details)
    assert [detail.item for detail in g1.details] == ["意外医疗分摊款"] * 3


def test_mirror_sheet_has_one_empty_amount_held_pending():
    extraction = extract_workbook(FIRST_XLS)
    mirror = extraction.sheet("同名对照")
    assert len(mirror.pending) == 1
    pending = mirror.pending[0]
    assert pending.sheet == "同名对照"
    assert pending.cell == "E9"
    assert pending.row == 9
    assert pending.line_no == "401"
    assert pending.item == "门诊药品组乙"
    assert pending.to_row()["original_amount_yuan"] == ""
    assert "空" in pending.reason

    g4_mirror = mirror.group("G4")
    assert g4_mirror.is_missing_amount
    assert g4_mirror.amount_cents is None

    main = extraction.sheet("理赔明细")
    assert main.group("G4").amount_cents == 500


def test_recollect_file_is_byte_identical():
    assert FIRST_XLS.read_bytes() == RECOLLECT_XLS.read_bytes()


def test_correction_fixture_names_original_period():
    corrections = parse_corrections(CORRECTION_XLS)
    assert len(corrections) == 1
    correction = corrections[0]
    assert correction["correction_id"] == "CORR-202612-01"
    assert correction["target_period"] == "2026-11"
    assert correction["amount_cents"] == 100
    assert correction["group_id"] == "G2"
    assert correction["line_no"] == "201"


def test_end_to_end_demo_and_all_checks(tmp_path):
    result = run_demo(out_dir=tmp_path / "output")
    assert all(result.checks.values()), result.checks
    summary = result.summary

    headline = summary["headline_10_yuan_three_equal_details"]
    assert headline["allocated_yuan"] == ["3.34", "3.33", "3.33"]
    assert headline["tail_cent_line_no"] == "101"
    assert headline["tail_cent_detail_cell"] == "C2"
    assert headline["tail_cent_still_attributed_after_amount_sort"] is True
    assert headline["sorted_export_rank_of_tail_line"] == 2

    pending = summary["mirror_sheet_pending"]
    assert len(pending) == 1
    assert pending[0]["source_sheet"] == "同名对照"
    assert pending[0]["original_amount_cell"] == "E9"
    assert pending[0]["status"] == "待确认"

    inbox = summary["duplicate_inbox"]
    assert inbox["receipt_count"] == 3
    assert inbox["unique_files_counted_once"] == 1
    assert inbox["duplicate_receipt_count"] == 2

    assert summary["recollection_reconciles"] is True
    assert summary["sorted_export"]["order_is_amount_desc"] is True

    lifecycle = summary["publish_lifecycle"]
    assert lifecycle["v1_total_yuan"] == "25.00"
    assert lifecycle["latest_group_statuses"] == {
        "G1": "published",
        "G2": "published",
        "G3": "suspended",
        "G4": "published",
    }
    assert lifecycle["publishable_groups_after_approval"] == ["G1", "G2", "G4"]
    assert lifecycle["explicit_G3_publish_blocked"] is True
    assert lifecycle["v2_total_yuan"] == "19.00"

    history = summary["historical_ledger_immutable"]
    assert history["G1_allocation_yuan"] == ["3.34", "3.33", "3.33"]
    assert history["G3_original_allocation_yuan"] == ["4.00", "2.00"]
    assert history["v1_total_yuan"] == "25.00"

    correction = summary["cross_month_correction"]
    assert correction["designated_original_period"] == "2026-11"
    assert correction["correction_yuan"] == "1.00"
    assert correction["adjusted_original_period_total_yuan"] == "26.00"
    assert correction["historical_snapshot_unchanged"] is True

    for artifact in ["核对页.xlsx", "按金额排序导出.xlsx", "summary.json",
                     "核对页_已确认小计.csv", "核对页_待核原金额.csv",
                     "按金额排序导出.csv", "历史账_v1原分摊.csv", "跨月更正.csv",
                     "来件登记.csv", "最新账_组状态.csv"]:
        assert (tmp_path / "output" / artifact).exists(), artifact


def test_sorted_export_keeps_provenance_and_tail_owner(tmp_path):
    result = run_demo(out_dir=tmp_path / "output")
    postings = result.recollect_postings
    ordered = sort_postings_by_amount(postings)
    amounts = [p.amount_cents for p in ordered]
    assert amounts == sorted(amounts, reverse=True)

    tail = next(p for p in ordered if p.group_id == "G1" and p.is_tail_cent)
    assert tail.line_no == "101"
    assert tail.amount_cents == 334
    assert tail.source_sheet == "理赔明细"
    assert tail.original_amount_cell == "E2"
    assert tail.original_amount_ref.endswith("claims_202611_recollect.xls!理赔明细!E2")
    assert tail.detail_position == "理赔明细!C2"

    rows = export_rows(postings)
    tail_row = next(row for row in rows if row["line_no"] == "101" and row["group_id"] == "G1")
    assert tail_row["tail_cent_owner"] == "是"
    assert tail_row["original_amount_cell"] == "E2"
    assert tail_row["detail_cell"] == "C2"


def test_ledger_snapshot_is_immutable_after_approval(tmp_path):
    result = run_demo(out_dir=tmp_path / "output")
    ledger: Ledger = result.ledger
    v1 = ledger.original_snapshot("2026-11")

    g3_snapshot = [(p.line_no, p.amount_cents) for p in v1.group_postings("G3")]
    assert g3_snapshot == [("301", 400), ("302", 200)]

    state = ledger.groups["G3"]
    assert state.status == "suspended"
    assert state.postings == []
    assert [(p.line_no, p.amount_cents) for p in state.last_postings] == [
        ("301", 400),
        ("302", 200),
    ]
    assert state.suspension_reason
    assert any(event.kind == "zero_weight_approval" for event in state.events)

    g1_snapshot = [(p.line_no, p.amount_cents) for p in v1.group_postings("G1")]
    assert g1_snapshot == [("101", 334), ("102", 333), ("103", 333)]


def test_zero_weight_approval_api_on_fresh_ledger():
    ledger = Ledger("2026-11")
    extraction = extract_workbook(FIRST_XLS, default_period="2026-11")
    ledger.apply_workbook_extraction(
        extraction, source_sheet="理赔明细", at="2026-12-04T09:30:00"
    )
    v1 = ledger.publish(1, "2026-12-04T11:00:00", "first publication")
    assert v1.snapshot is not None and v1.snapshot.total_cents() == 2500

    approval = ZeroWeightApproval.from_dict(
        json.loads(APPROVAL_JSON.read_text(encoding="utf-8"))
    )
    assert approval.new_weights == (0.0, 0.0)
    state = ledger.apply_zero_weight_approval(approval)
    assert state.status == "suspended"
    assert ledger.publishable_group_ids() == ["G1", "G2", "G4"]

    blocked = ledger.publish(2, "2026-12-10T16:00:00", "try G3", group_ids=["G3"])
    assert blocked.snapshot is None
    assert blocked.blocked_group_ids == ["G3"]

    v2 = ledger.publish(
        2,
        "2026-12-10T16:30:00",
        "latest publication",
        group_ids=ledger.publishable_group_ids(),
    )
    assert v2.snapshot is not None and v2.snapshot.total_cents() == 1900
    assert ledger.original_snapshot("2026-11").total_cents() == 2500


def test_generated_xlsx_is_valid_ooxml(tmp_path):
    result = run_demo(out_dir=tmp_path / "output")
    xlsx_path = tmp_path / "output" / "核对页.xlsx"
    with zipfile.ZipFile(xlsx_path) as archive:
        assert "[Content_Types].xml" in archive.namelist()
        with archive.open("xl/workbook.xml") as handle:
            root = ET.parse(handle).getroot()
        namespace = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        sheet_names = [sheet.attrib["name"] for sheet in root.findall(".//main:sheet", namespace)]
        assert "已确认小计" in sheet_names
        assert "待核原金额" in sheet_names
        assert "按金额排序导出" in sheet_names

        with archive.open("xl/worksheets/sheet1.xml") as handle:
            ET.parse(handle)


def test_csv_reports_utf8_bom_and_content(tmp_path):
    result = run_demo(out_dir=tmp_path / "output")
    pending_csv = (tmp_path / "output" / "核对页_待核原金额.csv").read_bytes()
    assert pending_csv.startswith(b"\xef\xbb\xbf")
    text = pending_csv.decode("utf-8-sig")
    assert "同名对照" in text and "E9" in text and "待确认" in text

    subtotal_csv = (tmp_path / "output" / "核对页_已确认小计.csv").read_text(encoding="utf-8-sig")
    assert "10.00" in subtotal_csv and "101" in subtotal_csv and "0.01" in subtotal_csv
    assert "平衡" in subtotal_csv

    history_csv = (tmp_path / "output" / "历史账_v1原分摊.csv").read_text(encoding="utf-8-sig")
    assert "3.34" in history_csv and "3.33" in history_csv and "4.00" in history_csv
