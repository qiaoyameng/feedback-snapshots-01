"""Map legacy spreadsheet tables onto the claims domain model.

The source sheets use Chinese headers.  The mapper is header-name driven and
tolerates common variants (full-width parentheses, ``(元)`` suffixes,
whitespace) so the same engine can read the canonical fixtures and similarly
structured legacy exports.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .money import parse_weight, to_cents
from .models import CellRef, DetailSpec, GroupSource, PendingAmount
from .xls_reader import SheetGrid, WorkbookGrid, read_workbook


HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "group_id": ("组号", "分组号", "组别", "组", "分组", "集团号"),
    "line_no": ("明细行号", "业务行号", "行号", "行次", "序号", "明细序号", "编号"),
    "item": ("项目名称", "项目名", "明细项目", "项目", "名称", "品名", "费用项目"),
    "weight": ("分摊权重", "分配权重", "权重值", "权重", "分摊比例", "比例"),
    "amount": ("原始金额", "原金额(元)", "原金额（元）", "原金额", "金额(元)", "金额（元）", "金额", "源金额"),
    "period": ("理赔期间", "所属期间", "会计期间", "赔案期间", "保险期间", "期间"),
    "note": ("备注", "说明", "附注"),
}

CORRECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "correction_id": ("更正单号", "更正编号", "更正号", "单号", "编号"),
    "received_at": ("收到日期", "收到时间", "来件日期", "收文日期"),
    "target_period": ("原理赔期间", "原赔期间", "原始理赔期间", "原理赔期间", "理赔期间", "期间"),
    "group_id": ("组号", "组别", "分组"),
    "line_no": ("明细行号", "行号", "行次", "序号"),
    "item": ("项目名称", "项目", "名称"),
    "amount": ("更正金额(元)", "更正金额（元）", "更正金额", "金额(元)", "金额", "调整金额"),
    "reason": ("说明", "原因", "备注", "更正原因"),
}


def normalize_header(text: Any) -> str:
    if text is None:
        return ""
    normalized = str(text).strip()
    normalized = normalized.replace("（", "(").replace("）", ")")
    normalized = re.sub(r"\s+", "", normalized)
    return normalized


def map_columns(
    header_values: list[Any], aliases: dict[str, tuple[str, ...]]
) -> dict[str, int]:
    """Return canonical field -> 0-based column index using longest alias."""
    normalized_headers = [normalize_header(value) for value in header_values]
    mapping: dict[str, int] = {}
    for canonical, alias_list in aliases.items():
        best_column: Optional[int] = None
        best_alias_length = 0
        for column_index, header in enumerate(normalized_headers):
            if not header:
                continue
            for alias in alias_list:
                normalized_alias = normalize_header(alias)
                if header == normalized_alias or normalized_alias in header:
                    if len(normalized_alias) > best_alias_length:
                        best_alias_length = len(normalized_alias)
                        best_column = column_index
        if best_column is not None:
            mapping[canonical] = best_column
    return mapping


def find_header_row(sheet: SheetGrid, aliases: dict[str, tuple[str, ...]]) -> tuple[int, dict[str, int]]:
    """Locate the header row (1-based) and its column mapping."""
    scan_limit = min(sheet.nrows, 12)
    best_row_index = -1
    best_mapping: dict[str, int] = {}
    best_score = 0
    for row_index in range(scan_limit):
        mapping = map_columns([cell.value for cell in sheet.rows[row_index]], aliases)
        score = len(mapping)
        if score > best_score:
            best_score = score
            best_row_index = row_index
            best_mapping = mapping
    if best_row_index < 0 or best_score < 2:
        raise ValueError(
            f"worksheet {sheet.name!r} in {sheet} has no recognizable header row"
        )
    return best_row_index + 1, best_mapping


def _cell_ref(file_name: str, sheet_name: str, cell: Optional[Any]) -> Optional[CellRef]:
    if cell is None:
        return None
    return CellRef(
        file_name=file_name,
        sheet=sheet_name,
        coordinate=cell.coordinate,
        row=cell.row,
        column=cell.column,
    )


@dataclass
class SheetExtraction:
    file_name: str
    sheet_name: str
    header_row: int
    groups: list[GroupSource] = field(default_factory=list)
    pending: list[PendingAmount] = field(default_factory=list)
    data_row_count: int = 0

    def group(self, group_id: str) -> Optional[GroupSource]:
        for group in self.groups:
            if group.group_id == group_id:
                return group
        return None


@dataclass
class WorkbookExtraction:
    path: Path
    sheets: list[SheetExtraction] = field(default_factory=list)

    @property
    def file_name(self) -> str:
        return self.path.name

    @property
    def groups(self) -> list[GroupSource]:
        return [group for sheet in self.sheets for group in sheet.groups]

    @property
    def pending(self) -> list[PendingAmount]:
        return [item for sheet in self.sheets for item in sheet.pending]

    def sheet(self, name: str) -> SheetExtraction:
        for extraction in self.sheets:
            if extraction.sheet_name == name:
                return extraction
        raise KeyError(name)


def extract_sheet(
    sheet: SheetGrid,
    file_name: str,
    default_period: str = "",
) -> SheetExtraction:
    header_row_1based, mapping = find_header_row(sheet, HEADER_ALIASES)
    header_row_index = header_row_1based - 1
    extraction = SheetExtraction(
        file_name=file_name,
        sheet_name=sheet.name,
        header_row=header_row_1based,
    )

    def cell_at(row_index: int, canonical: str) -> Optional[Any]:
        column = mapping.get(canonical)
        if column is None:
            return None
        return sheet.rows[row_index][column] if column < len(sheet.rows[row_index]) else None

    group_order: list[str] = []
    group_rows: dict[str, list[int]] = {}
    row_meta: dict[int, dict[str, Any]] = {}

    for row_index in range(header_row_index + 1, sheet.nrows):
        row = sheet.rows[row_index]
        if all(cell.is_empty for cell in row):
            continue
        extraction.data_row_count += 1

        group_cell = cell_at(row_index, "group_id")
        line_cell = cell_at(row_index, "line_no")
        item_cell = cell_at(row_index, "item")
        period_cell = cell_at(row_index, "period")

        group_id = str(group_cell.value).strip() if group_cell is not None and not group_cell.is_empty else ""
        line_no = str(line_cell.value).strip() if line_cell is not None and not line_cell.is_empty else ""
        item = str(item_cell.value).strip() if item_cell is not None and not item_cell.is_empty else ""
        period = str(period_cell.value).strip() if period_cell is not None and not period_cell.is_empty else default_period

        if not group_id:
            group_id = f"__ROW_{row_index + 1}"
        if group_id not in group_rows:
            group_rows[group_id] = []
            group_order.append(group_id)
        group_rows[group_id].append(row_index)
        row_meta[row_index] = {
            "line_no": line_no or str(row_index + 1),
            "item": item or "",
            "period": period,
        }

    source_seq = 0
    for group_id in group_order:
        row_indexes = group_rows[group_id]
        details: list[DetailSpec] = []
        amount_anchor: Optional[CellRef] = None
        amount_cents: Optional[int] = None
        period = default_period
        note = ""

        for row_index in row_indexes:
            meta = row_meta[row_index]
            period = meta["period"] or period
            amount_cell = cell_at(row_index, "amount")
            weight_cell = cell_at(row_index, "weight")
            line_cell = cell_at(row_index, "line_no")
            item_cell = cell_at(row_index, "item")
            note_cell = cell_at(row_index, "note")
            if note_cell is not None and not note_cell.is_empty and not note:
                note = str(note_cell.value).strip()

            if amount_cell is not None and not amount_cell.is_empty and amount_anchor is None:
                amount_anchor = _cell_ref(file_name, sheet.name, amount_cell)
                amount_cents = to_cents(amount_cell.value)

            weight_value = weight_cell.value if weight_cell is not None else None
            weight = parse_weight(weight_value) if weight_value not in (None, "") else Decimal(1)

            details.append(
                DetailSpec(
                    group_id=group_id,
                    line_no=meta["line_no"],
                    item=meta["item"],
                    weight=weight,
                    source_seq=source_seq,
                    row=row_index + 1,
                    line_no_cell=_cell_ref(file_name, sheet.name, line_cell),
                    item_cell=_cell_ref(file_name, sheet.name, item_cell),
                    weight_cell=_cell_ref(file_name, sheet.name, weight_cell),
                    amount_cell=_cell_ref(file_name, sheet.name, amount_cell),
                )
            )
            source_seq += 1

        if amount_anchor is None:
            first_detail = details[0]
            anchor_cell = first_detail.amount_cell or first_detail.item_cell
            if anchor_cell is None:
                anchor_cell = CellRef(
                    file_name=file_name,
                    sheet=sheet.name,
                    coordinate=f"A{first_detail.row}",
                    row=first_detail.row,
                    column=1,
                )
            amount_anchor = anchor_cell
            amount_cents = None
            extraction.pending.append(
                PendingAmount(
                    period=period,
                    file_name=file_name,
                    sheet=sheet.name,
                    cell=anchor_cell.coordinate,
                    row=anchor_cell.row,
                    line_no=details[0].line_no,
                    item=details[0].item,
                    reason="原金额格为空，保留为待确认，不参与分摊落账",
                    source_ref=anchor_cell.source_ref,
                )
            )

        extraction.groups.append(
            GroupSource(
                group_id=group_id,
                period=period or default_period,
                file_name=file_name,
                sheet=sheet.name,
                anchor=amount_anchor,
                amount_cents=amount_cents,
                details=details,
                source_seq=extraction.groups and len(extraction.groups) or 0,
                note=note,
            )
        )

    return extraction


def extract_workbook(path: str | Path, default_period: str = "") -> WorkbookExtraction:
    workbook: WorkbookGrid = read_workbook(path)
    result = WorkbookExtraction(path=workbook.path)
    for sheet in workbook.sheets:
        result.sheets.append(
            extract_sheet(sheet, file_name=workbook.file_name, default_period=default_period)
        )
    return result


def parse_corrections(path: str | Path) -> list[dict[str, Any]]:
    """Parse the cross-month correction sheet into plain dictionaries."""
    workbook = read_workbook(path)
    corrections: list[dict[str, Any]] = []
    for sheet in workbook.sheets:
        header_row, mapping = find_header_row(sheet, CORRECTION_ALIASES)
        header_index = header_row - 1

        def value_at(row_index: int, canonical: str) -> Any:
            column = mapping.get(canonical)
            if column is None or column >= len(sheet.rows[row_index]):
                return None
            cell = sheet.rows[row_index][column]
            return None if cell.is_empty else cell.value

        for row_index in range(header_index + 1, sheet.nrows):
            if all(cell.is_empty for cell in sheet.rows[row_index]):
                continue
            correction_id = value_at(row_index, "correction_id")
            amount_value = value_at(row_index, "amount")
            if correction_id in (None, "") and amount_value in (None, ""):
                continue
            corrections.append(
                {
                    "correction_id": str(correction_id).strip() if correction_id else "",
                    "received_at": str(value_at(row_index, "received_at") or "").strip(),
                    "target_period": str(value_at(row_index, "target_period") or "").strip(),
                    "group_id": str(value_at(row_index, "group_id") or "").strip(),
                    "line_no": str(value_at(row_index, "line_no") or "").strip(),
                    "item": str(value_at(row_index, "item") or "").strip(),
                    "amount_cents": to_cents(amount_value) if amount_value not in (None, "") else 0,
                    "reason": str(value_at(row_index, "reason") or "").strip(),
                    "source_cell": f"{sheet.name}!{_coordinate_of(sheet, row_index, mapping.get('amount'))}",
                }
            )
    return corrections


def _coordinate_of(sheet: SheetGrid, row_index: int, column: Optional[int]) -> str:
    from .xls_reader import coordinate

    if column is None:
        return f"row {row_index + 1}"
    return coordinate(row_index + 1, column + 1)


def mirror_match(main: SheetExtraction, mirror: SheetExtraction) -> list[dict[str, Any]]:
    """Compare two sheets that share row numbers and item names."""
    main_index = {
        (detail.line_no, detail.item): detail
        for group in main.groups
        for detail in group.details
    }
    findings: list[dict[str, Any]] = []
    for group in mirror.groups:
        for detail in group.details:
            key = (detail.line_no, detail.item)
            matched = main_index.get(key)
            findings.append(
                {
                    "line_no": detail.line_no,
                    "item": detail.item,
                    "mirror_cell": detail.item_cell.sheet_ref if detail.item_cell else "",
                    "matched_in_main": matched is not None,
                    "mirror_group": group.group_id,
                    "mirror_amount_missing": group.is_missing_amount,
                    "mirror_anchor": group.anchor.sheet_ref,
                }
            )
    return findings
