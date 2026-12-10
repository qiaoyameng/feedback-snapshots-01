#!/usr/bin/env python3
"""生成 GSB1109-PERSONAL-63016 情景的可重开原 XLS 夹具。

产物：
  scenario_inputs/理赔封存底稿_20261127.xls     封存时点 T0 的原 XLS（封存时打印隐藏布局）
  scenario_inputs/理赔XLS_两周后调整版.xls        两周后调整两页打印隐藏布局后的当前 XLS

两份文件都是真正的 BIFF .xls（xlwt 写出 ROW 记录 hidden 标志），
可被仓库内 xlrd 以 formatting_info=True 读回 rowinfo_map[*].hidden。
回执事件为同目录 回执/回执事件.jsonl（含重发副本），封存清单为 seal_manifest.json。

用法：
  .venv/bin/python scenario_inputs/build_fixture.py
"""

from __future__ import annotations

import os
import sys

try:
    import xlwt
except ImportError:  # 允许用 PYTHONPATH 指向 uv 缓存中的 xlwt
    sys.stderr.write("缺少 xlwt；请在 .venv 中安装 xlwt 后再生成夹具。\n")
    raise

HERE = os.path.dirname(os.path.abspath(__file__))

HEADERS = [
    "单据名称", "单据编号", "收款账号", "理赔金额(元)",
    "签批人", "签批状态", "签批时间", "撤回时间", "备注",
]

JIA_ROW_HIDDEN_VALID = [
    "住院医疗费用理赔申请", "CLM-2026-1127-0086", "62220211090001", 12000.00,
    "王审", "已签有效", "2026-11-25 14:20:00", "",
    "封存时该行在打印版被隐藏，但签批真实有效，封存账须计入",
]

JIA_ROW_WITHDRAWN = [
    "门诊特殊病理赔申请", "CLM-2026-1120-0051", "62220211090002", 8600.00,
    "李核", "审批临时撤回", "2026-11-24 10:05:00", "2026-11-26 16:40:00",
    "该行未隐藏；审批在封存前临时撤回，两周后补签",
]

YI_ROW_SAME_NAME_NO = [
    "住院医疗费用理赔申请", "CLM-2026-1127-0086", "62220211090099", 9800.00,
    "赵审", "已签有效", "2026-11-25 15:02:00", "",
    "乙页同名同号的独立单据，账号与收件次数不得被甲页更正影响",
]

JIA_ROW_RESIGNED_CURRENT = [
    "门诊特殊病理赔申请", "CLM-2026-1120-0051", "62220211090002", 8600.00,
    "李核", "补签有效（撤回事后补签）", "2026-12-11 09:30:00", "2026-11-26 16:40:00",
    "2026-12-11 补签生效；打印布局调整为隐藏本行",
]

JIA_ROW_BACKDATED_CURRENT = [
    "住院医疗费用理赔申请", "CLM-2026-1127-0086", "62220211090001", 12000.00,
    "王审/周复核", "已签有效（另有追溯补签成分 3400）", "2026-11-25 14:20:00", "",
    "布局调整后本行由隐藏改为可见；2026-12-12 收到追溯至 2026-11-26 的补签及次日撤回",
]

YI_ROW_CURRENT = [
    "住院医疗费用理赔申请", "CLM-2026-1127-0086", "62220211090099", 9800.00,
    "赵审", "已签有效", "2026-11-25 15:02:00", "",
    "乙页布局同步调整为打印隐藏；签批曲线不变",
]


def build_workbook(path: str, layout: dict[str, dict[int, bool]], rows_by_sheet: dict[str, list[list]]) -> None:
    workbook = xlwt.Workbook(encoding="utf-8")
    header_style = xlwt.easyxf("font: bold on; pattern: pattern solid, fore_colour gray25;")
    for sheet_name, rows in rows_by_sheet.items():
        sheet = workbook.add_sheet(sheet_name, cell_overwrite_ok=True)
        for colx, header in enumerate(HEADERS):
            sheet.write(0, colx, header, header_style)
        for row_index, row_values in enumerate(rows, start=1):
            for colx, value in enumerate(row_values):
                if isinstance(value, (int, float)):
                    sheet.write(row_index, colx, float(value))
                else:
                    sheet.write(row_index, colx, value)
            if row_index in layout.get(sheet_name, {}):
                sheet.row(row_index).hidden = layout[sheet_name][row_index]
        for colx, width in enumerate((26, 22, 20, 14, 12, 26, 20, 20, 46)):
            sheet.col(colx).width = 256 * width
    workbook.save(path)
    print(f"wrote {path}")


def main() -> None:
    seal_path = os.path.join(HERE, "理赔封存底稿_20261127.xls")
    current_path = os.path.join(HERE, "理赔XLS_两周后调整版.xls")

    build_workbook(
        seal_path,
        layout={
            "甲页": {1: True, 2: False},   # Excel 行号：第2行隐藏（有效签），第3行可见（撤回）
            "乙页": {1: False},
        },
        rows_by_sheet={
            "甲页": [JIA_ROW_HIDDEN_VALID, JIA_ROW_WITHDRAWN],
            "乙页": [YI_ROW_SAME_NAME_NO],
        },
    )

    build_workbook(
        current_path,
        layout={
            "甲页": {1: False, 2: True},  # 调整后：原第2行可见，原第3行隐藏
            "乙页": {1: True},             # 乙页布局也调整为隐藏
        },
        rows_by_sheet={
            "甲页": [JIA_ROW_BACKDATED_CURRENT, JIA_ROW_RESIGNED_CURRENT],
            "乙页": [YI_ROW_CURRENT],
        },
    )


if __name__ == "__main__":
    main()
