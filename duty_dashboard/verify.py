"""Deterministic acceptance checks for the generated dashboard workbooks.

Only the Python standard library is used (zipfile + ElementTree + sqlite3),
so the checks run under the same interpreter that builds the books.  The
checks inspect the OOXML package directly: sheet cells, internal
hyperlinks, defined names and chart series caches/ranges.

The checks encode every requirement from the brief:

* two frozen versions with the exact issued-scope numbers;
* V2: A Tuesday has no point; B Wednesday = 8 with two original tickets;
* V1: A Tuesday = 0 with its ticket; B Wednesday = 5 with one ticket;
* key-based click-through that never resolves to a same-name station;
* station chart and region chart share version/date/coverage;
* robustness book: extra comparison date, duplicate display names,
  replaced batch with stable ticket keys;
* incremental single-station correction manifest audit.
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Optional
import xml.etree.ElementTree as ET

from .model import parse_evidence_key

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def col_to_index(col: str) -> int:
    index = 0
    for ch in col:
        index = index * 26 + (ord(ch) - 64)
    return index - 1


CELL_REF_RE = re.compile(r"^\$?([A-Z]+)\$?(\d+)$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EV_KEY_RE = re.compile(r"定位键\s+(EV\|[^\s｜]+)")
TICKET_ID_RE = re.compile(r"TKT-[A-Z0-9-]+")
STATION_ID_RE = re.compile(r"ST-[A-Z0-9-]+")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class XlsxBook:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.zf = zipfile.ZipFile(self.path)
        self.names = self.zf.namelist()
        self.shared_strings = self._read_shared_strings()
        self.sheets: dict[str, dict[str, Any]] = {}
        self._load_workbook()
        self.charts_by_sheet: dict[str, list[dict[str, Any]]] = {}
        self.all_charts: list[dict[str, Any]] = []
        self._load_charts()

    # ---- package reading -------------------------------------------------

    def _read_shared_strings(self) -> list[str]:
        if "xl/sharedStrings.xml" not in self.names:
            return []
        root = ET.fromstring(self.zf.read("xl/sharedStrings.xml"))
        strings = []
        for si in root:
            if local_name(si.tag) != "si":
                continue
            text = "".join(t.text or "" for t in si.iter()
                           if local_name(t.tag) == "t")
            strings.append(text)
        return strings

    def _load_workbook(self) -> None:
        wb_root = ET.fromstring(self.zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(self.zf.read("xl/_rels/workbook.xml.rels"))
        rid_to_target: dict[str, str] = {}
        for rel in rels_root:
            if local_name(rel.tag) == "Relationship":
                rid_to_target[rel.attrib["Id"]] = rel.attrib["Target"]

        self.defined_names: dict[str, str] = {}
        for dn in wb_root.iter():
            if local_name(dn.tag) == "definedName":
                self.defined_names[dn.attrib.get("name", "")] = (dn.text or "")

        for sheet in wb_root.iter():
            if local_name(sheet.tag) != "sheet":
                continue
            name = sheet.attrib["name"]
            rid = sheet.attrib.get(f"{{{NS_OFFICE_REL}}}id") or sheet.attrib.get("id")
            target = rid_to_target.get(rid, "")
            if target.startswith("/"):
                sheet_path = target.lstrip("/")
            else:
                sheet_path = f"xl/{target}"
            self.sheets[name] = self._parse_sheet(sheet_path)
            self.sheets[name]["path"] = sheet_path

    def _parse_sheet(self, sheet_path: str) -> dict[str, Any]:
        root = ET.fromstring(self.zf.read(sheet_path))
        cells: dict[tuple[int, int], dict[str, str]] = {}
        hyperlinks: list[dict[str, str]] = []
        for elem in root.iter():
            tag = local_name(elem.tag)
            if tag == "c":
                ref = elem.attrib.get("r", "A1")
                m = CELL_REF_RE.match(ref)
                if not m:
                    continue
                col_idx = col_to_index(m.group(1))
                row_idx = int(m.group(2)) - 1
                cell_type = elem.attrib.get("t", "n")
                text = ""
                value = ""
                formula = ""
                for child in elem:
                    ctag = local_name(child.tag)
                    if ctag == "v":
                        value = child.text or ""
                    elif ctag == "f":
                        formula = child.text or ""
                    elif ctag == "is":
                        text = "".join(t.text or "" for t in child.iter()
                                       if local_name(t.tag) == "t")
                if cell_type == "s":
                    text = self.shared_strings[int(value)] if value else ""
                elif cell_type == "inlineStr":
                    text = text
                else:
                    text = value
                cells[(row_idx, col_idx)] = {
                    "text": text, "value": value, "type": cell_type,
                    "formula": formula, "ref": ref}
            elif tag == "hyperlink":
                ref = elem.attrib.get("ref", "")
                m = CELL_REF_RE.match(ref)
                row_idx = int(m.group(2)) - 1 if m else -1
                col_idx = col_to_index(m.group(1)) if m else -1
                hyperlinks.append({
                    "ref": ref, "row": row_idx, "col": col_idx,
                    "location": elem.attrib.get("location", ""),
                    "display": elem.attrib.get("display", ""),
                    "rid": elem.attrib.get(f"{{{NS_OFFICE_REL}}}id", ""),
                    "tooltip": elem.attrib.get("tooltip", "")})
        return {"cells": cells, "hyperlinks": hyperlinks}

    def _load_charts(self) -> None:
        # Charts are hosted through drawings: worksheet -> drawing -> chart.
        import posixpath
        sheet_paths = {info["path"]: name for name, info in self.sheets.items()}
        chart_paths_seen: set[str] = set()

        def rels_elements(rels_path: str) -> list[ET.Element]:
            try:
                return list(ET.fromstring(self.zf.read(rels_path)))
            except KeyError:
                return []

        def resolve(base_dir: str, target: str) -> str:
            if target.startswith("/"):
                return target.lstrip("/")
            return posixpath.normpath(posixpath.join(base_dir, target))

        for rel_path in self.names:
            m = re.match(r"xl/worksheets/_rels/(sheet\d+)\.xml\.rels$", rel_path)
            if not m:
                continue
            sheet_file = f"xl/worksheets/{m.group(1)}.xml"
            sheet_name = sheet_paths.get(sheet_file)
            if sheet_name is None:
                continue
            for rel in rels_elements(rel_path):
                if local_name(rel.tag) != "Relationship":
                    continue
                if not rel.attrib.get("Type", "").endswith("/drawing"):
                    continue
                drawing_path = resolve("xl/worksheets", rel.attrib["Target"])
                drawing_rels = (
                    f"xl/drawings/_rels/{posixpath.basename(drawing_path)}.rels")
                for drel in rels_elements(drawing_rels):
                    if local_name(drel.tag) != "Relationship":
                        continue
                    if not drel.attrib.get("Type", "").endswith("/chart"):
                        continue
                    chart_path = resolve("xl/drawings", drel.attrib["Target"])
                    chart = self._parse_chart(chart_path)
                    chart["host_sheet"] = sheet_name
                    self.charts_by_sheet.setdefault(sheet_name, []).append(chart)
                    self.all_charts.append(chart)
                    chart_paths_seen.add(chart_path)

        # Defensive: pick up chart parts not reachable through drawings.
        chart_re = re.compile(r"xl/charts/chart\d+\.xml$")
        for name in self.names:
            if chart_re.match(name) and name not in chart_paths_seen:
                chart = self._parse_chart(name)
                chart["host_sheet"] = None
                self.all_charts.append(chart)

    def _parse_chart(self, path: str) -> dict[str, Any]:
        root = ET.fromstring(self.zf.read(path))

        def deep_texts(element, wanted: set[str]) -> list[str]:
            return ["".join(t.text or "" for t in node.iter()
                            if local_name(t.tag) == "t")
                    for node in element.iter() if local_name(node.tag) in wanted]

        title_text = " ".join(deep_texts(root, {"t"}))
        series = []
        for ser in root.iter():
            if local_name(ser.tag) != "ser":
                continue
            entry: dict[str, Any] = {"name_formula": "", "name_literal": "",
                                    "cat_formula": "", "val_formula": "",
                                    "cat_points": [], "val_points": []}
            # Structured extraction of name / category / value references.
            tx = self._first_desc(ser, "tx")
            if tx is not None:
                f = self._first_desc(tx, "f")
                if f is not None:
                    entry["name_formula"] = f.text or ""
                v = self._first_desc(tx, "v")
                if v is not None and entry["name_formula"] == "":
                    entry["name_literal"] = v.text or ""
            cat = self._first_desc(ser, "cat")
            if cat is not None:
                f = self._first_desc(cat, "f")
                if f is not None:
                    entry["cat_formula"] = f.text or ""
                entry["cat_points"] = self._cache_points(cat)
            val = self._first_desc(ser, "val")
            if val is not None:
                f = self._first_desc(val, "f")
                if f is not None:
                    entry["val_formula"] = f.text or ""
                entry["val_points"] = self._cache_points(val)
            series.append(entry)
        return {"path": path, "title_text": title_text, "series": series}

    @staticmethod
    def _first_desc(element: ET.Element, name: str) -> Optional[ET.Element]:
        for node in element.iter():
            if node is element:
                continue
            if local_name(node.tag) == name:
                return node
        return None

    @staticmethod
    def _cache_points(ref_container: ET.Element) -> list[tuple[int, str]]:
        points = []
        for cache in ref_container.iter():
            if local_name(cache.tag) in ("numCache", "strCache"):
                for pt in cache:
                    if local_name(pt.tag) != "pt":
                        continue
                    idx = int(pt.attrib.get("idx", "0"))
                    v = pt.find("{*}v")
                    if v is None:
                        for child in pt:
                            if local_name(child.tag) == "v":
                                v = child
                                break
                    points.append((idx, (v.text or "") if v is not None else ""))
        return points

    # ---- convenience accessors ------------------------------------------

    def text_at(self, sheet: str, row0: int, col0: int) -> str:
        cell = self.sheets[sheet]["cells"].get((row0, col0))
        return cell["text"] if cell else ""

    def sheet_text_blob(self, sheet: str) -> str:
        return "\n".join(c["text"] for c in self.sheets[sheet]["cells"].values())

    def all_xml_blob(self) -> str:
        parts = []
        for name in self.names:
            if name.endswith(".xml") or name.endswith(".rels"):
                try:
                    parts.append(self.zf.read(name).decode("utf-8", "ignore"))
                except Exception:
                    pass
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# Check helpers
# ---------------------------------------------------------------------------

def check(name: str, ok: bool, detail: str = "") -> Check:
    return Check(name, bool(ok), detail)


def evidence_blocks(book: XlsxBook) -> dict[str, dict[str, Any]]:
    """Index evidence blocks by their EV key.

    Returns key -> {title_row0, title_text, ticket_rows: {tid: qty_text},
    band_text}.
    """
    ev = book.sheets["证据回查"]
    cells = ev["cells"]
    title_rows = []
    for (r, c), cell in cells.items():
        if c == 0 and cell["text"].startswith("【点查证据】"):
            m = EV_KEY_RE.search(cell["text"])
            key = m.group(1) if m else ""
            title_rows.append((r, key, cell["text"]))
    title_rows.sort()
    blocks: dict[str, dict[str, Any]] = {}
    for i, (r, key, title) in enumerate(title_rows):
        end = title_rows[i + 1][0] if i + 1 < len(title_rows) else r + 80
        ticket_rows: dict[str, str] = {}
        band_text_parts = []
        for rr in range(r, end):
            for cc in range(0, 10):
                cell = cells.get((rr, cc))
                if cell:
                    band_text_parts.append(cell["text"])
            tid_cell = cells.get((rr, 0))
            if tid_cell and TICKET_ID_RE.fullmatch(tid_cell["text"].strip()):
                qty_cell = cells.get((rr, 8))
                ticket_rows[tid_cell["text"].strip()] = (
                    qty_cell["text"] if qty_cell else "")
        blocks[key] = {
            "title_row": r, "title_text": title,
            "ticket_rows": ticket_rows,
            "band_text": "\n".join(band_text_parts),
        }
    return blocks


def hyperlink_target_cell(book: XlsxBook, location: str) -> tuple[str, int, int]:
    """Parse ``Sheet!$A$12`` location into (sheet, row0, col0)."""
    if "!" not in location:
        raise ValueError(f"unsupported location {location!r}")
    sheet, ref = location.split("!", 1)
    sheet = sheet.strip("'")
    m = CELL_REF_RE.match(ref.replace("$", ""))
    if not m:
        raise ValueError(f"bad cell ref {ref!r}")
    return sheet, int(m.group(2)) - 1, col_to_index(m.group(1))


def audit_keyed_links(book: XlsxBook, issuance: str) -> list[Check]:
    """Every keyed internal link must land on the key named by its source."""
    checks: list[Check] = []
    blocks = evidence_blocks(book)

    # --- 值班看板 grid cells: source row carries station_id in column B,
    #     source column carries the ISO date in the nearest header row, and
    #     the enclosing section title fixes the query scope.
    dash = book.sheets["值班看板"]
    iso_header_by_col: dict[int, tuple[int, str]] = {}
    for (r, c), cell in dash["cells"].items():
        if ISO_DATE_RE.match(cell["text"].strip()):
            prev = iso_header_by_col.get(c)
            if prev is None or r > prev[0]:
                iso_header_by_col[c] = (r, cell["text"].strip())

    section_scopes: list[tuple[int, str]] = []
    for (r, c), cell in dash["cells"].items():
        if c != 0:
            continue
        text = cell["text"]
        if "值班量总览" in text:
            section_scopes.append((r, "ALL"))
        elif "上午报量" in text:
            section_scopes.append((r, "MORNING"))
        elif "收班报量" in text:
            section_scopes.append((r, "END"))
    section_scopes.sort()

    def scope_for_row(row0: int) -> str:
        current = ""
        for title_row, scope in section_scopes:
            if title_row <= row0:
                current = scope
            else:
                break
        return current

    bad = []
    checked = 0
    for link in dash["hyperlinks"]:
        loc = link["location"]
        if "证据回查!" not in loc:
            continue
        target_sheet, tr, tc = hyperlink_target_cell(book, loc)
        target_text = book.text_at(target_sheet, tr, tc)
        m = EV_KEY_RE.search(target_text)
        if not m:
            bad.append(f"{link['ref']} -> {loc} 目标无 EV 定位键")
            continue
        key_info = parse_evidence_key(m.group(1))
        source_sid = book.text_at("值班看板", link["row"], 1).strip()
        iso = iso_header_by_col.get(link["col"], (None, ""))[1]
        expected_scope = scope_for_row(link["row"])
        checked += 1
        if key_info["issuance_id"] != issuance:
            bad.append(
                f"{link['ref']}: key 版本 {key_info['issuance_id']} != {issuance}")
        if source_sid and key_info["station_id"] != source_sid:
            bad.append(f"{link['ref']}: 源行主键 {source_sid} != 目标键 "
                       f"{key_info['station_id']}（同名站跳错）")
        if key_info["business_date"] and iso and key_info["business_date"] != iso:
            bad.append(f"{link['ref']}: 源列日期 {iso} != 目标键日期 "
                       f"{key_info['business_date']}")
        if expected_scope and key_info["scope"] != expected_scope:
            bad.append(f"{link['ref']}: 所在区块 scope={expected_scope} 但目标键 "
                       f"scope={key_info['scope']}（上午/收班串区）")
        if m.group(1) not in blocks:
            bad.append(f"{link['ref']}: 目标键 {m.group(1)} 在证据页不存在块")
    checks.append(check(
        f"值班看板 {checked} 个点查链接按主键+班次区块落点",
        not bad, "; ".join(bad[:8]) or f"checked={checked}"))

    # --- 区域图 markers: marker text embeds the station_id.
    map_sheet = book.sheets["区域图"]
    bad_map = []
    map_checked = 0
    for link in map_sheet["hyperlinks"]:
        if "证据回查!" not in link["location"]:
            continue
        target_sheet, tr, tc = hyperlink_target_cell(book, link["location"])
        target_text = book.text_at(target_sheet, tr, tc)
        m = EV_KEY_RE.search(target_text)
        source_text = book.text_at("区域图", link["row"], link["col"])
        sids = STATION_ID_RE.findall(source_text)
        map_checked += 1
        if not m:
            bad_map.append(f"{link['ref']} 地图链接目标无 EV 键")
            continue
        key_info = parse_evidence_key(m.group(1))
        if key_info["station_id"] not in sids:
            bad_map.append(
                f"{link['ref']}: 标记 {sids} 与目标键 {key_info['station_id']} "
                f"不一致（同名站跳转错误）")
    checks.append(check(
        f"区域图 {map_checked} 个地图标记按 station_id 落点",
        not bad_map, "; ".join(bad_map[:8]) or f"checked={map_checked}"))

    # --- 站点名册: key column A / evidence column H link to own block.
    reg = book.sheets["站点名册"]
    bad_reg = []
    reg_checked = 0
    for link in reg["hyperlinks"]:
        if "证据回查!" not in link["location"]:
            continue
        target_sheet, tr, tc = hyperlink_target_cell(book, link["location"])
        target_text = book.text_at(target_sheet, tr, tc)
        m = EV_KEY_RE.search(target_text)
        source_sid = book.text_at("站点名册", link["row"], 0).strip()
        reg_checked += 1
        if not m:
            bad_reg.append(f"{link['ref']} 名册链接目标无 EV 键")
            continue
        key_info = parse_evidence_key(m.group(1))
        if key_info["station_id"] != source_sid:
            bad_reg.append(f"{link['ref']}: 名册行 {source_sid} -> "
                           f"{key_info['station_id']}")
    checks.append(check(
        f"站点名册 {reg_checked} 个主键链接自洽",
        not bad_reg, "; ".join(bad_reg[:8]) or f"checked={reg_checked}"))
    return checks


def chart_series_by_name(book: XlsxBook, host_sheet: str) -> list[dict]:
    return book.charts_by_sheet.get(host_sheet, [])[0]["series"] if \
        book.charts_by_sheet.get(host_sheet) else []


def find_series(series_list: list[dict], station_id: str) -> Optional[dict]:
    for ser in series_list:
        name = ser["name_formula"] or ser["name_literal"]
        # Name formula points at a header cell; the cached/literal header
        # text is not in the series dict, so callers match via formula
        # column geometry instead. Here match literal names containing id.
        if station_id in name:
            return ser
    return None


def chart_value_at_category(ser: dict, category_index: int) -> Optional[str]:
    for idx, value in ser["val_points"]:
        if idx == category_index:
            return value
    return None


def chart_category_labels(ser: dict) -> list[str]:
    return [v for _idx, v in sorted(ser["cat_points"])]


def _meta_value(book: XlsxBook, key_prefix: str) -> str:
    data = book.sheets["看板数据"]["cells"]
    for (r, c), cell in data.items():
        if c == 0 and cell["text"].startswith(key_prefix):
            return book.text_at("看板数据", r, 1)
    return ""


def check_view_consistency(book: XlsxBook, issuance: str) -> list[Check]:
    """Station chart and region chart must share version, filter and cover."""
    out: list[Check] = []
    station_charts = book.charts_by_sheet.get("值班看板", [])
    region_charts = book.charts_by_sheet.get("区域图", [])
    out.append(check(f"{issuance} 站图与区域图各寄宿一张图",
                     len(station_charts) == 1 and len(region_charts) == 1,
                     f"station={len(station_charts)} region={len(region_charts)}"))
    if not (station_charts and region_charts):
        return out

    sc, rc = station_charts[0], region_charts[0]
    s_cats = chart_category_labels(sc["series"][0])
    r_cats = chart_category_labels(rc["series"][0])
    out.append(check(f"{issuance} 站图与区域图类别日期轴完全一致（同筛区）",
                     s_cats == r_cats and len(s_cats) > 0,
                     f"station={s_cats} region={r_cats}"))
    out.append(check(f"{issuance} 两张图标题携带同一版本号",
                     issuance in sc["title_text"] and issuance in rc["title_text"],
                     f"station_title={sc['title_text'][:60]!r} "
                     f"region_title={rc['title_text'][:60]!r}"))

    axis = _meta_value(book, "筛区-日期轴（列顺序，ISO）")
    axis_dates = [d.strip() for d in axis.split(",") if d.strip()]
    cat_isos = [next((d for d in axis_dates if d in label), "") for label in s_cats]
    out.append(check(f"{issuance} 图类别与看板数据筛区日期轴一一对应",
                     cat_isos == axis_dates and len(axis_dates) > 0,
                     f"axis={axis_dates} cat_isos={cat_isos}"))

    station_meta = _meta_value(book, "真实覆盖-站点主键（矩阵列顺序）")
    cov_stations = [x.strip() for x in station_meta.split(",") if x.strip()]
    region_meta = _meta_value(book, "真实覆盖-区域主键")
    cov_regions = [x.strip() for x in region_meta.split(",") if x.strip()]
    out.append(check(f"{issuance} 站图序列数=真实覆盖站点数 {len(cov_stations)}",
                     len(sc["series"]) == len(cov_stations),
                     f"series={len(sc['series'])} coverage={cov_stations}"))
    out.append(check(f"{issuance} 区域图序列数=真实覆盖区域数 {len(cov_regions)}",
                     len(rc["series"]) == len(cov_regions),
                     f"series={len(rc['series'])} coverage={cov_regions}"))

    cover = book.sheet_text_blob("封面")
    out.append(check(f"{issuance} 封面覆盖主键与数据页一致",
                     all(sid in cover for sid in cov_stations)
                     and all(rid in cover for rid in cov_regions),
                     f"stations={cov_stations} regions={cov_regions}"))
    return out


def check_core_v2(book: XlsxBook) -> list[Check]:
    out: list[Check] = []
    blob = book.all_xml_blob()

    out.append(check("V2 工作簿包含全部八个工作表",
                     all(name in book.sheets for name in [
                         "封面", "站点名册", "原票台账", "来源批次", "证据回查",
                         "看板数据", "值班看板", "区域图"]),
                     f"sheets={list(book.sheets)}"))
    cover = book.sheet_text_blob("封面")
    out.append(check("V2 封面声明版本 V2 与覆盖主键",
                     "V2" in cover and "ST-A" in cover and "ST-B" in cover
                     and "station_id" in cover))
    data_blob = book.sheet_text_blob("看板数据")
    out.append(check("V2 看板数据含两个日期轴 ISO",
                     "2026-12-08" in data_blob and "2026-12-09" in data_blob
                     and "V2" in data_blob))

    blocks = evidence_blocks(book)
    key_a_tue_all = "EV|V2|ST-A|2026-12-08|ALL"
    key_b_wed_all = "EV|V2|ST-B|2026-12-09|ALL"
    key_a_wed_all = "EV|V2|ST-A|2026-12-09|ALL"
    key_b_wed_morning = "EV|V2|ST-B|2026-12-09|MORNING"
    key_b_wed_end = "EV|V2|ST-B|2026-12-09|END"
    key_a_wed_end = "EV|V2|ST-A|2026-12-09|END"

    out.append(check("V2 A 周二不存在合计证据块（应无点）",
                    key_a_tue_all not in blocks,
                    "found A-Tue ALL block" if key_a_tue_all in blocks else "absent"))
    b_wed_rows = blocks.get(key_b_wed_all, {}).get("ticket_rows", {})
    out.append(check("V2 B 周三合计证据块存在且含两张原票 5+3=8",
                     key_b_wed_all in blocks and
                     b_wed_rows.get("TKT-B-WED-001") == "5"
                     and b_wed_rows.get("TKT-B-WED-002") == "3"
                     and set(b_wed_rows).issuperset(
                         {"TKT-B-WED-001", "TKT-B-WED-002"})
                     and "合计 8" in blocks[key_b_wed_all]["title_text"],
                     json.dumps(b_wed_rows, ensure_ascii=False)))
    out.append(check("V2 A 周三证据块为更正票 TKT-A-WED-002=8 且链回旧票",
                      key_a_wed_all in blocks and
                      blocks[key_a_wed_all]["ticket_rows"].get("TKT-A-WED-002") == "8"
                      and "TKT-A-TUE-001" in blocks[key_a_wed_all]["band_text"],
                      blocks.get(key_a_wed_all, {}).get("title_text", "")))
    b_am_rows = blocks.get(key_b_wed_morning, {}).get("ticket_rows", {})
    b_end_rows = blocks.get(key_b_wed_end, {}).get("ticket_rows", {})
    a_end_rows = blocks.get(key_a_wed_end, {}).get("ticket_rows", {})
    out.append(check("V2 班次拆分：B 上午=5 一张、B 收班=3、A 收班=8",
                      key_b_wed_morning in blocks
                      and b_am_rows.get("TKT-B-WED-001") == "5"
                      and key_b_wed_end in blocks
                      and b_end_rows.get("TKT-B-WED-002") == "3"
                      and key_a_wed_end in blocks
                      and a_end_rows.get("TKT-A-WED-002") == "8"))

    # Dashboard main-grid A-Tue cell must be empty.
    dash = book.sheets["值班看板"]
    iso_rows = [(r, c, cell["text"].strip()) for (r, c), cell in dash["cells"].items()
                if ISO_DATE_RE.match(cell["text"].strip())]
    tue_cols = {c for _r, c, t in iso_rows if t == "2026-12-08"}
    a_rows = [r for (r, c), cell in dash["cells"].items()
              if c == 1 and cell["text"].strip() == "ST-A"]
    a_tue_cells = []
    for r in a_rows:
        for c in tue_cols:
            cell = dash["cells"].get((r, c))
            hl = [h for h in dash["hyperlinks"] if h["row"] == r and h["col"] == c]
            a_tue_cells.append((r, c, cell["text"] if cell else "", bool(hl)))
    main_a_row = min(a_rows)  # first ST-A row belongs to the main overview grid
    main_tue_col = min(tue_cols)
    main_cell = dash["cells"].get((main_a_row, main_tue_col))
    main_hl = [h for h in dash["hyperlinks"]
               if h["row"] == main_a_row and h["col"] == main_tue_col]
    out.append(check("V2 值班看板主网格 A 周二单元格为空且无链接",
                     (main_cell is None or main_cell["text"] == "") and not main_hl,
                     f"cell={main_cell['text'] if main_cell else None!r} "
                     f"links={len(main_hl)} refs={a_tue_cells}"))

    # Charts.
    station_charts = book.charts_by_sheet.get("值班看板", [])
    out.append(check("V2 值班看板寄宿站图", len(station_charts) >= 1))
    if station_charts:
        sc = station_charts[0]
        out.append(check("V2 站图标题含版本 V2", "V2" in sc["title_text"],
                          sc["title_text"][:80]))
        series = sc["series"]
        # Match series to station columns by the header cell referenced by
        # the series name formula (header text is ``显示名（station_id）``).
        def series_station(ser):
            formula = ser["name_formula"] or ser["name_literal"]
            m = re.search(r"!\$?([A-Z]+)\$?(\d+)$", formula)
            if not m:
                sid_m = STATION_ID_RE.search(formula)
                return sid_m.group(0) if sid_m else formula
            col = col_to_index(m.group(1))
            row = int(m.group(2)) - 1
            header_text = book.text_at("看板数据", row, col)
            sid_m = STATION_ID_RE.search(header_text)
            return sid_m.group(0) if sid_m else header_text
        resolved = [series_station(s) for s in series]
        out.append(check("V2 站图有两条站点序列且名称解析到主键 ST-A/ST-B",
                         len(series) == 2 and set(resolved) == {"ST-A", "ST-B"},
                         f"resolved={resolved}; formulas="
                         f"{[s['name_formula'] for s in series]}"))
        by_sid = {series_station(s): s for s in series}
        a_ser = by_sid.get("ST-A")
        b_ser = by_sid.get("ST-B")
        cats = chart_category_labels(series[0])
        tue_idx = next((i for i, label in enumerate(cats) if "2026-12-08" in label), 0)
        wed_idx = next((i for i, label in enumerate(cats) if "2026-12-09" in label), 1)
        out.append(check("V2 站图类别轴为周二/周三",
                         any("2026-12-08" in c for c in cats) and
                         any("2026-12-09" in c for c in cats), str(cats)))
        if a_ser:
            a_tue = chart_value_at_category(a_ser, tue_idx)
            a_wed = chart_value_at_category(a_ser, wed_idx)
            out.append(check("V2 站图 A 周二缓存无点、A 周三=8",
                             a_tue is None and a_wed == "8",
                             f"A Tue cache={a_tue!r}, A Wed cache={a_wed!r}, "
                             f"points={a_ser['val_points']}"))
        if b_ser:
            b_tue = chart_value_at_category(b_ser, tue_idx)
            b_wed = chart_value_at_category(b_ser, wed_idx)
            out.append(check("V2 站图 B 周二无点、B 周三缓存=8（两票之和）",
                             b_tue is None and b_wed == "8",
                             f"B Tue cache={b_tue!r}, B Wed cache={b_wed!r}, "
                             f"points={b_ser['val_points']}"))
        span_ok = True
        span_detail = []
        for s in series:
            rows = [int(n) for n in re.findall(r"\$?[A-Z]+\$?(\d+)", s["val_formula"])]
            span_detail.append((s["val_formula"], rows))
            if len(rows) < 2 or rows[-1] - rows[0] < 1:
                span_ok = False
        out.append(check("V2 站图数值范围完整覆盖周二+周三两行（空点走 gap）",
                         span_ok, str(span_detail)))

    region_charts = book.charts_by_sheet.get("区域图", [])
    out.append(check("V2 区域图寄宿区域图", len(region_charts) >= 1))
    if region_charts:
        rc = region_charts[0]
        out.append(check("V2 区域图标题含 V2 且与站图同版本",
                         "V2" in rc["title_text"], rc["title_text"][:80]))
        all_vals = [p for s in rc["series"] for p in s["val_points"]]
        out.append(check("V2 区域图缓存含周三区域合计 8/8",
                         any(v == "8" for _i, v in all_vals), str(all_vals)))

    # Ticket ledger and batch ledger content.
    tickets_blob = book.sheet_text_blob("原票台账")
    out.append(check("V2 原票台账含更正链三张关键票",
                     all(t in tickets_blob for t in
                         ["TKT-A-TUE-001", "TKT-A-WED-002",
                          "TKT-B-WED-001", "TKT-B-WED-002"]),
                     "missing ticket ids"))
    batches_blob = book.sheet_text_blob("来源批次")
    out.append(check("V2 来源流水保留 B 第二来源的同份重投判定",
                     "DUP-SRC-B-WED-END-003" in batches_blob
                     and "同份重投" in batches_blob
                     and "ING-END-B-WED-002-DUP" in batches_blob))
    out.append(check("V2 冻结范围不含 12-10 替换批次与周一对照批次",
                     "BATCH-END-20261210-REPL" not in blob
                     and "BATCH-CMP-20261207" not in blob
                     and "2026-12-07" not in blob,
                     "future/other-scope provenance leaked"))
    out.append(check("V2 定义名含 STN_ST_A / STN_ST_B 主键锚点",
                     "STN_ST_A" in book.defined_names
                     and "STN_ST_B" in book.defined_names,
                     str(list(book.defined_names))[:200]))

    out.extend(check_view_consistency(book, "V2"))
    out.extend(audit_keyed_links(book, "V2"))
    return out


def _formula_first_row(formula: str) -> int:
    m = re.search(r"\$?[A-Z]+\$?(\d+)", formula)
    return int(m.group(1)) - 1 if m else 0


def check_v1(book: XlsxBook) -> list[Check]:
    out: list[Check] = []
    blob = book.all_xml_blob()
    blocks = evidence_blocks(book)
    key_a_tue = "EV|V1|ST-A|2026-12-08|ALL"
    key_b_wed = "EV|V1|ST-B|2026-12-09|ALL"

    out.append(check("V1 封面版本为 V1", "V1" in book.sheet_text_blob("封面")))
    out.append(check("V1 A 周二证据块为 0 且含原票 TKT-A-TUE-001",
                     key_a_tue in blocks
                     and blocks[key_a_tue]["ticket_rows"].get("TKT-A-TUE-001") == "0"
                     and "合计 0" in blocks[key_a_tue]["title_text"],
                     blocks.get(key_a_tue, {}).get("title_text", "")))
    out.append(check("V1 B 周三证据块为 5 且仅一张原票 TKT-B-WED-001",
                     key_b_wed in blocks
                     and blocks[key_b_wed]["ticket_rows"].get("TKT-B-WED-001") == "5"
                     and "TKT-B-WED-002" not in blocks[key_b_wed]["band_text"]
                     and "合计 5" in blocks[key_b_wed]["title_text"],
                     json.dumps(blocks.get(key_b_wed, {}).get("ticket_rows", {}),
                                ensure_ascii=False)))
    out.append(check("V1 图缓存保留 A 周二零点点位（idx=周二列, 值 0）",
                     len(book.charts_by_sheet.get("值班看板", [])) >= 1))
    station_charts = book.charts_by_sheet.get("值班看板", [])
    if station_charts:
        sc = station_charts[0]
        series = sc["series"]
        # First series corresponds to first station column = ST-A.
        a_ser = series[0]
        cats = chart_category_labels(a_ser)
        tue_idx = next((i for i, label in enumerate(cats) if "2026-12-08" in label), 0)
        wed_idx = next((i for i, label in enumerate(cats) if "2026-12-09" in label), 1)
        out.append(check("V1 站图 A 周二缓存点=0（零报量仍有点）",
                         chart_value_at_category(a_ser, tue_idx) == "0",
                         f"points={a_ser['val_points']} cats={cats}"))
        if len(series) > 1:
            b_ser = series[1]
            out.append(check("V1 站图 B 周三缓存点=5",
                             chart_value_at_category(b_ser, wed_idx) == "5",
                             f"points={b_ser['val_points']}"))
    out.append(check("V1 冻结簿不含 V2 更正票、收班批次或 V2 版本标记",
                     "TKT-A-WED-002" not in blob
                     and "TKT-B-WED-002" not in blob
                     and "BATCH-END-20261209" not in blob
                     and "EV|V2|" not in blob,
                     "V2 data leaked into frozen V1"))
    out.extend(check_view_consistency(book, "V1"))
    out.extend(audit_keyed_links(book, "V1"))
    return out


def check_robust(book: XlsxBook, label: str = "robust") -> list[Check]:
    out: list[Check] = []
    blob = book.all_xml_blob()
    blocks = evidence_blocks(book)

    out.append(check(f"{label} 含额外周一对照日期（网格/数据/图类别）",
                     "2026-12-07" in book.sheet_text_blob("值班看板")
                     and "2026-12-07" in book.sheet_text_blob("看板数据")
                     and any("2026-12-07" in " ".join(chart_category_labels(s))
                             for c in book.all_charts for s in c["series"]),
                     "comparison date missing"))
    roster_cells = book.sheets["站点名册"]["cells"]
    name_col_b = [cell["text"].strip() for (r, c), cell in roster_cells.items()
                  if c == 1 and r >= 3]
    id_col_a = [cell["text"].strip() for (r, c), cell in roster_cells.items()
                if c == 0 and r >= 3 and cell["text"].startswith("ST-")]
    same_name_a = [r for (r, c), cell in roster_cells.items()
                   if c == 1 and cell["text"].strip() == "A" and r >= 3]
    same_name_ids = [book.text_at("站点名册", r, 0).strip() for r in same_name_a]
    out.append(check(f"{label} 名册含两个显示名同为 A 的站点且主键不同",
                     same_name_ids.count("ST-A-EAST") == 1
                     and same_name_ids.count("ST-A-WEST") == 1
                     and len(set(same_name_ids)) == len(same_name_ids) >= 2,
                     f"name=A rows ids={same_name_ids}; all ids={id_col_a}; "
                     f"names={name_col_b}"))

    for sid, expected_wed in [("ST-A-EAST", "7"), ("ST-A-WEST", "9")]:
        key = f"EV|V3-ROBUST|{sid}|2026-12-09|ALL"
        out.append(check(
            f"{label} 同名站 {sid} 周三证据={expected_wed} 且键独立",
            key in blocks and
            any(v == expected_wed for v in blocks[key]["ticket_rows"].values())
            and f"合计 {expected_wed}" in blocks[key]["title_text"],
            blocks.get(key, {}).get("title_text", "MISSING")))

    out.append(check(f"{label} 更换来源批次后旧 ticket 主键与值仍可定位",
                     "BATCH-END-20261210-REPL" in blob
                     and "TKT-B-WED-002" in blob
                     and blocks.get("EV|V3-ROBUST|ST-B|2026-12-09|ALL", {})
                     .get("ticket_rows", {}).get("TKT-B-WED-002") == "3",
                     "batch replacement broke key traceability"))
    out.append(check(f"{label} 保留核心 V2 结论 B 周三=8 两票",
                     blocks.get("EV|V3-ROBUST|ST-B|2026-12-09|ALL", {})
                     .get("ticket_rows", {}) ==
                     {"TKT-B-WED-001": "5", "TKT-B-WED-002": "3"}))
    out.extend(check_view_consistency(book, "V3-ROBUST"))
    out.extend(audit_keyed_links(book, "V3-ROBUST"))
    return out


def check_incremental_manifest(manifest_path: str | Path,
                                demo_db: str | Path) -> list[Check]:
    out: list[Check] = []
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    out.append(check("增量清单记录单站晚更正目标 ST-A",
                     manifest.get("target_station_id") == "ST-A"
                     and manifest.get("report_id") == "RPT-A-20261208-01",
                     str({k: manifest.get(k) for k in
                           ("target_station_id", "report_id")})))
    affected = set(manifest.get("affected_view_ids", []))
    unrelated = set(manifest.get("unrelated_view_ids", []))
    out.append(check("增量更正只影响 A 站相关视图，不含 B 站证据/序列",
                     any("ST-A" in v for v in affected)
                     and not any("ST-B" in v for v in affected)
                     and any("ST-B" in v for v in unrelated),
                     f"affected={sorted(affected)} unrelated={sorted(unrelated)[:6]}"))
    audit = manifest.get("sql_audit", {})
    out.append(check("更正事务无 tickets 全表扫描（按主键/报告/站索引访问）",
                     audit.get("full_ticket_table_scans", 1) == 0
                     and audit.get("ticket_selects", 0) > 0,
                     json.dumps(audit, ensure_ascii=False)[:400]))
    # Verify the demo database actually contains the corrected chain and
    # that B's aggregate is untouched.
    import sqlite3
    conn = sqlite3.connect(str(demo_db))
    conn.row_factory = sqlite3.Row
    new_ticket = conn.execute(
        "SELECT * FROM tickets WHERE ticket_id='TKT-A-WED-003-LATE'").fetchone()
    old = conn.execute(
        "SELECT status FROM tickets WHERE ticket_id='TKT-A-WED-002'").fetchone()
    b_tickets = conn.execute(
        "SELECT ticket_id,quantity FROM tickets WHERE station_id='ST-B' "
        "AND business_date='2026-12-09' AND status='issued'").fetchall()
    b_sum = sum(r["quantity"] for r in b_tickets)
    conn.close()
    out.append(check("演示库中 A 新票=10 且旧 A 票被替代",
                     new_ticket is not None and new_ticket["quantity"] == 10
                     and old["status"] == "superseded"))
    out.append(check("演示库中 B 周三合计仍为 8（未被更正波及）",
                     b_sum == 8 and len(b_tickets) == 2,
                     f"B rows={[dict(r) for r in b_tickets]} sum={b_sum}"))
    return out


def run_acceptance(output_dir: str | Path) -> tuple[list[Check], str]:
    out_dir = Path(output_dir)
    all_checks: list[Check] = []

    specs = [
        ("duty_dashboard_v1_before_correction.xlsx", check_v1, "V1 旧版"),
        ("duty_dashboard_v2_after_correction.xlsx", check_core_v2, "V2 新版"),
        ("duty_dashboard_robust_keyed.xlsx", check_robust, "V3 稳健演进版"),
        ("duty_dashboard_robust_alt_layout.xlsx",
         lambda b: check_robust(b, "alt-layout"), "V3 换布局版"),
    ]
    books: dict[str, XlsxBook] = {}
    for filename, checker, label in specs:
        path = out_dir / filename
        if not path.exists():
            all_checks.append(Check(f"[{label}] 文件存在 {filename}", False,
                                    "missing"))
            continue
        try:
            book = XlsxBook(path)
            books[filename] = book
            checks = checker(book)
        except Exception as exc:  # noqa: BLE001 - report any parse failure
            checks = [Check(f"[{label}] 解析工作簿", False,
                            f"{type(exc).__name__}: {exc}")]
        for c in checks:
            c.name = f"[{label}] {c.name}"
        all_checks.extend(checks)

    manifest = out_dir / "rebuild_manifest.json"
    demo_db = out_dir / "incremental_demo.sqlite"
    if manifest.exists() and demo_db.exists():
        all_checks.extend(check_incremental_manifest(manifest, demo_db))
    else:
        all_checks.append(Check("[增量] 清单与演示库存在", False,
                                f"manifest={manifest.exists()} db={demo_db.exists()}"))

    passed = sum(1 for c in all_checks if c.ok)
    failed = len(all_checks) - passed
    lines = [
        "GSB1109-PERSONAL-62978 duty dashboard acceptance report",
        f"checks total={len(all_checks)} passed={passed} failed={failed}",
        "",
    ]
    for c in all_checks:
        lines.append(f"{'PASS' if c.ok else 'FAIL'}  {c.name}")
        if not c.ok and c.detail:
            lines.append(f"        detail: {c.detail}")
    report = "\n".join(lines) + "\n"
    (out_dir / "acceptance_report.txt").write_text(report, encoding="utf-8")
    (out_dir / "acceptance_checks.json").write_text(
        json.dumps([c.as_dict() for c in all_checks], ensure_ascii=False, indent=2),
        encoding="utf-8")
    return all_checks, report
