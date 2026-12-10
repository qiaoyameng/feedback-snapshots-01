"""Canonical GSB1109-PERSONAL-63014 scenario, executed end to end.

Timeline (all deterministic, no wall-clock dependence):

* 2026-12-04  first receipt of the legacy 2026-11 XLS; migration allocation
               and reconciliation; published ledger v1 (all groups).
* 2026-12-10  formal signed approval changing group G3's weights to all zero;
               latest ledger suspends G3, other groups stay publishable; v2.
* 2026-12-11  the same old file is re-collected one week later; the finance
               amount-sorted export is regenerated and every provenance chain
               is verified against the source; a repeated delivery is deduplicated.
* 2026-12-11  a cross-month correction arrives naming period 2026-11; it is
               booked against that original period while snapshot v1 keeps the
               original allocation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .ledger import Ledger, postings_for_group
from .models import ZeroWeightApproval
from .reports import write_all_reports
from .tables import extract_workbook, parse_corrections

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_FIXTURES_DIR = PACKAGE_DIR / "fixtures"
DEFAULT_OUTPUT_DIR = PACKAGE_DIR.parent / "claims_output"

FIRST_FILE = "claims_202611_first.xls"
RECOLLECT_FILE = "claims_202611_recollect.xls"
CORRECTION_FILE = "correction_202612.xls"
APPROVAL_FILE = "approval_G3_zero_weights.json"

PERIOD = "2026-11"
FIRST_AT = "2026-12-04T09:30:00"
V1_AT = "2026-12-04T11:00:00"
APPROVAL_AT = "2026-12-10T15:20:00"
RECOLLECT_AT = "2026-12-11T09:05:00"
DUP_AT = "2026-12-11T09:40:00"
CORRECTION_AT = "2026-12-11T16:00:00"
V2_AT = "2026-12-11T16:30:00"

FIRST_RECEIPT_ID = "RCV-20261204-01"
RECOLLECT_RECEIPT_ID = "RCV-20261211-01"
DUPLICATE_RECEIPT_ID = "RCV-20261211-02"


@dataclass
class DemoResult:
    ledger: Ledger
    out_dir: Path
    output_paths: dict[str, Path]
    summary: dict[str, Any]
    recollect_postings: list = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)


def _posting_signature(posting) -> tuple:
    """Coordinate-level identity used to reconcile two receipts of one file.

    The incoming file name intentionally differs between the first receipt and
    the weekly re-collection (the copy keeps its own file identity); the
    source worksheet, original amount cell and detail positions must match.
    """
    return (
        posting.group_id,
        posting.line_no,
        posting.amount_cents,
        bool(posting.is_tail_cent),
        posting.source_sheet,
        posting.original_amount_cell,
        posting.detail_position,
    )


def _build_summary(
    ledger: Ledger,
    *,
    recollect_postings: list,
    recollect_matches: bool,
    v2_result,
    blocked_result,
) -> dict[str, Any]:
    v1 = ledger.original_snapshot(PERIOD)
    g1_state = ledger.groups["G1"]
    g1_v1 = v1.group_postings("G1")
    g3_v1 = v1.group_postings("G3")
    g4_v1 = v1.group_postings("G4")
    g1_tail = next(p for p in g1_v1 if p.is_tail_cent)
    sorted_export = sorted(
        recollect_postings, key=lambda p: (-p.amount_cents, p.source_seq)
    )
    tail_in_sorted = next(p for p in sorted_export if p.group_id == "G1" and p.is_tail_cent)
    correction_total = ledger.period_correction_total_cents(PERIOD)

    return {
        "task_id": "GSB1109-PERSONAL-63014",
        "claims_period": PERIOD,
        "headline_10_yuan_three_equal_details": {
            "description": "10.00 元跨三条等权明细，一分尾差归源表最靠前明细",
            "group_id": "G1",
            "source_file": FIRST_FILE,
            "source_sheet": "理赔明细",
            "original_amount_cell": "E2",
            "original_amount_ref": g1_state.source.anchor.source_ref,
            "total_yuan": "10.00",
            "weights": [1, 1, 1],
            "allocated_yuan": [p.amount_yuan for p in g1_v1],
            "allocated_cents": [p.amount_cents for p in g1_v1],
            "sum_yuan": "10.00",
            "balanced": sum(p.amount_cents for p in g1_v1) == 1000,
            "tail_cent_line_no": g1_tail.line_no,
            "tail_cent_excel_row": g1_tail.detail_cell.row if g1_tail.detail_cell else None,
            "tail_cent_detail_cell": g1_tail.detail_cell.coordinate if g1_tail.detail_cell else None,
            "tail_cent_detail_position": g1_tail.detail_position,
            "tail_cent_still_attributed_after_amount_sort": (
                tail_in_sorted.line_no == "101"
                and tail_in_sorted.source_sheet == g1_state.source.sheet
                and tail_in_sorted.original_amount_cell == g1_state.source.anchor.coordinate
            ),
            "sorted_export_rank_of_tail_line": sorted_export.index(tail_in_sorted) + 1,
        },
        "mirror_sheet_pending": [
            {
                "source_file": item.file_name,
                "source_sheet": item.sheet,
                "original_amount_cell": item.cell,
                "excel_row": item.row,
                "line_no": item.line_no,
                "item": item.item,
                "original_amount_yuan": None,
                "status": "待确认",
                "reason": item.reason,
                "source_reference": item.source_ref,
            }
            for item in ledger.pending
        ],
        "duplicate_inbox": {
            "period": PERIOD,
            "receipt_count": len(ledger.registry.receipts),
            "unique_files_counted_once": ledger.registry.unique_count,
            "duplicate_receipt_count": len(ledger.registry.duplicates()),
            "receipts": [
                {
                    "receipt_id": r.receipt_id,
                    "file_name": r.file_name,
                    "received_at": r.received_at,
                    "duplicate_of": r.duplicate_of,
                }
                for r in ledger.registry.receipts
            ],
        },
        "recollection_reconciles": recollect_matches,
        "sorted_export": {
            "row_count": len(sorted_export),
            "order_is_amount_desc": all(
                sorted_export[i].amount_cents >= sorted_export[i + 1].amount_cents
                for i in range(len(sorted_export) - 1)
            ),
            "top_rows": [
                {
                    "group_id": p.group_id,
                    "line_no": p.line_no,
                    "amount_yuan": p.amount_yuan,
                    "tail_cent_owner": p.is_tail_cent,
                    "source_sheet": p.source_sheet,
                    "original_amount_cell": p.original_amount_cell,
                    "detail_position": p.detail_position,
                }
                for p in sorted_export[:6]
            ],
        },
        "publish_lifecycle": {
            "v1_published_at": V1_AT,
            "v1_group_ids": list(ledger.groups.keys()),
            "v1_total_yuan": f"{v1.total_cents() // 100}.{v1.total_cents() % 100:02d}",
            "approval_id": "APPR-202612-007",
            "approval_received_at": APPROVAL_AT,
            "zero_weight_group": "G3",
            "latest_group_statuses": {
                gid: state.status for gid, state in ledger.groups.items()
            },
            "suspension_reason_G3": ledger.groups["G3"].suspension_reason,
            "publishable_groups_after_approval": ledger.publishable_group_ids(),
            "v2_published_group_ids": v2_result.published_group_ids,
            "v2_blocked_group_ids": v2_result.blocked_group_ids,
            "explicit_G3_publish_blocked": blocked_result.blocked_group_ids == ["G3"]
            and blocked_result.snapshot is None,
            "v2_total_yuan": (
                f"{v2_result.snapshot.total_cents() // 100}."
                f"{v2_result.snapshot.total_cents() % 100:02d}"
                if v2_result.snapshot
                else None
            ),
        },
        "historical_ledger_immutable": {
            "snapshot_version": v1.version,
            "G1_allocation_yuan": [p.amount_yuan for p in g1_v1],
            "G2_allocation_yuan": [
                p.amount_yuan for p in v1.group_postings("G2")
            ],
            "G3_original_allocation_yuan": [p.amount_yuan for p in g3_v1],
            "G4_original_allocation_yuan": [p.amount_yuan for p in g4_v1],
            "v1_total_yuan": f"{v1.total_cents() // 100}.{v1.total_cents() % 100:02d}",
            "G3_still_original_after_suspension": [p.amount_cents for p in g3_v1] == [400, 200],
            "G1_still_original_after_events": [p.amount_cents for p in g1_v1] == [334, 333, 333],
        },
        "cross_month_correction": {
            "correction_id": "CORR-202612-01",
            "received_month": "2026-12",
            "designated_original_period": PERIOD,
            "correction_yuan": f"{correction_total // 100}.{correction_total % 100:02d}",
            "historical_original_total_yuan": f"{ledger.period_original_total_cents(PERIOD) // 100}.{ledger.period_original_total_cents(PERIOD) % 100:02d}",
            "corrections_total_yuan": f"{correction_total // 100}.{correction_total % 100:02d}",
            "adjusted_original_period_total_yuan": f"{ledger.period_adjusted_total_cents(PERIOD) // 100}.{ledger.period_adjusted_total_cents(PERIOD) % 100:02d}",
            "historical_snapshot_unchanged": v1.total_cents() == 2500,
        },
    }


def run_demo(
    out_dir: str | Path | None = None,
    fixtures_dir: str | Path | None = None,
) -> DemoResult:
    fixtures = Path(fixtures_dir) if fixtures_dir else DEFAULT_FIXTURES_DIR
    output = Path(out_dir) if out_dir else DEFAULT_OUTPUT_DIR
    output.mkdir(parents=True, exist_ok=True)

    first_path = fixtures / FIRST_FILE
    recollect_path = fixtures / RECOLLECT_FILE
    correction_path = fixtures / CORRECTION_FILE
    approval_path = fixtures / APPROVAL_FILE
    for required in (first_path, recollect_path, correction_path, approval_path):
        if not required.exists():
            raise FileNotFoundError(
                f"missing scenario fixture {required}; run "
                "`.venv/bin/python scripts/build_claim_fixtures.py` first"
            )

    ledger = Ledger(PERIOD)

    first_extraction = extract_workbook(first_path, default_period=PERIOD)
    first_receipt = ledger.register_receipt(
        receipt_id=FIRST_RECEIPT_ID, path=str(first_path), received_at=FIRST_AT
    )
    ledger.apply_workbook_extraction(
        first_extraction, source_sheet="理赔明细", at=FIRST_AT
    )

    v1_result = ledger.publish(
        version=1,
        created_at=V1_AT,
        note="迁移首批 2026-11 旧 XLS 完成核对，全部已确认分组首次发布",
    )

    approval_data = json.loads(approval_path.read_text(encoding="utf-8"))
    approval = ZeroWeightApproval.from_dict(approval_data)
    ledger.apply_zero_weight_approval(approval, at=APPROVAL_AT)

    recollect_extraction = extract_workbook(recollect_path, default_period=PERIOD)
    recollect_receipt = ledger.register_receipt(
        receipt_id=RECOLLECT_RECEIPT_ID, path=str(recollect_path), received_at=RECOLLECT_AT
    )
    recollect_postings: list = []
    for group in recollect_extraction.sheet("理赔明细").groups:
        recollect_postings.extend(postings_for_group(group, version=1))

    v1_postings = list(v1_result.snapshot.postings)
    recollect_matches = [
        _posting_signature(p) for p in recollect_postings
    ] == [_posting_signature(p) for p in v1_postings]

    duplicate_receipt = ledger.register_receipt(
        receipt_id=DUPLICATE_RECEIPT_ID, path=str(recollect_path), received_at=DUP_AT
    )

    for correction in parse_corrections(correction_path):
        ledger.add_correction(
            correction_id=correction["correction_id"],
            received_at=CORRECTION_AT,
            target_period=correction["target_period"],
            group_id=correction["group_id"],
            line_no=correction["line_no"],
            item=correction["item"],
            amount_cents=correction["amount_cents"],
            reason=correction["reason"],
        )

    v2_result = ledger.publish(
        version=2,
        created_at=V2_AT,
        note="全零权重签批后最新账发布：G3 挂起，其余分组正常发布",
        group_ids=ledger.publishable_group_ids(),
    )
    blocked_result = ledger.publish(
        version=99,
        created_at=V2_AT,
        note="尝试发布已挂起的 G3，应被阻止",
        group_ids=["G3"],
    )

    summary = _build_summary(
        ledger,
        recollect_postings=recollect_postings,
        recollect_matches=recollect_matches,
        v2_result=v2_result,
        blocked_result=blocked_result,
    )
    summary["artifacts"] = []

    output_paths = write_all_reports(
        ledger,
        output,
        export_postings=recollect_postings,
        summary=summary,
    )
    summary["artifacts"] = sorted(path.name for path in output_paths.values())
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    checks = {
        "headline_balanced": summary["headline_10_yuan_three_equal_details"]["balanced"],
        "headline_tail_to_earliest": summary["headline_10_yuan_three_equal_details"][
            "tail_cent_line_no"
        ]
        == "101",
        "exactly_one_pending": len(ledger.pending) == 1
        and ledger.pending[0].cell == "E9"
        and ledger.pending[0].sheet == "同名对照",
        "dedup_counts_once": ledger.registry.unique_count == 1
        and len(ledger.registry.receipts) == 3,
        "recollect_matches": recollect_matches
        and recollect_receipt.is_duplicate
        and duplicate_receipt.is_duplicate,
        "g3_suspended": ledger.groups["G3"].status == "suspended",
        "others_publishable": ledger.publishable_group_ids() == ["G1", "G2", "G4"],
        "v1_immutable": ledger.original_snapshot(PERIOD).total_cents() == 2500,
        "correction_attributed": ledger.period_adjusted_total_cents(PERIOD) == 2600,
        "sorted_export_desc": summary["sorted_export"]["order_is_amount_desc"],
    }
    summary["checks"] = checks

    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return DemoResult(
        ledger=ledger,
        out_dir=output,
        output_paths=output_paths,
        summary=summary,
        recollect_postings=recollect_postings,
        checks=checks,
    )
