"""生成器公共框架：路径、地址工具、规格收集与样式。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import xlsxwriter

import fee_data as fd

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "deliverables"
AUDIT_DIR = ROOT / "audit"
OUT_DIR.mkdir(parents=True, exist_ok=True)
AUDIT_DIR.mkdir(parents=True, exist_ok=True)


def col_letter(col1: int) -> str:
    letters = ""
    while col1 > 0:
        col1, rem = divmod(col1 - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def addr(row1: int, col1: int) -> str:
    return f"{col_letter(col1)}{row1}"


def qsheet(name: str) -> str:
    return f"'{name}'"


def internal_url(sheet: str, cell: str) -> str:
    return f"internal:{qsheet(sheet)}!{cell}"


def external_url(book: str, sheet: str, cell: str) -> str:
    return f"external:{book}#{qsheet(sheet)}!{cell}"


class Spec:
    """收集链接与数值检查规格，供独立校验器逐项复核。"""

    def __init__(self) -> None:
        self.links: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.meta: dict[str, Any] = {
            "task_id": fd.TASK_ID,
            "build_date": fd.BUILD_DATE,
            "books": [fd.OLD_BOOK, fd.NEW_BOOK, fd.DIFF_BOOK],
        }

    def add_link(self, **record: Any) -> str:
        link_id = f"L{len(self.links) + 1:04d}"
        record["link_id"] = link_id
        self.links.append(record)
        return link_id

    def add_check(self, book: str, sheet: str, cell: str, expected: Any,
                  kind: str = "number") -> None:
        if isinstance(expected, float):
            expected = round(expected, 6)
        self.checks.append({
            "book": book, "sheet": sheet, "cell": cell,
            "expected": expected, "kind": kind,
        })

    def dump(self) -> Path:
        path = AUDIT_DIR / "verification_spec.json"
        path.write_text(json.dumps(
            {"meta": self.meta, "links": self.links, "checks": self.checks},
            ensure_ascii=False, indent=2), encoding="utf-8")
        return path


class Book:
    """单个 XlsxWriter 工作簿的薄封装，所有写入同步登记核验规格。"""

    def __init__(self, spec: Spec, filename: str) -> None:
        self.spec = spec
        self.filename = filename
        self.path = OUT_DIR / filename
        self.wb = xlsxwriter.Workbook(str(self.path))

    def sheet(self, name: str):
        return self.wb.add_worksheet(name)

    def fmt(self, **kwargs: Any):
        return self.wb.add_format(kwargs)

    def text(self, ws, row1: int, col1: int, value: str, fmt=None) -> None:
        ws.write_string(row1 - 1, col1 - 1, value, fmt)

    def num(self, ws, sheet_name: str, row1: int, col1: int, value: float,
            fmt=None, check: bool = True) -> None:
        ws.write_number(row1 - 1, col1 - 1, float(value), fmt)
        if check:
            self.spec.add_check(self.filename, sheet_name, addr(row1, col1),
                                 float(value), "number")

    def formula(self, ws, sheet_name: str, row1: int, col1: int, formula: str,
               cached: Any, fmt=None, check: bool = True) -> None:
        ws.write_formula(row1 - 1, col1 - 1, formula, fmt, cached)
        if check:
            kind = "text" if isinstance(cached, str) else "number"
            self.spec.add_check(self.filename, sheet_name, addr(row1, col1),
                                cached, kind)

    def link(self, ws, sheet_name: str, row1: int, col1: int, url: str,
             display: str, fmt=None, tip: Optional[str] = None,
             paper_id: Optional[str] = None, alloc_id: Optional[str] = None,
             target_book: Optional[str] = None, target_sheet: Optional[str] = None,
             target_cell: Optional[str] = None, expected: Any = None) -> str:
        ws.write_url(row1 - 1, col1 - 1, url, fmt, string=display, tip=tip)
        return self.spec.add_link(
            source_book=self.filename, source_sheet=sheet_name,
            source_cell=addr(row1, col1), url=url,
            paper_id=paper_id, alloc_id=alloc_id,
            target_book=target_book, target_sheet=target_sheet,
            target_cell=target_cell, expected=expected)

    def close(self) -> None:
        self.wb.close()


def make_formats(book: Book) -> dict[str, Any]:
    """三个工作簿共用的样式集合。"""
    return {
        "title": book.fmt(bold=True, font_size=14, font_color="#1F3864"),
        "subtitle": book.fmt(italic=True, font_size=9, font_color="#595959",
                              text_wrap=True),
        "group_old": book.fmt(bold=True, font_color="white", bg_color="#305496",
                              align="center", valign="vcenter", border=1,
                              text_wrap=True),
        "group_new": book.fmt(bold=True, font_color="white", bg_color="#548235",
                              align="center", valign="vcenter", border=1,
                              text_wrap=True),
        "group_bridge": book.fmt(bold=True, font_color="white", bg_color="#BF8F00",
                                 align="center", valign="vcenter", border=1,
                                 text_wrap=True),
        "header": book.fmt(bold=True, bg_color="#D9E1F2", align="center",
                           valign="vcenter", border=1, text_wrap=True),
        "header_green": book.fmt(bold=True, bg_color="#E2EFDA", align="center",
                                 valign="vcenter", border=1, text_wrap=True),
        "header_amber": book.fmt(bold=True, bg_color="#FFF2CC", align="center",
                                 valign="vcenter", border=1, text_wrap=True),
        "cell": book.fmt(valign="vcenter", border=1, text_wrap=True),
        "cell_center": book.fmt(align="center", valign="vcenter", border=1,
                                text_wrap=True),
        "cell_num": book.fmt(num_format="#,##0", align="right", valign="vcenter",
                              border=1),
        "cell_money": book.fmt(num_format="#,##0.00", align="right",
                               valign="vcenter", border=1),
        "cell_rate": book.fmt(num_format="0.0000", align="right",
                              valign="vcenter", border=1),
        "cell_rate2": book.fmt(num_format="0.00", align="right",
                               valign="vcenter", border=1),
        "total": book.fmt(bold=True, bg_color="#F2F2F2", border=1),
        "total_num": book.fmt(bold=True, bg_color="#F2F2F2", num_format="#,##0",
                              align="right", border=1),
        "total_money": book.fmt(bold=True, bg_color="#F2F2F2",
                                num_format="#,##0.00", align="right", border=1),
        "link": book.fmt(font_color="#0563C1", underline=1, valign="vcenter",
                         border=1, text_wrap=True),
        "link_plain": book.fmt(font_color="#0563C1", underline=1),
        "warn": book.fmt(bold=True, font_color="#C00000", bg_color="#FCE4D6",
                         border=1, text_wrap=True, valign="vcenter"),
        "ok": book.fmt(bold=True, font_color="#375623", bg_color="#E2EFDA",
                        border=1, text_wrap=True, valign="vcenter"),
        "input": book.fmt(bg_color="#FFF2CC", border=1, align="center",
                          bold=True, num_format="#,##0"),
        "input_money": book.fmt(bg_color="#FFF2CC", border=1, align="center",
                                bold=True, num_format="#,##0.00"),
        "label": book.fmt(bold=True, valign="vcenter", text_wrap=True),
        "note": book.fmt(font_size=9, font_color="#595959", text_wrap=True,
                         valign="top"),
        "mono": book.fmt(font_name="Menlo", font_size=9, valign="vcenter",
                         border=1, text_wrap=True),
    }
