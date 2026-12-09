"""独立复核器：不解用 XlsxWriter，直接解包 xlsx 的 XML。

职责：
1. 读取工作表单元格（共享字符串/数值/公式缓存）；
2. 读取图表 ``c:numCache`` / ``c:strCache`` 的点与 ``c:dispBlanksAs``；
3. 断言图表缓存点与“日统计”图表源列逐点一致（首次保存即正确）；
4. 按题面样件的全部验收数核对 v1/v2 两个工作簿；
5. 提供命令行入口复核 ``output/`` 下的产物。

“正常打开后”的交叉读取与另存回环由 ``openpyxl_crosscheck.py``
（系统 Python + openpyxl）完成，流水线会调用它并把结果并入报告。
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional
import xml.etree.ElementTree as ET

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

WEEK_DATES = [
    "2026-11-30",
    "2026-12-01",
    "2026-12-02",
    "2026-12-03",
    "2026-12-04",
    "2026-12-05",
    "2026-12-06",
]
DETAIL_TICKET_IDS = [
    "WX-20261130-001",
    "WX-20261130-002",
    "WX-20261130-003",
    "WX-20261201-001",
    "WX-20261203-001",
    "WX-20261204-001",
]
SIGNOFF_ID = "SIGN-20261210-01"
PUBLISH_ID_V1 = "REL-2026-W49-V1"
CORRECTION_ID = "COR-2026-W49-SIGN-20261210-01"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class ChartSeriesInfo:
    part: str
    chart_kind: str
    blanks_as: Optional[str]
    val_formula: Optional[str]
    cat_formula: Optional[str]
    val_points: dict[int, float] = field(default_factory=dict)
    cat_points: dict[int, Any] = field(default_factory=dict)


@dataclass
class WorkbookInspection:
    path: Path
    sheet_targets: dict[str, str]
    grids: dict[str, dict[tuple[int, int], Any]]
    shared_strings: list[str]
    charts: list[ChartSeriesInfo]
    zip_names: list[str]


def column_index(letters: str) -> int:
    index = 0
    for char in letters:
        index = index * 26 + (ord(char.upper()) - ord("A") + 1)
    return index - 1


def split_cell_ref(ref: str) -> tuple[int, int]:
    match = re.fullmatch(r"([A-Z]+)(\d+)", ref)
    if not match:
        raise ValueError(f"无法解析单元格引用 {ref}")
    return int(match.group(2)) - 1, column_index(match.group(1))


def excel_serial_to_iso(value: float) -> str:
    return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings: list[str] = []
    for si in root.findall(f"{{{MAIN_NS}}}si"):
        strings.append("".join(node.text or "" for node in si.iter(f"{{{MAIN_NS}}}t")))
    return strings


def _parse_sheet_targets(zf: zipfile.ZipFile) -> dict[str, str]:
    workbook_root = ET.fromstring(zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rel_targets: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{PKG_REL_NS}}}Relationship"):
        rel_targets[rel.get("Id")] = rel.get("Target", "")

    targets: dict[str, str] = {}
    sheets = workbook_root.find(f"{{{MAIN_NS}}}sheets")
    for sheet in sheets if sheets is not None else []:
        name = sheet.get("name")
        rid = sheet.get(f"{{{REL_NS}}}id")
        target = rel_targets[rid]
        if target.startswith("/"):
            target = target.lstrip("/")
        elif not target.startswith("xl/"):
            target = f"xl/{target}"
        targets[name] = target
    return targets


def _parse_grid(
    zf: zipfile.ZipFile, target: str, shared: list[str]
) -> dict[tuple[int, int], Any]:
    root = ET.fromstring(zf.read(target))
    grid: dict[tuple[int, int], Any] = {}
    sheet_data = root.find(f"{{{MAIN_NS}}}sheetData")
    if sheet_data is None:
        return grid
    for cell in sheet_data.iter(f"{{{MAIN_NS}}}c"):
        ref = cell.get("r", "")
        row, col = split_cell_ref(ref)
        cell_type = cell.get("t")
        value_node = cell.find(f"{{{MAIN_NS}}}v")
        if cell_type == "s":
            value: Any = None
            if value_node is not None and value_node.text is not None:
                value = shared[int(value_node.text)]
        elif cell_type == "inlineStr":
            value = "".join(node.text or "" for node in cell.iter(f"{{{MAIN_NS}}}t"))
        elif cell_type == "b":
            value = value_node is not None and value_node.text == "1"
        elif cell_type in ("str", "error"):
            value = value_node.text if value_node is not None else None
        else:
            if value_node is None or value_node.text is None:
                value = None
            else:
                number = float(value_node.text)
                value = int(number) if number.is_integer() else number
        if value is not None:
            grid[(row, col)] = value
    return grid


def _cache_points(cache_root: Optional[ET.Element]) -> dict[int, Any]:
    points: dict[int, Any] = {}
    if cache_root is None:
        return points
    for point in cache_root.findall(f"{{{CHART_NS}}}pt"):
        idx_text = point.get("idx")
        value_node = point.find(f"{{{CHART_NS}}}v")
        if idx_text is None or value_node is None or value_node.text is None:
            continue
        raw = value_node.text
        try:
            number = float(raw)
            points[int(idx_text)] = int(number) if number.is_integer() else number
        except ValueError:
            points[int(idx_text)] = raw
    return points


def _parse_charts(zf: zipfile.ZipFile) -> list[ChartSeriesInfo]:
    charts: list[ChartSeriesInfo] = []
    chart_parts = sorted(
        name for name in zf.namelist() if re.fullmatch(r"xl/charts/chart\d+\.xml", name)
    )
    for part in chart_parts:
        root = ET.fromstring(zf.read(part))
        blanks_node = root.find(f".//{{{CHART_NS}}}dispBlanksAs")
        # OOXML 与 XlsxWriter 都把默认值 gap 省略不写。
        blanks = blanks_node.get("val") if blanks_node is not None else "gap"
        kinds = []
        for tag in ("lineChart", "barChart", "pieChart", "scatterChart"):
            if root.findall(f".//{{{CHART_NS}}}{tag}"):
                kinds.append(tag.replace("Chart", ""))
        chart_kind = "+".join(kinds) or "unknown"

        for series in root.findall(f".//{{{CHART_NS}}}ser"):
            val_ref = series.find(f"{{{CHART_NS}}}val/{{{CHART_NS}}}numRef")
            cat_ref = series.find(f"{{{CHART_NS}}}cat")
            val_formula = None
            val_points: dict[int, float] = {}
            if val_ref is not None:
                formula_node = val_ref.find(f"{{{CHART_NS}}}f")
                val_formula = formula_node.text if formula_node is not None else None
                val_points = _cache_points(val_ref.find(f"{{{CHART_NS}}}numCache"))

            cat_formula = None
            cat_points: dict[int, Any] = {}
            if cat_ref is not None:
                ref_child = cat_ref.find(f"{{{CHART_NS}}}strRef")
                cache_tag = "strCache"
                if ref_child is None:
                    ref_child = cat_ref.find(f"{{{CHART_NS}}}numRef")
                    cache_tag = "numCache"
                if ref_child is not None:
                    formula_node = ref_child.find(f"{{{CHART_NS}}}f")
                    cat_formula = (
                        formula_node.text if formula_node is not None else None
                    )
                    cat_points = _cache_points(
                        ref_child.find(f"{{{CHART_NS}}}{cache_tag}")
                    )

            charts.append(
                ChartSeriesInfo(
                    part=part,
                    chart_kind=chart_kind,
                    blanks_as=blanks,
                    val_formula=val_formula,
                    cat_formula=cat_formula,
                    val_points=val_points,
                    cat_points=cat_points,
                )
            )
    return charts


def inspect_workbook(path: str | Path) -> WorkbookInspection:
    path = Path(path)
    with zipfile.ZipFile(path) as zf:
        shared = _parse_shared_strings(zf)
        targets = _parse_sheet_targets(zf)
        grids = {
            name: _parse_grid(zf, target, shared) for name, target in targets.items()
        }
        charts = _parse_charts(zf)
        names = zf.namelist()
    return WorkbookInspection(
        path=path,
        sheet_targets=targets,
        grids=grids,
        shared_strings=shared,
        charts=charts,
        zip_names=names,
    )


def sheet_rows_as_dicts(
    inspection: WorkbookInspection, sheet_name: str, header_row0: int
) -> list[dict[str, Any]]:
    """按表头行把工作表数据区转成字典列表（跳过全空行）。"""
    grid = inspection.grids[sheet_name]
    headers: dict[int, str] = {}
    max_col = max((col for row, col in grid if row == header_row0), default=-1)
    for col in range(max_col + 1):
        value = grid.get((header_row0, col))
        if value is not None:
            headers[col] = str(value)
    rows: list[dict[str, Any]] = []
    row = header_row0 + 1
    while True:
        first = grid.get((row, 0))
        if first is None:
            break
        record: dict[str, Any] = {"_row0": row}
        for col, header in headers.items():
            record[header] = grid.get((row, col))
        rows.append(record)
        row += 1
    return rows


def _normalize_formula(formula: Optional[str]) -> str:
    if not formula:
        return ""
    return (
        formula.replace("'", "")
        .replace("$", "")
        .replace("=", "")
        .replace(" ", "")
        .lower()
    )


def check_chart_cache_matches_source(inspection: WorkbookInspection) -> list[Check]:
    """图表缓存点必须与日统计图表源列逐点一致。"""
    checks: list[Check] = []
    day_grid = inspection.grids.get("日统计", {})
    header_row = 2
    header_to_col: dict[str, int] = {}
    for (row, col), value in day_grid.items():
        if row == header_row and value is not None:
            header_to_col[str(value)] = col
    median_col = header_to_col.get("图表用中位值", 12)
    label_col = header_to_col.get("图表标签", 11)

    source_values: dict[int, Any] = {}
    source_labels: dict[int, str] = {}
    for offset in range(7):
        row = 3 + offset
        value = day_grid.get((row, median_col))
        if isinstance(value, (int, float)):
            source_values[offset] = float(value)
        label = day_grid.get((row, label_col))
        if label is not None:
            source_labels[offset] = str(label)

    median_series = [
        series
        for series in inspection.charts
        if _normalize_formula(series.val_formula).endswith("日统计!m4:m10")
        or "m4:m10" in _normalize_formula(series.val_formula)
    ]
    if not median_series:
        checks.append(
            Check(
                "折线图存在且引用 M4:M10 图表源",
                False,
                f"图表序列公式：{[s.val_formula for s in inspection.charts]}",
            )
        )
        return checks

    series = median_series[0]
    cache_map = {idx: float(value) for idx, value in series.val_points.items()}
    checks.append(
        Check(
            "折线缓存数值点与日统计 M 列逐点一致（首次保存）",
            cache_map == source_values,
            f"cache={cache_map} source={source_values}",
        )
    )
    checks.append(
        Check(
            "折线类别缓存与日统计 L 列标签一致",
            series.cat_points == source_labels,
            f"cat_cache={series.cat_points} source={source_labels}",
        )
    )
    checks.append(
        Check(
            "折线空白策略为 gap（未交/无读数形成缺口而非 0 点）",
            series.blanks_as == "gap",
            f"dispBlanksAs={series.blanks_as}",
        )
    )

    coverage_series = [
        series
        for series in inspection.charts
        if "g4:g10" in _normalize_formula(series.val_formula)
    ]
    if coverage_series:
        cov_source = {
            offset: float(day_grid[(3 + offset, header_to_col.get("覆盖率", 6))])
            for offset in range(7)
            if isinstance(
                day_grid.get((3 + offset, header_to_col.get("覆盖率", 6))), (int, float)
            )
        }
        cov_cache = {idx: float(v) for idx, v in coverage_series[0].val_points.items()}
        checks.append(
            Check(
                "覆盖率柱图缓存与 G 列一致",
                cov_cache == cov_source,
                f"cache={cov_cache} source={cov_source}",
            )
        )
    else:
        checks.append(Check("覆盖率柱图存在且引用 G4:G10", False, "未找到覆盖率序列"))
    return checks


def check_edition(
    path: str | Path, edition: str
) -> tuple[WorkbookInspection, list[Check]]:
    """按题面验收数核对指定版本工作簿。"""
    inspection = inspect_workbook(path)
    checks: list[Check] = []
    expected = EDITION_EXPECTATIONS[edition]

    required_sheets = [
        "封面复核",
        "维修明细",
        "日统计",
        "周统计",
        "趋势图",
        "发布记录",
        "复核公式",
    ]
    missing = [name for name in required_sheets if name not in inspection.sheet_targets]
    checks.append(Check("包含全部复核工作表", not missing, f"missing={missing}"))

    detail_rows = sheet_rows_as_dicts(inspection, "维修明细", DETAIL_HEADER_ROW0)
    ids = [row.get("工单ID") for row in detail_rows]
    checks.append(
        Check(
            "维修明细保留 6 张不同工单（同分钟 A/B 不合并；行序随版本日期口径）",
            len(ids) == 6
            and len(set(ids)) == 6
            and sorted(ids) == sorted(DETAIL_TICKET_IDS),
            f"ids={ids}",
        )
    )

    by_id = {row.get("工单ID"): row for row in detail_rows}
    ticket_a = by_id.get("WX-20261130-001")
    ticket_b = by_id.get("WX-20261130-002")
    ticket_c = by_id.get("WX-20261130-003")
    if ticket_a and ticket_b and ticket_c:
        checks.append(
            Check(
                "A/B 同分钟但为独立两行且原件编号不同",
                ticket_a.get("同分钟键")
                == ticket_b.get("同分钟键")
                == "2026-11-30 09:00"
                and ticket_a.get("原件编号") != ticket_b.get("原件编号")
                and ticket_a.get("工单ID") != ticket_b.get("工单ID"),
                f"A={ticket_a.get('原件编号')} B={ticket_b.get('原件编号')}",
            )
        )
        checks.append(
            Check(
                "A 耗时单元格为显式 0（真零，不是空单元格）",
                ticket_a.get("读数耗时(分钟)") == 0,
                f"A 耗时={ticket_a.get('读数耗时(分钟)')!r}",
            )
        )
        checks.append(
            Check(
                "B 耗时为 4",
                ticket_b.get("读数耗时(分钟)") == 4,
                f"B 耗时={ticket_b.get('读数耗时(分钟)')!r}",
            )
        )
        checks.append(
            Check(
                "C 已列计划但耗时留空（未取得读数）",
                ticket_c.get("读数耗时(分钟)") is None
                and (
                    "无读数" in str(ticket_c.get("数据情形", ""))
                    or "未取得读数" in str(ticket_c.get("数据情形", ""))
                ),
                f"C 耗时={ticket_c.get('读数耗时(分钟)')!r} "
                f"情形={ticket_c.get('数据情形')}",
            )
        )
    else:
        checks.append(Check("样件 A/B/C 三单均可读", False, "缺少样件工单行"))

    day_grid = inspection.grids.get("日统计", {})
    day_header = 2
    day_col: dict[str, int] = {}
    for (row, col), value in day_grid.items():
        if row == day_header and value is not None:
            day_col[str(value)] = col

    day_ok = True
    day_details: list[str] = []
    for offset, spec in enumerate(expected["day_rows"]):
        row0 = 3 + offset
        actual_day_serial = day_grid.get((row0, day_col.get("日期", 0)))
        actual_day = (
            excel_serial_to_iso(actual_day_serial)
            if isinstance(actual_day_serial, (int, float))
            else None
        )
        if actual_day != spec["day"]:
            day_ok = False
            day_details.append(f"row{offset}日期 {actual_day}!={spec['day']}")
            continue
        submission = day_grid.get((row0, day_col.get("日报提交", 2)))
        if submission != spec["submission"]:
            day_ok = False
            day_details.append(
                f"{spec['day']}提交状态 {submission!r}!={spec['submission']!r}"
            )
        if spec.get("planned") is not None:
            for header, key in (("计划工单", "planned"), ("取得读数", "measured")):
                actual = day_grid.get((row0, day_col[header]))
                if actual != spec[key]:
                    day_ok = False
                    day_details.append(
                        f"{spec['day']} {header} {actual!r}!={spec[key]}"
                    )
            coverage = day_grid.get((row0, day_col["覆盖(分数)"]))
            if coverage != spec["coverage"]:
                day_ok = False
                day_details.append(
                    f"{spec['day']} 覆盖 {coverage!r}!={spec['coverage']!r}"
                )
            median = day_grid.get((row0, day_col["中位耗时(分钟)"]))
            if median != spec["median"]:
                day_ok = False
                day_details.append(f"{spec['day']} 中位 {median!r}!={spec['median']!r}")
        chart_value = day_grid.get((row0, day_col["图表用中位值"]))
        expected_chart = spec.get("chart")
        if expected_chart is None:
            if chart_value is not None:
                day_ok = False
                day_details.append(f"{spec['day']} 图表源应为空，实际 {chart_value!r}")
        elif chart_value != expected_chart:
            day_ok = False
            day_details.append(
                f"{spec['day']} 图表源 {chart_value!r}!={expected_chart}"
            )
    checks.append(
        Check(
            "日统计 7 天口径全部符合题面/更正预期",
            day_ok,
            "; ".join(day_details) or "7 天全部一致",
        )
    )

    week_rows = sheet_rows_as_dicts(inspection, "周统计", 2)
    w49 = next((row for row in week_rows if row.get("周编号") == "2026-W49"), None)
    week_expected = expected["week_w49"]
    if w49 is not None:
        week_ok = (
            w49.get("计划工单") == week_expected["planned"]
            and w49.get("取得读数") == week_expected["measured"]
            and w49.get("覆盖(分数)") == week_expected["coverage"]
            and w49.get("周中位耗时(分钟)") == week_expected["median"]
        )
        actual_week = (
            f"planned:{w49.get('计划工单')}, measured:{w49.get('取得读数')}, "
            f"coverage:{w49.get('覆盖(分数)')}, "
            f"median:{w49.get('周中位耗时(分钟)')}"
        )
        checks.append(
            Check(
                "周统计 W49 覆盖 5/6、周中位 6（改期不改变全周池）",
                week_ok,
                f"actual={{{actual_week}}}",
            )
        )
    else:
        checks.append(Check("周统计包含 2026-W49 行", False, "缺失 W49"))

    checks.extend(check_chart_cache_matches_source(inspection))

    median_series = [
        s for s in inspection.charts if "m4:m10" in _normalize_formula(s.val_formula)
    ]
    if median_series:
        cache = {idx: float(v) for idx, v in median_series[0].val_points.items()}
        expected_cache = {
            idx: float(v) for idx, v in expected["chart_median_cache"].items()
        }
        checks.append(
            Check(
                f"{edition} 折线缓存点符合该版本预期（含 0 点/缺口索引）",
                cache == expected_cache,
                f"cache={cache} expected={expected_cache}",
            )
        )
        if edition == "v2":
            checks.append(
                Check(
                    "v2 首日 D1 缓存 idx=0 显式为 0（真零成为图点而非空点）",
                    median_series[0].val_points.get(0) == 0,
                    f"idx0={median_series[0].val_points.get(0)!r}",
                )
            )
        else:
            checks.append(
                Check(
                    "v1 样件日 D1 缓存 idx=0 为中位 2（A=0/B=4 的正确中位）",
                    median_series[0].val_points.get(0) == 2,
                    f"idx0={median_series[0].val_points.get(0)!r}",
                )
            )

    ledger_sheet_rows = sheet_rows_as_dicts(inspection, "发布记录", 2)
    ledger_blob = json.dumps(ledger_sheet_rows, ensure_ascii=False, default=str)
    for record_id in expected["ledger_must_contain"]:
        checks.append(Check(f"发布记录含 {record_id}", record_id in ledger_blob, ""))
    for record_id in expected.get("ledger_must_not_contain", []):
        checks.append(
            Check(f"发布记录不含未发生的 {record_id}", record_id not in ledger_blob, "")
        )

    if edition == "v2" and ticket_b is not None:
        b_date_serial = ticket_b.get("服务日期")
        b_date = (
            excel_serial_to_iso(b_date_serial)
            if isinstance(b_date_serial, (int, float))
            else b_date_serial
        )
        checks.append(
            Check(
                "v2 中 B 的服务日期已改到 2026-12-01 且保留补签轨迹",
                b_date == "2026-12-01"
                and SIGNOFF_ID in str(ticket_b.get("更正/补签记录", "")),
                f"B 服务日期={b_date} 补签="
                f"{str(ticket_b.get('更正/补签记录', ''))[:80]}",
            )
        )
        docs_by_day: dict[str, set[str]] = {}
        for row in detail_rows:
            serial = row.get("服务日期")
            day_iso = (
                excel_serial_to_iso(serial)
                if isinstance(serial, (int, float))
                else str(serial)
            )
            docs_by_day.setdefault(day_iso, set()).add(str(row.get("原件编号")))
        expected_docs = expected["day_original_docs"]
        docs_ok = all(
            docs_by_day.get(day) == set(docs) for day, docs in expected_docs.items()
        )
        checks.append(
            Check(
                "新版两天可查到互不相同的原件编号集合",
                docs_ok,
                json.dumps(
                    {day: sorted(docs) for day, docs in docs_by_day.items()},
                    ensure_ascii=False,
                ),
            )
        )

    return inspection, checks


DETAIL_HEADER_ROW0 = 1

EDITION_EXPECTATIONS: dict[str, dict[str, Any]] = {
    "v1": {
        "day_rows": [
            {
                "day": "2026-11-30",
                "submission": "已交日报",
                "planned": 3,
                "measured": 2,
                "coverage": "2/3",
                "median": 2,
                "chart": 2,
            },
            {
                "day": "2026-12-01",
                "submission": "已交日报",
                "planned": 1,
                "measured": 1,
                "coverage": "1/1",
                "median": 10,
                "chart": 10,
            },
            {"day": "2026-12-02", "submission": "未交日报", "chart": None},
            {
                "day": "2026-12-03",
                "submission": "已交日报",
                "planned": 1,
                "measured": 1,
                "coverage": "1/1",
                "median": 6,
                "chart": 6,
            },
            {
                "day": "2026-12-04",
                "submission": "已交日报",
                "planned": 1,
                "measured": 1,
                "coverage": "1/1",
                "median": 12,
                "chart": 12,
            },
            {"day": "2026-12-05", "submission": "无排班"},
            {"day": "2026-12-06", "submission": "无排班"},
        ],
        "week_w49": {"planned": 6, "measured": 5, "coverage": "5/6", "median": 6},
        "chart_median_cache": {0: 2, 1: 10, 3: 6, 4: 12},
        "ledger_must_contain": [PUBLISH_ID_V1],
        "ledger_must_not_contain": [CORRECTION_ID],
    },
    "v2": {
        "day_rows": [
            {
                "day": "2026-11-30",
                "submission": "已交日报",
                "planned": 2,
                "measured": 1,
                "coverage": "1/2",
                "median": 0,
                "chart": 0,
            },
            {
                "day": "2026-12-01",
                "submission": "已交日报",
                "planned": 2,
                "measured": 2,
                "coverage": "2/2",
                "median": 7,
                "chart": 7,
            },
            {"day": "2026-12-02", "submission": "未交日报", "chart": None},
            {
                "day": "2026-12-03",
                "submission": "已交日报",
                "planned": 1,
                "measured": 1,
                "coverage": "1/1",
                "median": 6,
                "chart": 6,
            },
            {
                "day": "2026-12-04",
                "submission": "已交日报",
                "planned": 1,
                "measured": 1,
                "coverage": "1/1",
                "median": 12,
                "chart": 12,
            },
            {"day": "2026-12-05", "submission": "无排班"},
            {"day": "2026-12-06", "submission": "无排班"},
        ],
        "week_w49": {"planned": 6, "measured": 5, "coverage": "5/6", "median": 6},
        "chart_median_cache": {0: 0, 1: 7, 3: 6, 4: 12},
        "ledger_must_contain": [PUBLISH_ID_V1, CORRECTION_ID],
        "ledger_must_not_contain": [],
        "day_original_docs": {
            "2026-11-30": ["YJ-20261130-A", "YJ-PLAN-20261130-C"],
            "2026-12-01": ["YJ-20261201-E", "YJ-20261130-B"],
        },
    },
}


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    output_dir = (
        Path(argv[0]) if argv else Path(__file__).resolve().parent.parent / "output"
    )
    targets = [
        ("v1", output_dir / "weekly_maintenance_W49_v1_initial.xlsx"),
        ("v2", output_dir / "weekly_maintenance_W49_v2_corrected.xlsx"),
    ]
    all_checks: list[Check] = []
    for edition, path in targets:
        if not path.exists():
            print(f"[MISSING] {path}")
            return 2
        _, checks = check_edition(path, edition)
        all_checks.extend(checks)
        failed = [check for check in checks if not check.ok]
        print(f"\n== {edition}: {path.name} ==")
        for check in checks:
            marker = "PASS" if check.ok else "FAIL"
            print(
                f"[{marker}] {check.name}"
                + (f" — {check.detail}" if not check.ok else "")
            )
        if failed:
            print(f"{edition}: {len(failed)} 项失败")
    total_failed = sum(1 for check in all_checks if not check.ok)
    print(f"\n合计 {len(all_checks)} 项检查，失败 {total_failed} 项")
    return 1 if total_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
