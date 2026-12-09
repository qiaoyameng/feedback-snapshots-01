"""Read supplier weekly ``.xls`` reports through :mod:`xlrd`.

The reader is layout-tolerant: it understands labelled metadata blocks, repeated
table headers, page-segment marker rows, ordinary record rows and tail-total
blocks.  Every physical row is retained as a :class:`~weekly_close.types.RowFact`
with coordinates so the reconciliation report can account for originals line by
line.  Strings that merely *look like* transaction numbers inside tail totals are
flagged as look-alikes and never become records.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import xlrd
from xlrd.biffh import XL_CELL_EMPTY

from .coverage import evaluate_coverage, extract_segments
from .model import (
    ALIAS_TO_FIELD,
    META_KEY_TO_CANONICAL,
    cell_text,
    classify_report_kind,
    find_txn_like,
    norm_key,
    parse_date,
    sha256_file,
)
from .types import ParsedReport, Record, RowFact, TailTotal

_META_PATTERNS: list[tuple[str, re.Pattern[str]]] | None = None


def _meta_alias_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """``(canonical key, compiled loose ``label：value`` regex)``, longest alias first."""
    global _META_PATTERNS
    if _META_PATTERNS is not None:
        return _META_PATTERNS
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for alias, canonical in META_KEY_TO_CANONICAL.items():
        if alias in seen:
            continue
        seen.add(alias)
        pairs.append((canonical, alias))
    pairs.sort(key=lambda item: len(item[1]), reverse=True)
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for canonical, alias_norm in pairs:
        core = r"\s*".join(re.escape(ch) for ch in alias_norm)
        pattern = re.compile(core + r"\s*[:：]\s*(?P<value>[^：:；;，,\n\r]*)")
        compiled.append((canonical, pattern))
    _META_PATTERNS = compiled
    return compiled


def extract_inline_meta(text: str) -> list[tuple[str, str]]:
    """Extract ``标签：值`` pairs embedded in one cell/marker text."""
    found: list[tuple[str, str]] = []
    if not text or ("：" not in text and ":" not in text):
        return found
    for canonical, pattern in _meta_alias_patterns():
        for match in pattern.finditer(text):
            value = match.group("value").strip().strip("；;，,。 \t")
            if value:
                found.append((canonical, value))
    return found


def _load_rows(path: Path) -> tuple[xlrd.Book, list[RowFact]]:
    book = xlrd.open_workbook(str(path), ragged_rows=True)
    rows: list[RowFact] = []
    for sheet in book.sheets():
        for row_index in range(sheet.nrows):
            values: dict[int, Any] = {}
            ctypes: dict[int, int] = {}
            for col_index in range(sheet.ncols):
                try:
                    ctype = sheet.cell_type(row_index, col_index)
                    value = sheet.cell_value(row_index, col_index)
                except Exception:  # pragma: no cover - defensive against odd cells
                    continue
                if ctype == XL_CELL_EMPTY or value is None or value == "":
                    continue
                values[col_index] = value
                ctypes[col_index] = ctype
            text = " ".join(cell_text(value) for _, value in sorted(values.items()))
            rows.append(
                RowFact(
                    sheet=sheet.name,
                    row_index=row_index,
                    values=values,
                    ctypes=ctypes,
                    text=text,
                )
            )
    return book, rows


def _header_score(row: RowFact) -> tuple[int, dict[str, int]]:
    mapping: dict[str, int] = {}
    score = 0
    for col, value in row.values.items():
        canonical = ALIAS_TO_FIELD.get(norm_key(value))
        if canonical and canonical not in mapping:
            mapping[canonical] = col
            score += 1
    if "record_id" not in mapping:
        return 0, {}
    return score, mapping


def _find_headers(rows: list[RowFact]) -> tuple[int | None, str | None, dict[str, int], set[int]]:
    best_score = 0
    best_row_index: int | None = None
    best_sheet: str | None = None
    best_map: dict[str, int] = {}
    header_row_indices: set[int] = set()
    for row in rows:
        score, mapping = _header_score(row)
        if score >= 2:
            header_row_indices.add(id(row))
            if score > best_score:
                best_score = score
                best_row_index = row.row_index
                best_sheet = row.sheet
                best_map = mapping
    return best_row_index, best_sheet, best_map, header_row_indices


def _store_meta(report: ParsedReport, rows: list[RowFact], header_row_ids: set[int]) -> None:
    first_header_pos = min(
        (index for index, row in enumerate(rows) if id(row) in header_row_ids),
        default=len(rows),
    )
    for position, row in enumerate(rows):
        for col, value in row.nonempty_cells():
            text = cell_text(value)
            for canonical, extracted in extract_inline_meta(text):
                entry = report.meta.setdefault(
                    canonical,
                    {"value": extracted, "coord": row.coord(col).label(), "inline": True},
                )
                # First occurrence wins; keep the earliest evidence.
                if not entry.get("value"):
                    entry["value"] = extracted
        # Adjacent label/value KV pairs only in the metadata block above the
        # first table header, where `区域` etc. cannot be a column header.
        if position >= first_header_pos:
            continue
        for col, value in row.nonempty_cells():
            key = META_KEY_TO_CANONICAL.get(norm_key(value))
            if not key:
                continue
            right = row.values.get(col + 1)
            neighbour = right
            neighbour_col = col + 1
            if neighbour in (None, ""):
                for candidate in rows[position + 1 : position + 3]:
                    if candidate.sheet != row.sheet:
                        break
                    below = candidate.values.get(col)
                    if below not in (None, ""):
                        neighbour = below
                        neighbour_col = col
                        break
            if neighbour not in (None, "") and norm_key(neighbour) not in META_KEY_TO_CANONICAL:
                report.meta.setdefault(
                    key,
                    {
                        "value": cell_text(neighbour),
                        "coord": row.coord(col).label(),
                        "inline": False,
                    },
                )


def _build_record(
    report: ParsedReport,
    row: RowFact,
    column_map: dict[str, int],
    datemode: int | None,
    segment_index: int | None,
) -> Record | None:
    id_col = column_map.get("record_id")
    if id_col is None or id_col not in row.values:
        nonempty = row.nonempty_cells()
        if not nonempty:
            return None
        id_col, id_value = nonempty[0]
    else:
        id_value = row.values[id_col]
    record_id = cell_text(id_value)
    if not record_id or norm_key(record_id) in {
        norm_key(label) for label in ["合计", "总计", "小计", "尾部总计", "本页合计", "total"]
    }:
        return None

    fields: dict[str, Any] = {}
    for field_name, col in column_map.items():
        if col in row.values:
            fields[field_name] = row.values[col]

    service_day = parse_date(fields.get("service_day"), datemode)
    region_value = fields.get("region")
    region = cell_text(region_value) if region_value not in (None, "") else report.region

    return Record(
        supplier=report.supplier or "",
        service_day=service_day,
        region=region or None,
        record_id=record_id,
        fields=fields,
        source_file=report.file_name,
        source_sheet=row.sheet,
        source_row=row.row_number,
        id_col=id_col + 1,
        coord=row.coord(id_col),
        segment_index=segment_index,
    )


def _build_tail_total(row: RowFact, column_map: dict[str, int]) -> TailTotal:
    label_col, label_value = row.nonempty_cells()[0]
    label = cell_text(label_value)
    totals: list[dict[str, Any]] = []
    mapped_numeric = {
        column: field_name
        for field_name in ("quantity", "amount", "unit_price")
        if (column := column_map.get(field_name)) is not None
    }
    for col, value in row.nonempty_cells():
        if col == label_col:
            continue
        entry: dict[str, Any] = {
            "col": col + 1,
            "coord": row.coord(col).label(),
            "value": value,
            "text": cell_text(value),
        }
        if col in mapped_numeric and isinstance(value, (int, float)):
            entry["field"] = mapped_numeric[col]
        totals.append(entry)
    lookalikes: list[Any] = []
    lookalike_cells: list[dict[str, Any]] = []
    for col, value in row.nonempty_cells():
        hits = find_txn_like(value)
        if hits:
            lookalikes.extend(hits)
            lookalike_cells.append(
                {"col": col + 1, "coord": row.coord(col).label(), "value": cell_text(value),
                 "matches": [hit.text for hit in hits]}
            )
    return TailTotal(
        sheet=row.sheet,
        row_index=row.row_index,
        label=label,
        label_coord=row.coord(label_col),
        totals=totals,
        lookalikes=lookalikes,
        lookalike_cells=lookalike_cells,
    )


def parse_report(path: str | Path) -> ParsedReport:
    path = Path(path)
    report = ParsedReport(path=str(path), file_name=path.name, sha256=sha256_file(path))
    try:
        book, rows = _load_rows(path)
    except Exception as exc:  # corrupted/unsupported workbook
        report.parse_ok = False
        report.parse_error = f"{type(exc).__name__}: {exc}"
        report.rows = []
        return report

    datemode = getattr(book, "datemode", None)
    report.rows = rows

    best_header_row, best_header_sheet, column_map, header_id_set = _find_headers(rows)
    report.header_row = best_header_row + 1 if best_header_row is not None else None
    report.header_sheet = best_header_sheet
    report.column_map = column_map
    _store_meta(report, rows, header_id_set)

    report.supplier = _meta_text(report, "supplier")
    report.region = _meta_text(report, "region")
    report.edition = _meta_text(report, "edition")
    report.batch_id = _meta_text(report, "batch_id")
    report.parent_edition = _meta_text(report, "parent_edition")
    report.received_at = _meta_text(report, "received_at")
    kind_text = _meta_text(report, "report_kind") or ""
    report.report_kind = classify_report_kind(kind_text)

    # Segment markers must exist before row classification so records can be
    # attributed to the page segment that proves their service day.
    report.coverage.segments = extract_segments(report)
    segment_by_row: dict[int, int] = {}
    for segment in report.coverage.segments:
        if segment.marker_row is not None:
            segment_by_row[(segment.sheet, segment.marker_row)] = segment.index

    header_positions = {id(row) for row in rows if _header_score(row)[0] >= 2 and
                       "record_id" in _header_score(row)[1]}
    first_header_index = next(
        (index for index, row in enumerate(rows) if id(row) in header_positions),
        len(rows),
    )

    current_segment: int | None = None
    current_sheet: str | None = None
    sheet_column_maps: dict[str, dict[str, int]] = {}
    for row_position, row in enumerate(rows):
        if row.sheet != current_sheet:
            current_sheet = row.sheet
            current_segment = None
            sheet_header = None
            for candidate in rows:
                if candidate.sheet == row.sheet and id(candidate) in header_positions:
                    score, mapping = _header_score(candidate)
                    if sheet_header is None or score > sheet_header[0]:
                        sheet_header = (score, mapping)
            sheet_column_maps[row.sheet] = sheet_header[1] if sheet_header else column_map

        local_map = sheet_column_maps.get(row.sheet) or column_map

        if not row.nonempty_cells():
            row.kind = "blank"
            continue
        if id(row) in header_positions:
            row.kind = "header"
            continue
        marker_index = segment_by_row.get((row.sheet, row.row_number))
        if marker_index is not None:
            row.kind = "segment"
            current_segment = marker_index
            continue
        if _row_is_tail_total(row, local_map):
            row.kind = "tail_total"
            report.tail_totals.append(_build_tail_total(row, local_map))
            continue
        if row_position <= first_header_index:
            # Everything at or above the first table header is title/metadata
            # (segment markers and headers were handled above).
            row.kind = "metadata" if any(
                norm_key(value) in META_KEY_TO_CANONICAL for _, value in row.nonempty_cells()
            ) else "other"
            continue
        record = _build_record(report, row, local_map, datemode, current_segment)
        if record is not None:
            row.kind = "record"
            report.records.append(record)
        else:
            row.kind = "other"
            report.warnings.append(
                f"{row.coord(0).label()}: row has no usable record id; kept as unclassified row"
            )

    evaluate_coverage(report)
    return report


def _meta_text(report: ParsedReport, key: str) -> str | None:
    entry = report.meta.get(key)
    if not entry:
        return None
    value = entry.get("value")
    text = cell_text(value)
    return text or None


def _row_is_tail_total(row: RowFact, column_map: dict[str, int]) -> bool:
    from .model import is_total_label

    if not row.nonempty_cells():
        return False
    first_col, first_value = row.nonempty_cells()[0]
    if is_total_label(first_value):
        return True
    id_col = column_map.get("record_id")
    if id_col is not None and id_col in row.values and is_total_label(row.values[id_col]):
        return True
    # A total block may start with a label in any of the first three columns.
    for col, value in row.nonempty_cells()[:3]:
        if col <= 2 and is_total_label(value):
            return True
    return False
