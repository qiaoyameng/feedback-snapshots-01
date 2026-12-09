"""Read-only verification helpers for generated XLSX files.

The tests deliberately inspect the saved workbook rather than the in-memory
model.  They check three things an auditor would check: the cached formula
values, the chart's cached points, and the original evidence rows.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"

EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)


def excel_serial(at: datetime) -> float:
    """Convert an aware instant to the UTC Excel serial used by our sheets."""
    delta = at.astimezone(timezone.utc) - EXCEL_EPOCH
    return delta.days + delta.seconds / 86400 + delta.microseconds / 86400e6


@dataclass
class Cell:
    ref: str
    value: Optional[str]
    formula: Optional[str]
    type: Optional[str]


@dataclass
class Sheet:
    name: str
    path: str
    cells: Dict[str, Cell]

    def text(self, ref: str) -> str:
        cell = self.cells[ref]
        return "" if cell.value is None else str(cell.value)

    def number(self, ref: str) -> float:
        return float(self.cells[ref].value)

    def formula(self, ref: str) -> str:
        return self.cells[ref].formula or ""


@dataclass
class ChartSeries:
    categories_ref: str
    values_ref: str
    points: Dict[int, Optional[float]]
    pt_count: int


def sheet_map(archive: zipfile.ZipFile) -> Dict[str, str]:
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {item.attrib["Id"]: item.attrib["Target"] for item in rels}
    result = {}
    for sheet in workbook.find(f"{MAIN}sheets"):
        name = sheet.attrib["name"]
        rid = sheet.attrib[f"{REL}id"]
        result[name] = "xl/" + targets[rid].lstrip("/")
    return result


def shared_strings(archive: zipfile.ZipFile) -> List[str]:
    """Decode the workbook shared-string table into display text."""
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
    values = []
    for item in root.findall(f"{MAIN}si"):
        pieces = [
            node.text or ""
            for node in item.iter()
            if node.tag in (f"{MAIN}t",)
        ]
        values.append("".join(pieces))
    return values


def read_sheet(
    archive: zipfile.ZipFile,
    path: str,
    name: str,
    strings: Optional[Sequence[str]] = None,
) -> Sheet:
    root = ET.fromstring(archive.read(path))
    cells: Dict[str, Cell] = {}
    for cell in root.find(f"{MAIN}sheetData").iter(f"{MAIN}c"):
        ref = cell.attrib.get("r")
        if not ref:
            continue
        formula = cell.find(f"{MAIN}f")
        value = cell.find(f"{MAIN}v")
        cell_type = cell.attrib.get("t")
        text = value.text if value is not None else None
        if cell_type == "s" and text is not None and strings is not None:
            text = strings[int(text)]
        cells[ref] = Cell(
            ref=ref,
            value=text,
            formula=formula.text if formula is not None else None,
            type=cell_type,
        )
    return Sheet(name=name, path=path, cells=cells)


def read_workbook(
    path: str,
) -> Tuple[zipfile.ZipFile, Dict[str, Sheet], Dict[str, str]]:
    archive = zipfile.ZipFile(path)
    mapping = sheet_map(archive)
    strings = shared_strings(archive)
    sheets = {
        name: read_sheet(archive, sheet_path, name, strings)
        for name, sheet_path in mapping.items()
    }
    return archive, sheets, mapping


def _parse_range(ref: str) -> Tuple[str, str, str]:
    sheet, cells = ref.rsplit("!", 1)
    return sheet.strip("'"), cells, cells


def chart_series(archive: zipfile.ZipFile, chart_path: str) -> List[ChartSeries]:
    root = ET.fromstring(archive.read(chart_path))
    result: List[ChartSeries] = []
    for series in root.iter(f"{CHART}ser"):
        cat = series.find(f"{CHART}cat")
        val = series.find(f"{CHART}val")
        if cat is None or val is None:
            continue
        cat_ref = cat.find(f"{CHART}numRef/{CHART}f")
        val_ref = val.find(f"{CHART}numRef/{CHART}f")
        if cat_ref is None or val_ref is None:
            cat_ref = cat.find(f"{CHART}strRef/{CHART}f")
            val_ref = val.find(f"{CHART}numRef/{CHART}f")
        cache = val.find(f"{CHART}numRef/{CHART}numCache")
        points: Dict[int, Optional[float]] = {}
        count = 0
        if cache is not None:
            count_el = cache.find(f"{CHART}ptCount")
            count = int(count_el.attrib["val"]) if count_el is not None else 0
            for point in cache.findall(f"{CHART}pt"):
                points[int(point.attrib["idx"])] = float(
                    point.find(f"{CHART}v").text
                )
        result.append(
            ChartSeries(
                categories_ref=cat_ref.text or "",
                values_ref=val_ref.text or "",
                points=points,
                pt_count=count,
            )
        )
    return result


def worksheet_charts(archive: zipfile.ZipFile, sheet_path: str) -> List[str]:
    rel_path = (
        sheet_path.rsplit("/", 1)[0]
        + "/_rels/"
        + sheet_path.rsplit("/", 1)[1]
        + ".rels"
    )
    if rel_path not in archive.namelist():
        return []
    root = ET.fromstring(archive.read(rel_path))
    drawings = [
        rel.attrib["Target"]
        for rel in root
        if rel.attrib["Target"].endswith(".xml")
        and "drawing" in rel.attrib["Target"]
    ]
    charts: List[str] = []
    for drawing in drawings:
        drawing_path = "xl/drawings/" + drawing.rsplit("/", 1)[-1]
        drawing_rel = (
            "xl/drawings/_rels/" + drawing.rsplit("/", 1)[-1] + ".rels"
        )
        if drawing_rel not in archive.namelist():
            continue
        drawing_root = ET.fromstring(archive.read(drawing_rel))
        for rel in drawing_root:
            target = rel.attrib["Target"]
            if "charts/" in target:
                charts.append("xl/charts/" + target.rsplit("/", 1)[-1])
    return charts


def rows(sheet: Sheet, first_row: int, last_row: int, cols: Sequence[str]) -> List[Dict[str, Cell]]:
    found = []
    for row in range(first_row, last_row + 1):
        entry = {}
        for col in cols:
            cell = sheet.cells.get(f"{col}{row}")
            if cell is not None:
                entry[col] = cell
        if entry:
            found.append(entry)
    return found


def sheet_names(path: str) -> List[str]:
    archive = zipfile.ZipFile(path)
    return list(sheet_map(archive))


def chart_pairs(path: str) -> Dict[str, List[ChartSeries]]:
    archive = zipfile.ZipFile(path)
    result = {}
    for name, sheet_path in sheet_map(archive).items():
        charts = worksheet_charts(archive, sheet_path)
        if charts:
            result[name] = [
                series
                for chart in charts
                for series in chart_series(archive, chart)
            ]
    return result


def formula_cells(path: str) -> Dict[str, Dict[str, str]]:
    archive = zipfile.ZipFile(path)
    result = {}
    for name, sheet_path in sheet_map(archive).items():
        sheet = read_sheet(archive, sheet_path, name)
        formulas = {
            ref: cell.formula
            for ref, cell in sheet.cells.items()
            if cell.formula
        }
        if formulas:
            result[name] = formulas
    return result


def named_ranges(path: str) -> Dict[str, str]:
    archive = zipfile.ZipFile(path)
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    names = {}
    defined = workbook.find(f"{MAIN}definedNames")
    if defined is None:
        return names
    for item in defined:
        name = item.attrib.get("name", "")
        if name.startswith("_xlnm"):
            continue
        names[name] = item.text or ""
    return names


def internal_links(path: str) -> Dict[str, List[Tuple[str, str]]]:
    """Return every internal hyperlink as (sheet, target location)."""
    archive = zipfile.ZipFile(path)
    result = {}
    for name, sheet_path in sheet_map(archive).items():
        root = ET.fromstring(archive.read(sheet_path))
        links = root.find(f"{MAIN}hyperlinks")
        entries = []
        if links is not None:
            for link in links:
                location = link.attrib.get("location", "")
                if location:
                    entries.append((link.attrib.get("ref", ""), location))
        result[name] = entries
    return result


def external_links_preserved(path: str) -> bool:
    """Every internal link should point at a sheet that actually exists."""
    archive = zipfile.ZipFile(path)
    known = set(sheet_map(archive))
    for name, sheet_path in sheet_map(archive).items():
        root = ET.fromstring(archive.read(sheet_path))
        links = root.find(f"{MAIN}hyperlinks")
        if links is None:
            continue
        for link in links:
            location = link.attrib.get("location", "")
            if "!" not in location:
                continue
            target = location.split("!", 1)[0].strip("'")
            if target not in known:
                return False
    return True


def evidence_ids(path: str, sheet: str, column: str, start: int, end: int) -> List[str]:
    archive, sheets, _ = read_workbook(path)
    result = []
    for row in range(start, end + 1):
        cell = sheets[sheet].cells.get(f"{column}{row}")
        if cell and cell.value:
            result.append(cell.value)
    return result
