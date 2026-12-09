"""不启动 Excel 直接读回保存的 XLSX：数值（含公式缓存值）、大纲属性、内部链接。

仅用标准库 zipfile + ElementTree，供下游系统与校验脚本使用。
"""

import re
import zipfile
import xml.etree.ElementTree as ET

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

_COL_RE = re.compile(r"([A-Z]+)(\d+)")


def col_to_index(letters):
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1


def split_ref(ref):
    match = _COL_RE.fullmatch(ref)
    return col_to_index(match.group(1)), int(match.group(2))


class Row:
    def __init__(self, index, cells, level, hidden, collapsed):
        self.index = index          # 0 基
        self.cells = cells          # {列号(0 基): 值}
        self.level = level
        self.hidden = hidden
        self.collapsed = collapsed

    def get(self, col, default=None):
        return self.cells.get(col, default)


class Sheet:
    def __init__(self, name):
        self.name = name
        self.rows = {}              # {行号(0 基): Row}
        self.hyperlinks = []        # [{"ref": "N4", "location": "'跨部门调拨'!A5"}]

    def cell(self, row, col, default=None):
        r = self.rows.get(row)
        return r.get(col, default) if r is not None else default

    def sorted_rows(self):
        return [self.rows[i] for i in sorted(self.rows)]


def _shared_strings(zf):
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings = []
    for si in root.findall(f"{MAIN}si"):
        strings.append("".join(t.text or "" for t in si.iter(f"{MAIN}t")))
    return strings


def _cell_value(cell, shared):
    ctype = cell.get("t")
    v = cell.find(f"{MAIN}v")
    if ctype == "s":
        return shared[int(v.text)] if v is not None else None
    if ctype == "str":
        return v.text if v is not None else None
    if ctype == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{MAIN}t"))
    if v is None or v.text is None:
        return None
    number = float(v.text)
    return int(number) if number.is_integer() else number


def _parse_sheet(zf, target, shared):
    if not target.startswith("xl/"):
        target = "xl/" + target
    root = ET.fromstring(zf.read(target))
    sheet = Sheet(target)
    for row_el in root.iter(f"{MAIN}row"):
        index = int(row_el.get("r")) - 1
        cells = {}
        for cell in row_el.findall(f"{MAIN}c"):
            ref = cell.get("r")
            col, _ = split_ref(ref)
            value = _cell_value(cell, shared)
            if value is not None:
                cells[col] = value
        sheet.rows[index] = Row(
            index,
            cells,
            level=int(row_el.get("outlineLevel", 0)),
            hidden=row_el.get("hidden") in ("1", "true"),
            collapsed=row_el.get("collapsed") in ("1", "true"),
        )
    links_el = root.find(f"{MAIN}hyperlinks")
    if links_el is not None:
        for link in links_el.findall(f"{MAIN}hyperlink"):
            sheet.hyperlinks.append(
                {"ref": link.get("ref"), "location": link.get("location")}
            )
    return sheet


def load_workbook(path):
    """返回 {工作表名: Sheet}。公式单元格取保存时的缓存值。"""
    zf = zipfile.ZipFile(path)
    shared = _shared_strings(zf)
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {
        rel.get("Id"): rel.get("Target")
        for rel in rels_root
        if rel.tag.endswith("Relationship")
    }
    sheets = {}
    for sheet_el in wb_root.iter(f"{MAIN}sheet"):
        name = sheet_el.get("name")
        target = targets[sheet_el.get(REL_ID)]
        sheet = _parse_sheet(zf, target, shared)
        sheet.name = name
        sheets[name] = sheet
    zf.close()
    return sheets
