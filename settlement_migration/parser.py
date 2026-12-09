"""Incoming-document parsing.

Three physical layouts are reopened under their own actual rules:

* ``v1-legacy-merged-title``: crew shown only through a merged title cell;
  data rows underneath inherit the crew until the next title or subtotal.
* ``v2-two-column``: every data row carries its own crew code/name columns.
* ``v1v2-mixed-transition``: one sheet containing both layouts in different
  sections; each section keeps the rule it was actually laid out under.

Blank layout rows never terminate a group.  A merged title that extends onto
the next physical row is treated as title area, not as data or as a break.
"""

import re

import xlrd

from .models import (
    GroupSection,
    LayoutVersion,
    RawTransaction,
    RowRange,
    SourceRef,
)

TITLE_RE = re.compile(r"^(?P<name>.+?)[(（](?P<code>[A-Za-z0-9\-]+)[)）]$")
GROUP_CODE_RE = re.compile(r"^G-[A-Z0-9\-]+$")
NEW_HEADER = ("班组编号", "班组名称", "交易号", "单位", "数量", "金额")
SUBTOTAL_PREFIX = "小计"


def _is_blank(values):
    return all(value == "" for value in values)


def _parse_title(text):
    match = TITLE_RE.match(text.strip())
    if not match:
        return None
    return match.group("name"), match.group("code")


def _title_map(sheet):
    """Map each physical row covered by a single merged title to its anchor."""
    covered = {}
    anchors = []
    for rlo, rhi, clo, chi in sheet.merged_cells:
        anchor = sheet.cell_value(rlo, clo)
        if not isinstance(anchor, str) or not _parse_title(anchor):
            continue
        anchors.append((rlo, rhi, clo, chi, anchor))
        for rowx in range(rlo, rhi):
            covered[rowx] = (rlo, anchor)
    return covered, sorted(anchors)


def _to_float(value):
    if value == "" or value is None:
        return None
    return float(value)


class ParsedSheet:
    def __init__(self, doc_id, sheet_name, page_label):
        self.doc_id = doc_id
        self.sheet_name = sheet_name
        self.page_label = page_label
        self.sections = []
        self.transactions = []
        self.quarantine = []
        self.has_legacy = False
        self.has_two_column = False

    @property
    def layout_version(self):
        if self.has_legacy and self.has_two_column:
            return LayoutVersion.MIXED_TRANSITION
        if self.has_two_column:
            return LayoutVersion.TWO_COLUMN
        return LayoutVersion.LEGACY_MERGED_TITLE


def parse_xls(doc_id, path, page_labels=None):
    """Parse a source .xls, reopening it with formatting info for merges."""
    workbook = xlrd.open_workbook(path, formatting_info=True)
    parsed_sheets = []
    page_labels = page_labels or {}
    for sheet in workbook.sheets():
        parsed = ParsedSheet(
            doc_id, sheet.name, page_labels.get(sheet.name, sheet.name)
        )
        _parse_sheet(sheet, parsed)
        parsed_sheets.append(parsed)
    return parsed_sheets


def _parse_sheet(sheet, parsed):
    title_covered, anchors = _title_map(sheet)

    current = None  # active GroupSection
    current_version = None
    subtotal_rowx = None

    def close_section(next_rowx):
        if current is None:
            return
        # A subtotal closes the section; the following header/blank area
        # belongs to no group's covered range.
        current.row_hi = (
            subtotal_rowx + 1 if subtotal_rowx is not None else next_rowx
        )
        current.subtotal_rowx = subtotal_rowx
        parsed.sections.append(current)

    for rowx in range(sheet.nrows):
        values = sheet.row_values(rowx)
        values = list(values) + [""] * (6 - len(values))

        if rowx in title_covered:
            anchor_row, anchor_text = title_covered[rowx]
            if rowx != anchor_row:
                # Merged title extending onto this row: title area, not data.
                continue
            close_section(rowx)
            name, code = _parse_title(anchor_text)
            current = GroupSection(
                group_code=code,
                group_name=name,
                doc_id=parsed.doc_id,
                sheet_name=parsed.sheet_name,
                page_label=parsed.page_label,
                layout_version=LayoutVersion.LEGACY_MERGED_TITLE,
                row_lo=rowx,
                row_hi=sheet.nrows,
            )
            current_version = LayoutVersion.LEGACY_MERGED_TITLE
            parsed.has_legacy = True
            subtotal_rowx = None
            continue

        if _is_blank(values):
            # Purely typographic blank rows must not end a group.
            continue

        first = str(values[0]).strip()
        if first.startswith(SUBTOTAL_PREFIX):
            subtotal_rowx = rowx
            continue

        if tuple(str(v).strip() for v in values[:6]) == NEW_HEADER:
            continue

        if GROUP_CODE_RE.match(first):
            # New-style two-column row; a code change opens a new section.
            code = first
            name = str(values[1]).strip()
            if current is None or current.group_code != code \
                    or current_version != LayoutVersion.TWO_COLUMN:
                close_section(rowx)
                current = GroupSection(
                    group_code=code,
                    group_name=name,
                    doc_id=parsed.doc_id,
                    sheet_name=parsed.sheet_name,
                    page_label=parsed.page_label,
                    layout_version=LayoutVersion.TWO_COLUMN,
                    row_lo=rowx,
                    row_hi=sheet.nrows,
                )
                current_version = LayoutVersion.TWO_COLUMN
                parsed.has_two_column = True
                subtotal_rowx = None
            _emit_data_row(parsed, current, current_version, rowx, values, new_style=True)
            continue

        if current is None or current_version != LayoutVersion.LEGACY_MERGED_TITLE:
            _quarantine(parsed, rowx, values,
                        "trade row without an attributable crew section")
            continue

        _emit_data_row(parsed, current, current_version, rowx, values, new_style=False)

    close_section(sheet.nrows)
    _annotate_boundaries(parsed)


def _emit_data_row(parsed, section, version, rowx, values, new_style):
    if new_style:
        trade_no = str(values[2]).strip()
        raw_unit = str(values[3]).strip() or None
        quantity = _to_float(values[4])
        amount = _to_float(values[5])
    else:
        trade_no = str(values[0]).strip()
        raw_unit = str(values[1]).strip() or None
        quantity = _to_float(values[2])
        amount = _to_float(values[3])

    raw = RawTransaction(
        source=SourceRef(parsed.doc_id, parsed.sheet_name, rowx),
        trade_no=trade_no,
        group_code=section.group_code,
        group_name=section.group_name,
        quantity=quantity,
        raw_unit=raw_unit,
        amount=amount,
        covered_original_range=RowRange(section.row_lo, section.row_hi),
        confirmation_version=version,
    )
    parsed.transactions.append(raw)


def _quarantine(parsed, rowx, values, reason):
    parsed.quarantine.append({
        "txn_id": f"{parsed.doc_id}!{parsed.sheet_name}!r{rowx}",
        "reason": reason,
        "source_doc": parsed.doc_id,
        "source_sheet": parsed.sheet_name,
        "source_rowx": rowx,
        "raw_payload": "|".join(str(v) for v in values if v != ""),
    })


def _annotate_boundaries(parsed):
    """Record each section's subtotal and its neighbour for later audit."""
    ordered = parsed.sections
    for index, section in enumerate(ordered):
        neighbours = []
        if index > 0:
            prev = ordered[index - 1]
            neighbours.append(
                f"prev={prev.group_name}({prev.group_code}) "
                f"ends row {prev.row_hi}"
            )
        if index + 1 < len(ordered):
            nxt = ordered[index + 1]
            neighbours.append(
                f"next={nxt.group_name}({nxt.group_code}) "
                f"starts row {nxt.row_lo}"
            )
        section.boundary_note = "; ".join(neighbours) or "single section on page"

    # Sections only know their final upper bound after closing; re-bind each
    # trade to the section that physically contains its source row.
    for txn in parsed.transactions:
        for section in ordered:
            if (
                section.group_code == txn.group_code
                and section.range.contains(txn.source.rowx)
            ):
                txn.covered_original_range = section.range
                break
