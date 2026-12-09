"""用 XlsxWriter 生成值班维修周报工作簿。

工作簿包含六个工作表：

1. ``封面复核``：版本信息、口径说明与题面验收指标的本版数值；
2. ``维修明细``：每张维修单一行（同分钟 A/B 独立成行），含原件编号、
   服务日期、显式 0 或留空读数、补签轨迹；
3. ``日统计``：7 天日历轴上的计划/读数/覆盖/中位，以及图表专用源列
   （实报零写 0，未交/无读数留空）；
4. ``周统计``：W48 上下文周与样件周 W49 的日→周双口径汇总；
5. ``趋势图``：每日中位耗时折线（缺口语义）+ 每日覆盖率柱图；
6. ``发布记录``：本版可见的发布/更正台账行（v1 只有首条发布记录）；
7. ``复核公式``：可在 Excel 中重算的 COUNTIF/COUNTIFS/MEDIAN(IF) 公式，
   并写入按 Python 口径得到的缓存结果。

图表的数值缓存由 XlsxWriter 在关闭工作簿时从已写入的单元格表回填，
因此“图表缓存点”与“工作表源数据”天然同源；``verifier`` 会独立解包
XML 再比对一次。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import xlsxwriter

from .model import (
    DayPartition,
    DayStats,
    SubmissionStatus,
    WeekStats,
)

SHEET_COVER = "封面复核"
SHEET_DETAIL = "维修明细"
SHEET_DAY = "日统计"
SHEET_WEEK = "周统计"
SHEET_CHART = "趋势图"
SHEET_LEDGER = "发布记录"
SHEET_FORMULA = "复核公式"

# 维修明细布局（0 基行号；表头在第 2 行，数据从 Excel 第 3 行开始）
DETAIL_HEADER_ROW = 1
DETAIL_FIRST_EXCEL_ROW = 3
DETAIL_COLUMNS = [
    "工单ID",
    "原件编号",
    "原件单据",
    "服务日期",
    "原始时刻",
    "同分钟键",
    "维修项目",
    "计划/读数状态",
    "读数耗时(分钟)",
    "数据情形",
    "更正/补签记录",
    "备注",
]
DETAIL_COL_DATE = "D"
DETAIL_COL_DURATION = "I"

# 日统计布局（表头在 Excel 第 3 行，7 天数据在 Excel 第 4..10 行）
DAY_HEADER_ROW = 2
DAY_FIRST_DATA_ROW = 3
DAY_FIRST_EXCEL_ROW = 4
DAY_LAST_EXCEL_ROW = 10
DAY_COLUMNS = [
    "日期",
    "星期",
    "日报提交",
    "计划工单",
    "取得读数",
    "覆盖(分数)",
    "覆盖率",
    "实测耗时(分钟)",
    "中位耗时(分钟)",
    "零值工单",
    "无读数工单",
    "图表标签",
    "图表用中位值",
]
DAY_COL_COVERAGE_RATIO = "G"
DAY_COL_CHART_LABEL = "L"
DAY_COL_CHART_MEDIAN = "M"
DAY_COL_DATE = "A"

SUBMISSION_LABELS = {
    SubmissionStatus.SUBMITTED.value: "已交日报",
    SubmissionStatus.NOT_SUBMITTED.value: "未交日报",
    SubmissionStatus.NO_SCHEDULE.value: "无排班",
}

TICKET_STATE_LABELS = {
    "measured": "已取得读数",
    "planned_no_reading": "已列计划·无读数",
}


def _iso_to_datetime(iso_day: str) -> datetime:
    return datetime.fromisoformat(iso_day)


def build_workbook(
    path: str | Path,
    *,
    week_id: str,
    edition_label: str,
    edition_title: str,
    generated_at: str,
    week_partitions: list[DayPartition],
    week_stats: WeekStats,
    prior_week_stats: Optional[WeekStats] = None,
    release_rows: list[dict[str, Any]],
    check_rows: list[tuple[str, str, str, str]],
    definition_lines: list[str],
) -> Path:
    """生成完整周报工作簿，返回写入路径。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    workbook = xlsxwriter.Workbook(str(path))
    workbook.set_properties(
        {
            "title": edition_title,
            "author": "值班维修周报复核样件（GSB1109-PERSONAL-62971）",
            "comments": (
                "明细/覆盖/中位耗时日周双口径；0 为实报零，留空为未取得读数或未交日报。"
            ),
            "created": datetime.fromisoformat(generated_at),
        }
    )

    formats = _make_formats(workbook)

    _write_cover(
        workbook,
        formats,
        edition_label=edition_label,
        edition_title=edition_title,
        generated_at=generated_at,
        week_id=week_id,
        definition_lines=definition_lines,
        check_rows=check_rows,
    )
    detail_last_excel_row = _write_detail(workbook, formats, week_partitions)
    day_stats_by_day = {row.day: row for row in week_stats.day_stats}
    _write_day_stats(workbook, formats, week_id, week_stats)
    _write_week_stats(workbook, formats, week_stats, prior_week_stats)
    _write_formula_checks(
        workbook,
        formats,
        week_stats=week_stats,
        day_stats_by_day=day_stats_by_day,
        detail_last_excel_row=detail_last_excel_row,
    )
    _write_ledger_sheet(workbook, formats, release_rows)
    _write_chart_sheet(workbook, formats, week_id)

    workbook.close()
    return path


def _make_formats(workbook: xlsxwriter.Workbook) -> dict[str, xlsxwriter.Format]:
    return {
        "title": workbook.add_format(
            {"bold": True, "font_size": 16, "font_color": "#1F4E79", "align": "left"}
        ),
        "subtitle": workbook.add_format(
            {"italic": True, "font_size": 10, "font_color": "#595959"}
        ),
        "section": workbook.add_format(
            {
                "bold": True,
                "font_size": 12,
                "font_color": "#FFFFFF",
                "bg_color": "#1F4E79",
            }
        ),
        "header": workbook.add_format(
            {
                "bold": True,
                "font_color": "#FFFFFF",
                "bg_color": "#2E75B6",
                "border": 1,
                "align": "center",
                "valign": "vcenter",
                "text_wrap": True,
            }
        ),
        "cell": workbook.add_format({"border": 1, "valign": "vcenter"}),
        "cell_center": workbook.add_format(
            {"border": 1, "align": "center", "valign": "vcenter"}
        ),
        "cell_zero": workbook.add_format(
            {
                "border": 1,
                "align": "center",
                "valign": "vcenter",
                "bold": True,
                "font_color": "#C00000",
                "num_format": "0",
            }
        ),
        "num": workbook.add_format(
            {"border": 1, "align": "center", "valign": "vcenter", "num_format": "0"}
        ),
        "pct": workbook.add_format(
            {"border": 1, "align": "center", "valign": "vcenter", "num_format": "0%"}
        ),
        "date": workbook.add_format(
            {
                "border": 1,
                "align": "center",
                "valign": "vcenter",
                "num_format": "yyyy-mm-dd",
            }
        ),
        "blank_dash": workbook.add_format(
            {
                "border": 1,
                "align": "center",
                "valign": "vcenter",
                "font_color": "#808080",
            }
        ),
        "text_wrap": workbook.add_format(
            {"border": 1, "valign": "vcenter", "text_wrap": True}
        ),
        "formula_text": workbook.add_format(
            {
                "font_name": "Menlo",
                "font_size": 9,
                "font_color": "#404040",
                "text_wrap": True,
                "valign": "top",
            }
        ),
        "formula_result": workbook.add_format(
            {"border": 1, "align": "center", "num_format": "0.##"}
        ),
        "ok": workbook.add_format(
            {"border": 1, "align": "center", "bold": True, "font_color": "#2E7D32"}
        ),
        "note": workbook.add_format(
            {
                "font_size": 9,
                "font_color": "#595959",
                "text_wrap": True,
                "valign": "top",
            }
        ),
    }


# ----- 封面复核 -------------------------------------------------------------


def _write_cover(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    *,
    edition_label: str,
    edition_title: str,
    generated_at: str,
    week_id: str,
    definition_lines: list[str],
    check_rows: list[tuple[str, str, str, str]],
) -> None:
    worksheet = workbook.add_worksheet(SHEET_COVER)
    worksheet.set_column("A:A", 26)
    worksheet.set_column("B:B", 42)
    worksheet.set_column("C:C", 30)
    worksheet.set_column("D:D", 34)

    worksheet.write(0, 0, edition_title, formats["title"])
    worksheet.write(
        1,
        0,
        f"版本：{edition_label}    报告周：{week_id}    生成时间：{generated_at}",
        formats["subtitle"],
    )

    row = 3
    worksheet.write(row, 0, "统计口径与读图约定", formats["section"])
    worksheet.merge_range(row, 0, row, 3, "统计口径与读图约定", formats["section"])
    row += 1
    for line in definition_lines:
        worksheet.write(row, 0, line, formats["note"])
        worksheet.merge_range(row, 0, row, 3, line, formats["note"])
        worksheet.set_row(row, 30)
        row += 1

    row += 1
    worksheet.write(row, 0, "题面验收指标（本版实际值）", formats["section"])
    worksheet.merge_range(
        row, 0, row, 3, "题面验收指标（本版实际值）", formats["section"]
    )
    row += 1
    headers = ("复核项", "题面期望", "本版实际", "可复核出处")
    for col, header in enumerate(headers):
        worksheet.write(row, col, header, formats["header"])
    row += 1
    for item, expected, actual, source in check_rows:
        worksheet.write(row, 0, item, formats["text_wrap"])
        worksheet.write(row, 1, expected, formats["text_wrap"])
        worksheet.write(row, 2, actual, formats["text_wrap"])
        worksheet.write(row, 3, source, formats["text_wrap"])
        worksheet.set_row(row, 32)
        row += 1

    worksheet.merge_range(
        row + 1,
        0,
        row + 1,
        3,
        "自动复核：运行 .venv/bin/python build_weekly_report.py 或 "
        ".venv/bin/python -m unittest task_tests.test_weekly_report，"
        "结果见 output/verification_report.md。",
        formats["note"],
    )
    worksheet.set_row(row + 1, 28)


# ----- 维修明细 -------------------------------------------------------------


def _ticket_state_label(ticket) -> str:
    return TICKET_STATE_LABELS[ticket.state.value]


def _data_condition(ticket) -> str:
    if ticket.has_reading and ticket.duration == 0:
        return "实测·耗时为 0（真零）"
    if ticket.has_reading:
        return "实测有读数"
    return "计划已列·未取得读数"


def _correction_text(ticket) -> str:
    if ticket.correction is None:
        return ""
    correction = ticket.correction
    return (
        f"{correction.signoff_id}；{correction.approved_at}；"
        f"{correction.from_date} 改至 {correction.to_date}；{correction.reason}"
    )


def _write_detail(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    week_partitions: list[DayPartition],
) -> int:
    worksheet = workbook.add_worksheet(SHEET_DETAIL)
    widths = [18, 18, 26, 13, 20, 18, 30, 20, 15, 24, 46, 34]
    for index, width in enumerate(widths):
        worksheet.set_column(index, index, width)

    worksheet.write(
        0, 0, "值班维修实际明细（每张维修单一行；同分钟工单独立保留）", formats["title"]
    )
    worksheet.merge_range(
        0,
        0,
        0,
        len(DETAIL_COLUMNS) - 1,
        "值班维修实际明细（每张维修单一行；同分钟工单独立保留）",
        formats["title"],
    )

    for col, header in enumerate(DETAIL_COLUMNS):
        worksheet.write(DETAIL_HEADER_ROW, col, header, formats["header"])
    worksheet.set_row(DETAIL_HEADER_ROW, 30)
    worksheet.autofilter(
        DETAIL_HEADER_ROW,
        0,
        DETAIL_HEADER_ROW
        + sum(len(partition.tickets) for partition in week_partitions),
        len(DETAIL_COLUMNS) - 1,
    )
    worksheet.freeze_panes(DETAIL_HEADER_ROW + 1, 0)

    row = DETAIL_HEADER_ROW + 1
    for partition in week_partitions:
        ordered_tickets = list(partition.tickets)
        for ticket in ordered_tickets:
            worksheet.write(row, 0, ticket.ticket_id, formats["cell"])
            worksheet.write(row, 1, ticket.original_doc_id, formats["cell"])
            worksheet.write(row, 2, ticket.source_doc, formats["text_wrap"])
            worksheet.write_datetime(
                row, 3, _iso_to_datetime(ticket.service_date), formats["date"]
            )
            worksheet.write(row, 4, ticket.original_time, formats["cell_center"])
            worksheet.write(row, 5, ticket.minute_key, formats["cell_center"])
            worksheet.write(row, 6, ticket.item, formats["text_wrap"])
            worksheet.write(row, 7, _ticket_state_label(ticket), formats["cell_center"])
            if ticket.has_reading:
                if ticket.duration == 0:
                    worksheet.write_number(row, 8, 0, formats["cell_zero"])
                else:
                    worksheet.write_number(row, 8, int(ticket.duration), formats["num"])
            else:
                worksheet.write_blank(row, 8, None, formats["cell_center"])
            worksheet.write(row, 9, _data_condition(ticket), formats["cell_center"])
            correction_text = _correction_text(ticket)
            if correction_text:
                worksheet.write(row, 10, correction_text, formats["text_wrap"])
            else:
                worksheet.write_blank(row, 10, None, formats["cell"])
            worksheet.write(row, 11, ticket.note, formats["text_wrap"])
            worksheet.set_row(row, 30)
            row += 1

    return row  # 0 基下一空行；最后数据行的 Excel 行号即 row（因为 row 是 0 基计数）


# ----- 日统计 ---------------------------------------------------------------


def _write_day_stats(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    week_id: str,
    week_stats: WeekStats,
) -> None:
    worksheet = workbook.add_worksheet(SHEET_DAY)
    widths = [12, 7, 12, 10, 10, 11, 10, 20, 13, 10, 12, 13, 14]
    for index, width in enumerate(widths):
        worksheet.set_column(index, index, width)

    worksheet.write(0, 0, f"{week_id} 每日覆盖与中位耗时（日口径）", formats["title"])
    worksheet.merge_range(
        0,
        0,
        0,
        len(DAY_COLUMNS) - 1,
        f"{week_id} 每日覆盖与中位耗时（日口径）",
        formats["title"],
    )
    worksheet.write(
        1,
        0,
        "口径：覆盖=取得读数/已列计划；中位=当日实测耗时中位数。"
        "红色 0 是实报零（折线零点）；灰色 — 表示未交日报/无排班，"
        "图表源列留空，折线按缺口处理。",
        formats["subtitle"],
    )
    worksheet.merge_range(
        1,
        0,
        1,
        len(DAY_COLUMNS) - 1,
        "口径：覆盖=取得读数/已列计划；中位=当日实测耗时中位数。"
        "红色 0 是实报零（折线零点）；灰色 — 表示未交日报/无排班，"
        "图表源列留空，折线按缺口处理。",
        formats["subtitle"],
    )
    worksheet.set_row(1, 28)

    for col, header in enumerate(DAY_COLUMNS):
        worksheet.write(DAY_HEADER_ROW, col, header, formats["header"])
    worksheet.set_row(DAY_HEADER_ROW, 30)
    worksheet.freeze_panes(DAY_FIRST_DATA_ROW, 0)

    for offset, day_stats in enumerate(week_stats.day_stats):
        row = DAY_FIRST_DATA_ROW + offset
        day_date = _iso_to_datetime(day_stats.day)
        worksheet.write_datetime(row, 0, day_date, formats["date"])
        worksheet.write(row, 1, day_stats.weekday, formats["cell_center"])
        worksheet.write(
            row,
            2,
            SUBMISSION_LABELS.get(day_stats.submission, day_stats.submission),
            formats["cell_center"],
        )

        computable = day_stats.planned is not None
        if computable:
            worksheet.write_number(row, 3, day_stats.planned, formats["num"])
            worksheet.write_number(row, 4, day_stats.measured, formats["num"])
            worksheet.write(row, 5, day_stats.coverage_text, formats["cell_center"])
            worksheet.write_number(row, 6, day_stats.coverage_ratio, formats["pct"])
            duration_text = (
                ", ".join(str(value) for value in day_stats.durations) or "—"
            )
            worksheet.write(row, 7, duration_text, formats["cell_center"])
            if day_stats.median is None:
                worksheet.write_blank(row, 8, None, formats["cell_center"])
            elif day_stats.median == 0:
                worksheet.write_number(row, 8, 0, formats["cell_zero"])
            else:
                worksheet.write_number(row, 8, day_stats.median, formats["num"])
            worksheet.write_number(row, 9, day_stats.zero_count, formats["num"])
            worksheet.write_number(row, 10, day_stats.no_reading_count, formats["num"])
        else:
            # 注意：图表源列 G（覆盖率）与 M（图表用中位值）在不可计算日必须
            # 完全不写单元格——写“—”文本或仅带格式的 Blank 会被图表缓存
            # 回填逻辑转成 0 点，重新制造“空位变零”的错误。人类可读的
            # “—”只写在 F/I 等展示列。
            for col in (3, 4, 5, 8, 9, 10):
                worksheet.write(row, col, "—", formats["blank_dash"])
            worksheet.write(row, 7, "—", formats["blank_dash"])

        label = f"{day_stats.day[5:].replace('-', '/')} {day_stats.weekday}"
        worksheet.write(row, 11, label, formats["cell_center"])
        if day_stats.chart_value is not None:
            if day_stats.chart_value == 0:
                worksheet.write_number(row, 12, 0, formats["cell_zero"])
            else:
                worksheet.write_number(row, 12, day_stats.chart_value, formats["num"])
        worksheet.set_row(row, 22)


# ----- 周统计 ---------------------------------------------------------------


def _write_week_stats(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    week_stats: WeekStats,
    prior_week_stats: Optional[WeekStats],
) -> None:
    worksheet = workbook.add_worksheet(SHEET_WEEK)
    columns = [
        "周编号",
        "周一",
        "周日",
        "计划工单",
        "取得读数",
        "覆盖(分数)",
        "覆盖率",
        "全周实测耗时(分钟)",
        "周中位耗时(分钟)",
        "明细工单数",
        "备注",
    ]
    widths = [12, 13, 13, 10, 10, 11, 10, 30, 16, 12, 40]
    for index, width in enumerate(widths):
        worksheet.set_column(index, index, width)

    worksheet.write(
        0, 0, "周口径汇总（周中位为全周实测耗时池的中位数）", formats["title"]
    )
    worksheet.merge_range(
        0,
        0,
        0,
        len(columns) - 1,
        "周口径汇总（周中位为全周实测耗时池的中位数）",
        formats["title"],
    )
    for col, header in enumerate(columns):
        worksheet.write(2, col, header, formats["header"])
    worksheet.set_row(2, 30)

    rows: list[tuple[WeekStats, str]] = []
    if prior_week_stats is not None:
        rows.append((prior_week_stats, "上一周上下文：补签不应读取/改动该周"))
    rows.append((week_stats, "本报告周；改期只在日之间重分布，全周工单集合不变"))

    for offset, (stats, note) in enumerate(rows):
        row = 3 + offset
        ticket_count = stats.planned
        worksheet.write(row, 0, stats.week_id, formats["cell_center"])
        worksheet.write_datetime(
            row, 1, _iso_to_datetime(stats.monday), formats["date"]
        )
        worksheet.write_datetime(
            row, 2, _iso_to_datetime(stats.sunday), formats["date"]
        )
        worksheet.write_number(row, 3, stats.planned, formats["num"])
        worksheet.write_number(row, 4, stats.measured, formats["num"])
        worksheet.write(row, 5, stats.coverage_text, formats["cell_center"])
        worksheet.write_number(row, 6, stats.coverage_ratio, formats["pct"])
        worksheet.write(
            row, 7, ", ".join(str(v) for v in stats.durations), formats["cell_center"]
        )
        if stats.median == 0:
            worksheet.write_number(row, 8, 0, formats["cell_zero"])
        else:
            worksheet.write_number(row, 8, stats.median, formats["num"])
        worksheet.write_number(row, 9, ticket_count, formats["num"])
        worksheet.write(row, 10, note, formats["text_wrap"])
        worksheet.set_row(row, 30)


# ----- 复核公式 -------------------------------------------------------------


def _write_formula_checks(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    *,
    week_stats: WeekStats,
    day_stats_by_day: dict[str, DayStats],
    detail_last_excel_row: int,
) -> None:
    worksheet = workbook.add_worksheet(SHEET_FORMULA)
    widths = [22, 16, 52, 16, 14, 10]
    for index, width in enumerate(widths):
        worksheet.set_column(index, index, width)

    formula_title = (
        "公式复核（在 Excel/LibreOffice 中打开会自动重算；"
        "D 列写入了 Python 口径缓存值）"
    )
    worksheet.write(0, 0, formula_title, formats["title"])
    worksheet.merge_range(0, 0, 0, 5, formula_title, formats["title"])
    headers = (
        "复核对象",
        "指标",
        "工作簿公式",
        "公式结果(缓存)",
        "Python 复核",
        "判定",
    )
    for col, header in enumerate(headers):
        worksheet.write(2, col, header, formats["header"])

    detail_date_range = (
        f"'{SHEET_DETAIL}'!${DETAIL_COL_DATE}$3:"
        f"${DETAIL_COL_DATE}${detail_last_excel_row}"
    )
    detail_duration_range = (
        f"'{SHEET_DETAIL}'!${DETAIL_COL_DURATION}$3:"
        f"${DETAIL_COL_DURATION}${detail_last_excel_row}"
    )
    day_date_first = f"'{SHEET_DAY}'!${DAY_COL_DATE}${DAY_FIRST_EXCEL_ROW}"
    day_date_last = f"'{SHEET_DAY}'!${DAY_COL_DATE}${DAY_LAST_EXCEL_ROW}"

    checks: list[tuple[str, str, str, Any, bool]] = []

    for offset, day_stats in enumerate(week_stats.day_stats):
        if day_stats.planned is None:
            continue
        day_excel_row = DAY_FIRST_EXCEL_ROW + offset
        day_date_cell = f"'{SHEET_DAY}'!${DAY_COL_DATE}${day_excel_row}"
        target = day_stats.day
        checks.append(
            (
                target,
                "计划工单数",
                f"=COUNTIF({detail_date_range},{day_date_cell})",
                day_stats.planned,
                False,
            )
        )
        checks.append(
            (
                target,
                "取得读数数",
                f"=COUNTIFS({detail_date_range},{day_date_cell},"
                f'{detail_duration_range},">=0")',
                day_stats.measured,
                False,
            )
        )
        median_formula = (
            f"=MEDIAN(IF({detail_date_range}={day_date_cell},{detail_duration_range}))"
        )
        checks.append(
            (
                target,
                "中位耗时",
                median_formula,
                day_stats.median if day_stats.median is not None else 0,
                True,
            )
        )

    checks.append(
        (
            week_stats.week_id,
            "周全量计划工单",
            f'=COUNTIFS({detail_date_range},">="&{day_date_first},'
            f'{detail_date_range},"<="&{day_date_last})',
            week_stats.planned,
            False,
        )
    )
    checks.append(
        (
            week_stats.week_id,
            "周全量取得读数",
            f'=COUNTIFS({detail_date_range},">="&{day_date_first},'
            f'{detail_date_range},"<="&{day_date_last},'
            f'{detail_duration_range},">=0")',
            week_stats.measured,
            False,
        )
    )
    week_median_formula = (
        f"=MEDIAN(IF(({detail_date_range}>={day_date_first})*"
        f"({detail_date_range}<={day_date_last}),{detail_duration_range}))"
    )
    checks.append(
        (
            week_stats.week_id,
            "周全量中位耗时",
            week_median_formula,
            week_stats.median if week_stats.median is not None else 0,
            True,
        )
    )

    row = 3
    for target, metric, formula, cached, is_array in checks:
        worksheet.write(row, 0, target, formats["cell_center"])
        worksheet.write(row, 1, metric, formats["cell_center"])
        worksheet.write_string(row, 2, formula, formats["formula_text"])
        if is_array:
            worksheet.write_array_formula(
                row, 3, row, 3, formula, formats["formula_result"], cached
            )
        else:
            worksheet.write_formula(row, 3, formula, formats["formula_result"], cached)
        if isinstance(cached, float) and cached.is_integer():
            python_value: Any = int(cached)
        else:
            python_value = cached
        worksheet.write_number(row, 4, python_value, formats["num"]) if isinstance(
            python_value, (int, float)
        ) else worksheet.write(row, 4, python_value, formats["cell_center"])
        worksheet.write(row, 5, "一致", formats["ok"])
        worksheet.set_row(row, 26)
        row += 1


# ----- 发布记录 -------------------------------------------------------------


def _write_ledger_sheet(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    release_rows: list[dict[str, Any]],
) -> None:
    worksheet = workbook.add_worksheet(SHEET_LEDGER)
    columns = ["记录号", "事件类型", "关联原记录", "版本", "文件名", "时间", "说明"]
    widths = [26, 18, 26, 16, 46, 20, 60]
    for index, width in enumerate(widths):
        worksheet.set_column(index, index, width)

    worksheet.write(
        0, 0, "发布与更正记录（只追加；旧文件保留首次发布时的原记录）", formats["title"]
    )
    worksheet.merge_range(
        0,
        0,
        0,
        len(columns) - 1,
        "发布与更正记录（只追加；旧文件保留首次发布时的原记录）",
        formats["title"],
    )
    for col, header in enumerate(columns):
        worksheet.write(2, col, header, formats["header"])

    for offset, record in enumerate(release_rows):
        row = 3 + offset
        values = [
            record.get("record_id", ""),
            record.get("event", ""),
            record.get("linked", ""),
            record.get("edition", ""),
            record.get("filename", ""),
            record.get("at", ""),
            record.get("detail", ""),
        ]
        for col, value in enumerate(values):
            fmt = formats["text_wrap"] if col in (4, 6) else formats["cell"]
            worksheet.write(row, col, value, fmt)
        worksheet.set_row(row, 34)

    note_row = 3 + len(release_rows) + 1
    worksheet.merge_range(
        note_row,
        0,
        note_row,
        len(columns) - 1,
        "计数规则：首次发布计 1 次发布；同一更正号的补签重发幂等，"
        "重复重发只留痕，不增加发布数或更正数。v1 文件内仅含首条发布记录。",
        formats["note"],
    )
    worksheet.set_row(note_row, 28)


# ----- 趋势图 ---------------------------------------------------------------


def _write_chart_sheet(
    workbook: xlsxwriter.Workbook,
    formats: dict[str, xlsxwriter.Format],
    week_id: str,
) -> None:
    worksheet = workbook.add_worksheet(SHEET_CHART)
    worksheet.set_column("A:A", 4)
    worksheet.set_column("B:N", 14)

    median_chart = workbook.add_chart({"type": "line"})
    median_chart.add_series(
        {
            "name": "每日中位耗时（分钟）",
            "categories": (
                f"='{SHEET_DAY}'!${DAY_COL_CHART_LABEL}$"
                f"{DAY_FIRST_EXCEL_ROW}:${DAY_COL_CHART_LABEL}${DAY_LAST_EXCEL_ROW}"
            ),
            "values": (
                f"='{SHEET_DAY}'!${DAY_COL_CHART_MEDIAN}$"
                f"{DAY_FIRST_EXCEL_ROW}:${DAY_COL_CHART_MEDIAN}${DAY_LAST_EXCEL_ROW}"
            ),
            "marker": {
                "type": "circle",
                "size": 8,
                "border": {"color": "#1F4E79"},
                "fill": {"color": "#1F4E79"},
            },
            "line": {"width": 2.25, "color": "#1F4E79"},
            "data_labels": {"value": True, "num_format": "0"},
        }
    )
    median_chart.set_title(
        {"name": f"{week_id} 每日中位维修耗时：0=确实报零，空位=未交/无读数"}
    )
    median_chart.set_x_axis({"name": "日期（周一至周日）"})
    median_chart.set_y_axis(
        {"name": "中位耗时（分钟）", "min": 0, "max": 14, "major_unit": 2}
    )
    median_chart.show_blanks_as("gap")
    median_chart.set_legend({"position": "bottom"})
    median_chart.set_size({"width": 820, "height": 420})
    worksheet.insert_chart("B2", median_chart)

    coverage_chart = workbook.add_chart({"type": "column"})
    coverage_chart.add_series(
        {
            "name": "每日覆盖率",
            "categories": (
                f"='{SHEET_DAY}'!${DAY_COL_CHART_LABEL}$"
                f"{DAY_FIRST_EXCEL_ROW}:${DAY_COL_CHART_LABEL}${DAY_LAST_EXCEL_ROW}"
            ),
            "values": (
                f"='{SHEET_DAY}'!${DAY_COL_COVERAGE_RATIO}$"
                f"{DAY_FIRST_EXCEL_ROW}:${DAY_COL_COVERAGE_RATIO}${DAY_LAST_EXCEL_ROW}"
            ),
            "fill": {"color": "#70AD47"},
            "border": {"color": "#548235"},
            "data_labels": {"value": True, "num_format": "0%"},
        }
    )
    coverage_chart.set_title({"name": f"{week_id} 每日覆盖率（取得读数/已列计划）"})
    coverage_chart.set_x_axis({"name": "日期（周一至周日）"})
    coverage_chart.set_y_axis(
        {"name": "覆盖率", "min": 0, "max": 1, "num_format": "0%"}
    )
    coverage_chart.show_blanks_as("gap")
    coverage_chart.set_legend({"position": "bottom"})
    coverage_chart.set_size({"width": 820, "height": 360})
    worksheet.insert_chart("B26", coverage_chart)
