"""仅用标准库读取 xlsx 的轻量工具。

* :func:`read_sheet_grid` 供离线读取端/校验脚本直接取公式缓存值与文本，
  不依赖 openpyxl / Excel；
* :func:`iter_sheet_rows` 以 iterparse 流式产出大行工作簿的行，供十万资格
  更正基准在有限内存内“装入工作簿”。
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any, Iterator

import xml.etree.ElementTree as ET

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _col_to_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref)
    if not letters:
        return 0
    index = 0
    for char in letters.group(1):
        index = index * 26 + (ord(char) - 64)
    return index - 1


def list_sheet_paths(zf: zipfile.ZipFile) -> dict[str, str]:
    """返回 {工作表名: zip 内 worksheet 路径}。"""
    workbook_xml = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_xml = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target: dict[str, str] = {}
    for rel in rels_xml:
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target", "")
        if rid:
            if target.startswith("/"):
                target = target.lstrip("/")
            elif not target.startswith("xl/"):
                target = "xl/" + target
            rid_to_target[rid] = target

    result: dict[str, str] = {}
    for sheet in workbook_xml.iter(f"{{{MAIN_NS}}}sheet"):
        name = sheet.attrib.get("name", "")
        rid = sheet.attrib.get(f"{{{OFFICE_REL_NS}}}id") or sheet.attrib.get("r:id")
        if rid and rid in rid_to_target:
            result[name] = rid_to_target[rid]
    return result


def read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        stream = zf.open("xl/sharedStrings.xml")
    except KeyError:
        return []
    strings: list[str] = []
    for _event, element in ET.iterparse(stream, events=("end",)):
        if element.tag == f"{{{MAIN_NS}}}si":
            texts = [node.text or "" for node in element.iter(f"{{{MAIN_NS}}}t")]
            strings.append("".join(texts))
            element.clear()
    return strings


def _cell_value(cell: ET.Element, shared: list[str]) -> Any:
    cell_type = cell.attrib.get("t")
    value_node = cell.find(f"{{{MAIN_NS}}}v")
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(f"{{{MAIN_NS}}}t"))
    if value_node is None:
        return None
    raw = value_node.text
    if raw is None:
        return None
    if cell_type == "s":
        try:
            return shared[int(raw)]
        except (IndexError, ValueError):
            return raw
    if cell_type == "b":
        return raw == "1"
    if cell_type in ("str", "e"):
        return raw
    try:
        number = float(raw)
        if number.is_integer():
            return int(number)
        return number
    except ValueError:
        return raw


def read_sheet_grid(path: str | Path, sheet_name: str) -> dict[tuple[int, int], Any]:
    """读取指定工作表，返回 {(0-based 行, 0-based 列): 缓存值}。

    公式单元格返回其 ``<v>`` 缓存结果（与 Excel/openpyxl data_only 同义）。
    """
    with zipfile.ZipFile(path) as zf:
        sheets = list_sheet_paths(zf)
        if sheet_name not in sheets:
            raise KeyError(f"工作表 {sheet_name!r} 不存在；现有：{list(sheets)}")
        shared = read_shared_strings(zf)
        grid: dict[tuple[int, int], Any] = {}
        with zf.open(sheets[sheet_name]) as stream:
            for _event, row in ET.iterparse(stream, events=("end",)):
                if row.tag != f"{{{MAIN_NS}}}row":
                    continue
                row_index = int(row.attrib.get("r", "1")) - 1
                for cell in row:
                    if cell.tag != f"{{{MAIN_NS}}}c":
                        continue
                    ref = cell.attrib.get("r", "")
                    col_index = _col_to_index(ref) if ref else 0
                    grid[(row_index, col_index)] = _cell_value(cell, shared)
                row.clear()
        return grid


def read_workbook_grids(path: str | Path) -> dict[str, dict[tuple[int, int], Any]]:
    with zipfile.ZipFile(path) as zf:
        sheets = list_sheet_paths(zf)
        shared = read_shared_strings(zf)
        grids: dict[str, dict[tuple[int, int], Any]] = {}
        for name, sheet_path in sheets.items():
            grid: dict[tuple[int, int], Any] = {}
            with zf.open(sheet_path) as stream:
                for _event, row in ET.iterparse(stream, events=("end",)):
                    if row.tag != f"{{{MAIN_NS}}}row":
                        continue
                    row_index = int(row.attrib.get("r", "1")) - 1
                    for cell in row:
                        if cell.tag != f"{{{MAIN_NS}}}c":
                            continue
                        ref = cell.attrib.get("r", "")
                        col_index = _col_to_index(ref) if ref else 0
                        grid[(row_index, col_index)] = _cell_value(cell, shared)
                    row.clear()
            grids[name] = grid
        return grids


def iter_sheet_rows(
    path: str | Path, sheet_name: str
) -> Iterator[tuple[int, list[Any]]]:
    """流式逐行产出 (Excel 行号 1-based, 按列对齐的值列表，缺失列补 None)。"""
    with zipfile.ZipFile(path) as zf:
        sheets = list_sheet_paths(zf)
        if sheet_name not in sheets:
            raise KeyError(f"工作表 {sheet_name!r} 不存在；现有：{list(sheets)}")
        shared = read_shared_strings(zf)
        with zf.open(sheets[sheet_name]) as stream:
            for _event, row in ET.iterparse(stream, events=("end",)):
                if row.tag != f"{{{MAIN_NS}}}row":
                    continue
                row_number = int(row.attrib.get("r", "0") or "0")
                cells: dict[int, Any] = {}
                max_col = -1
                for cell in row:
                    if cell.tag != f"{{{MAIN_NS}}}c":
                        continue
                    ref = cell.attrib.get("r", "")
                    col_index = _col_to_index(ref) if ref else 0
                    cells[col_index] = _cell_value(cell, shared)
                    max_col = max(max_col, col_index)
                values = [cells.get(col) for col in range(max_col + 1)]
                yield row_number, values
                row.clear()


def sheet_names(path: str | Path) -> list[str]:
    with zipfile.ZipFile(path) as zf:
        return list(list_sheet_paths(zf).keys())
