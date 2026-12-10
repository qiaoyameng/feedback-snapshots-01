"""Render the reconciliation page, finance export and ledger reports."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Optional, Sequence

from .ledger import Ledger
from .models import LedgerSnapshot, Posting
from .money import format_yuan
from .xlsx_writer import write_xlsx


EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("理赔期间", "period"),
    ("组号", "group_id"),
    ("明细行号", "line_no"),
    ("项目", "item"),
    ("落账金额(元)", "amount_yuan"),
    ("落账金额(分)", "amount_cents"),
    ("权重", "weight"),
    ("尾差一分钱归属", "tail_cent_owner"),
    ("多得尾差(分)", "extra_cents"),
    ("来源文件", "source_file"),
    ("来源工作页", "source_sheet"),
    ("原金额格", "original_amount_cell"),
    ("原金额格定位", "original_amount_ref"),
    ("明细位置", "detail_position"),
    ("明细单元格", "detail_cell"),
    ("Excel行号", "excel_row"),
    ("账内状态", "status"),
    ("账本版本", "ledger_version"),
]

SUBTOTAL_COLUMNS = [
    ("理赔期间", "period"),
    ("组号", "group_id"),
    ("项目", "item"),
    ("来源文件", "source_file"),
    ("来源工作页", "source_sheet"),
    ("原金额格", "original_cell"),
    ("原金额(元)", "original_yuan"),
    ("权重明细", "weights"),
    ("明细条数", "detail_count"),
    ("已确认小计(元)", "allocated_yuan"),
    ("差额(元)", "difference_yuan"),
    ("尾差归属行号", "tail_line_no"),
    ("尾差金额(元)", "tail_amount_yuan"),
    ("平衡校验", "balanced"),
]

PENDING_COLUMNS = [
    ("理赔期间", "period"),
    ("来源文件", "source_file"),
    ("来源工作页", "source_sheet"),
    ("原金额格", "cell"),
    ("Excel行号", "row"),
    ("明细行号", "line_no"),
    ("项目", "item"),
    ("原金额(元)", "original_amount_yuan"),
    ("状态", "status"),
    ("原因", "reason"),
    ("定位", "source_reference"),
]

STATUS_COLUMNS = [
    ("理赔期间", "period"),
    ("组号", "group_id"),
    ("最新状态", "status"),
    ("当前权重", "weights"),
    ("当前有效落账(元)", "active_total_yuan"),
    ("当前明细数", "active_detail_count"),
    ("已发布版本", "published_version"),
    ("挂起原因", "suspension_reason"),
]

HISTORY_COLUMNS = [
    ("账本版本", "version"),
    ("发布时间", "created_at"),
    ("理赔期间", "period"),
    ("组号", "group_id"),
    ("明细行号", "line_no"),
    ("项目", "item"),
    ("原分摊金额(元)", "amount_yuan"),
    ("权重", "weight"),
    ("尾差归属", "tail_cent_owner"),
    ("来源工作页", "source_sheet"),
    ("原金额格", "original_amount_cell"),
    ("明细位置", "detail_position"),
]

CORRECTION_COLUMNS = [
    ("更正单号", "correction_id"),
    ("收到时间", "received_at"),
    ("指明的原理赔期间", "target_period"),
    ("组号", "group_id"),
    ("明细行号", "line_no"),
    ("项目", "item"),
    ("更正金额(元)", "correction_yuan"),
    ("原因", "reason"),
]

INBOX_COLUMNS = [
    ("来件编号", "receipt_id"),
    ("文件名", "file_name"),
    ("期间", "period"),
    ("收到时间", "received_at"),
    ("字节数", "byte_count"),
    ("SHA256", "sha256"),
    ("重复于", "duplicate_of"),
    ("是否计一次", "counted_once"),
]

STATUS_LABELS = {
    "confirmed": "已确认",
    "published": "已发布",
    "suspended": "挂起",
    "pending_confirmation": "待确认",
    "active": "有效",
    "suspended_posting": "挂起",
    "superseded": "已被替代",
}


def _localize_export_row(posting: Posting) -> dict[str, Any]:
    row = posting.to_export_row()
    row["status"] = STATUS_LABELS.get(posting.status, posting.status)
    return row


def sort_postings_by_amount(postings: Sequence[Posting]) -> list[Posting]:
    """Finance export order: amount descending, source position ascending."""
    return sorted(postings, key=lambda posting: (-posting.amount_cents, posting.source_seq))


def write_csv(path: str | Path, columns: Sequence[tuple[str, str]], rows: Sequence[dict[str, Any]]) -> Path:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([header for header, _ in columns])
        for row in rows:
            writer.writerow([row.get(key, "") for _, key in columns])
    return output_path


def _rows_to_sheet(columns: Sequence[tuple[str, str]], rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    sheet = [[header for header, _ in columns]]
    for row in rows:
        sheet.append([row.get(key, "") for _, key in columns])
    return sheet


def subtotal_rows(ledger: Ledger, snapshot: Optional[LedgerSnapshot] = None) -> list[dict[str, Any]]:
    snapshot = snapshot or ledger.original_snapshot()
    rows: list[dict[str, Any]] = []
    for group_id, state in ledger.groups.items():
        group_postings = snapshot.group_postings(group_id)
        if not group_postings:
            continue
        source = state.source
        allocated = sum(posting.amount_cents for posting in group_postings)
        original = source.amount_cents or 0
        tail_postings = [posting for posting in group_postings if posting.is_tail_cent]
        tail_line = ",".join(posting.line_no for posting in tail_postings)
        tail_amount = format_yuan(sum(posting.extra_cents for posting in tail_postings))
        rows.append(
            {
                "period": source.period,
                "group_id": group_id,
                "item": source.details[0].item if source.details else "",
                "source_file": source.file_name,
                "source_sheet": source.sheet,
                "original_cell": source.anchor.coordinate,
                "original_yuan": format_yuan(original),
                "weights": "/".join(str(detail.weight) for detail in source.details),
                "detail_count": len(source.details),
                "allocated_yuan": format_yuan(allocated),
                "difference_yuan": format_yuan(allocated - original),
                "tail_line_no": tail_line,
                "tail_amount_yuan": tail_amount,
                "balanced": "平衡" if allocated == original else "不平",
            }
        )
    return rows


def pending_rows(ledger: Ledger) -> list[dict[str, Any]]:
    return [pending.to_row() for pending in ledger.pending]


def tail_rows(postings: Sequence[Posting]) -> list[dict[str, Any]]:
    rows = []
    for posting in postings:
        if posting.is_tail_cent:
            row = _localize_export_row(posting)
            row["tail_rank"] = 1
            rows.append(row)
    return rows


def export_rows(postings: Sequence[Posting]) -> list[dict[str, Any]]:
    return [_localize_export_row(posting) for posting in sort_postings_by_amount(postings)]


def status_rows(ledger: Ledger) -> list[dict[str, Any]]:
    rows = []
    for state in ledger.groups.values():
        rows.append(
            {
                "period": state.period,
                "group_id": state.group_id,
                "status": STATUS_LABELS.get(state.status, state.status),
                "weights": "/".join(str(weight) for weight in state.weights),
                "active_total_yuan": format_yuan(state.active_total_cents),
                "active_detail_count": len(state.postings),
                "published_version": state.published_version or "",
                "suspension_reason": state.suspension_reason or "",
            }
        )
    return rows


def history_rows(snapshot: LedgerSnapshot) -> list[dict[str, Any]]:
    return [
        {
            "version": snapshot.version,
            "created_at": snapshot.created_at,
            "period": snapshot.period,
            **posting.to_export_row(),
        }
        for posting in snapshot.postings
    ]


def correction_rows(ledger: Ledger) -> list[dict[str, Any]]:
    return [correction.to_row() for correction in ledger.corrections]


def inbox_rows(ledger: Ledger) -> list[dict[str, Any]]:
    return [receipt.to_row() for receipt in ledger.registry.receipts]


def write_reconciliation_workbook(
    path: str | Path,
    ledger: Ledger,
    *,
    export_postings: Optional[Sequence[Posting]] = None,
) -> Path:
    original = ledger.original_snapshot()
    export_source = list(export_postings) if export_postings is not None else list(original.postings)
    sheets = {
        "已确认小计": _rows_to_sheet(SUBTOTAL_COLUMNS, subtotal_rows(ledger, original)),
        "待核原金额": _rows_to_sheet(PENDING_COLUMNS, pending_rows(ledger)),
        "尾差归属": _rows_to_sheet(EXPORT_COLUMNS, tail_rows(original.postings)),
        "按金额排序导出": _rows_to_sheet(EXPORT_COLUMNS, export_rows(export_source)),
        "最新组状态": _rows_to_sheet(STATUS_COLUMNS, status_rows(ledger)),
        "历史账v1原分摊": _rows_to_sheet(HISTORY_COLUMNS, history_rows(original)),
        "跨月更正": _rows_to_sheet(CORRECTION_COLUMNS, correction_rows(ledger)),
        "来件登记": _rows_to_sheet(INBOX_COLUMNS, inbox_rows(ledger)),
    }
    return write_xlsx(path, sheets)


def write_export_workbook(path: str | Path, postings: Sequence[Posting]) -> Path:
    return write_xlsx(path, {"按金额排序明细": _rows_to_sheet(EXPORT_COLUMNS, export_rows(postings))})


def write_all_reports(
    ledger: Ledger,
    out_dir: str | Path,
    *,
    export_postings: Optional[Sequence[Posting]] = None,
    summary: Optional[dict[str, Any]] = None,
) -> dict[str, Path]:
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    original = ledger.original_snapshot()
    export_source = list(export_postings) if export_postings is not None else list(original.postings)
    paths: dict[str, Path] = {}

    report_tables = {
        "核对页_已确认小计.csv": (SUBTOTAL_COLUMNS, subtotal_rows(ledger, original)),
        "核对页_待核原金额.csv": (PENDING_COLUMNS, pending_rows(ledger)),
        "尾差归属.csv": (EXPORT_COLUMNS, tail_rows(original.postings)),
        "按金额排序导出.csv": (EXPORT_COLUMNS, export_rows(export_source)),
        "最新账_组状态.csv": (STATUS_COLUMNS, status_rows(ledger)),
        "最新账_有效明细.csv": (EXPORT_COLUMNS, export_rows(ledger.current_postings())),
        "历史账_v1原分摊.csv": (HISTORY_COLUMNS, history_rows(original)),
        "跨月更正.csv": (CORRECTION_COLUMNS, correction_rows(ledger)),
        "来件登记.csv": (INBOX_COLUMNS, inbox_rows(ledger)),
    }
    for file_name, (columns, rows) in report_tables.items():
        paths[file_name] = write_csv(output / file_name, columns, rows)

    paths["核对页.xlsx"] = write_reconciliation_workbook(
        output / "核对页.xlsx", ledger, export_postings=export_postings
    )
    paths["按金额排序导出.xlsx"] = write_export_workbook(
        output / "按金额排序导出.xlsx", export_source
    )
    if summary is not None:
        summary_path = output / "summary.json"
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=False),
            encoding="utf-8",
        )
        paths["summary.json"] = summary_path
    return paths
