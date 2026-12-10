#!/usr/bin/env python
"""Build the canonical legacy-XLS scenario fixtures for GSB1109-63014.

Produces, under ``claims_ledger/fixtures/``:

* ``claims_202611_first.xls`` -- first receipt of the 2026-11 claims file with
  two worksheets: ``理赔明细`` (authoritative details) and ``同名对照`` (same
  row numbers and item names, with exactly one empty amount cell);
* ``claims_202611_recollect.xls`` -- byte-identical re-collection one week
  later (same old file);
* ``correction_202612.xls`` -- December cross-month correction naming the
  original claims period 2026-11.

The formal all-zero-weight approval is stored as JSON
(``approval_G3_zero_weights.json``) and is authored alongside this script.

Run with an interpreter that has ``xlwt`` (the workspace ``.venv`` now has
it):  ``.venv/bin/python scripts/build_claim_fixtures.py``
"""

from __future__ import annotations

import shutil
from pathlib import Path

import xlwt

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "claims_ledger" / "fixtures"

HEADERS = ["组号", "行号", "项目", "权重", "原金额(元)", "理赔期间", "备注"]

# group_id, line_no, item, weight, amount_yuan or None for an omitted cell, note
MAIN_ROWS: list[tuple[str, str, str, float, float | None, str]] = [
    ("G1", "101", "意外医疗分摊款", 1, 10.00, "10.00元跨三条等权明细，尾差一分归最前明细"),
    ("G1", "102", "意外医疗分摊款", 1, None, ""),
    ("G1", "103", "意外医疗分摊款", 1, None, ""),
    ("G2", "201", "住院津贴", 1, 4.00, ""),
    ("G2", "202", "住院津贴", 1, None, ""),
    ("G3", "301", "住院费用组甲", 2, 6.00, "已发布后收到全零权重签批的分组"),
    ("G3", "302", "住院费用组甲", 1, None, ""),
    ("G4", "401", "门诊药品组乙", 1, 5.00, ""),
    ("G4", "402", "门诊药品组乙", 1, None, ""),
    ("G4", "403", "门诊药品组乙", 1, None, ""),
]

# The mirror sheet repeats the same row numbers and item names.  Its G4 anchor
# amount cell (E9, line 401) is deliberately left empty -> pending confirmation.
MIRROR_AMOUNTS: dict[str, float] = {
    "101": 10.00,
    "201": 4.00,
    "301": 6.00,
    "401": None,
}

CORRECTION_HEADERS = [
    "更正单号",
    "收到日期",
    "原理赔期间",
    "组号",
    "明细行号",
    "项目名称",
    "更正金额(元)",
    "说明",
]
CORRECTION_ROWS = [
    (
        "CORR-202612-01",
        "2026-12-11",
        "2026-11",
        "G2",
        "201",
        "住院津贴",
        1.00,
        "12月收到的跨月更正，计入其指明的2026-11原理赔期间，历史账保持原分摊",
    ),
]


def _write_detail_sheet(workbook: xlwt.Workbook, name: str, amounts: dict[str, float] | None) -> None:
    sheet = workbook.add_sheet(name, cell_overwrite_ok=True)
    header_style = xlwt.easyxf(
        "font: bold on; pattern: pattern solid, fore_colour gray25;"
        "borders: left thin, right thin, top thin, bottom thin"
    )
    amount_style = xlwt.easyxf(num_format_str="0.00")
    for column, header in enumerate(HEADERS):
        sheet.write(0, column, header, header_style)
    sheet.col(0).width = 256 * 8
    sheet.col(1).width = 256 * 8
    sheet.col(2).width = 256 * 18
    sheet.col(3).width = 256 * 8
    sheet.col(4).width = 256 * 14
    sheet.col(5).width = 256 * 12
    sheet.col(6).width = 256 * 42

    for row_offset, (group_id, line_no, item, weight, amount, note) in enumerate(
        MAIN_ROWS, start=1
    ):
        sheet.write(row_offset, 0, group_id)
        sheet.write(row_offset, 1, line_no)
        sheet.write(row_offset, 2, item)
        sheet.write(row_offset, 3, weight)
        effective_amount = amount
        if amounts is not None and line_no in amounts:
            effective_amount = amounts[line_no]
        if effective_amount is not None:
            sheet.write(row_offset, 4, float(effective_amount), amount_style)
        sheet.write(row_offset, 5, "2026-11")
        if note:
            sheet.write(row_offset, 6, note)


def build_detail_workbook(path: Path) -> None:
    workbook = xlwt.Workbook(encoding="utf-8")
    _write_detail_sheet(workbook, "理赔明细", amounts=None)
    _write_detail_sheet(workbook, "同名对照", amounts=MIRROR_AMOUNTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(path))


def build_correction_workbook(path: Path) -> None:
    workbook = xlwt.Workbook(encoding="utf-8")
    sheet = workbook.add_sheet("跨月更正", cell_overwrite_ok=True)
    header_style = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour gray25")
    amount_style = xlwt.easyxf(num_format_str="0.00")
    for column, header in enumerate(CORRECTION_HEADERS):
        sheet.write(0, column, header, header_style)
    for row_offset, row in enumerate(CORRECTION_ROWS, start=1):
        for column, value in enumerate(row):
            if column == 6:
                sheet.write(row_offset, column, float(value), amount_style)
            else:
                sheet.write(row_offset, column, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(path))


def main() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    first = FIXTURE_DIR / "claims_202611_first.xls"
    recollect = FIXTURE_DIR / "claims_202611_recollect.xls"
    correction = FIXTURE_DIR / "correction_202612.xls"

    build_detail_workbook(first)
    shutil.copyfile(first, recollect)
    build_correction_workbook(correction)

    print(f"wrote {first}")
    print(f"wrote {recollect} (byte-identical re-collection)")
    print(f"wrote {correction}")


if __name__ == "__main__":
    main()
