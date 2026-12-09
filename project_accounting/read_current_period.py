"""下游读取示例：不启动 Excel，从保存的成品读入当期数。

用法：.venv/bin/python project_accounting/read_current_period.py <xlsx路径>
输出收支汇总页各 部门/项目/科目键 的当期（最近月份）数值。
"""

import sys

from ledger_data import CURRENT_PERIOD, PERIODS
from xlsx_reader import load_workbook

SHEET1 = "收支汇总"


def read_current_period(path):
    """返回 {(部门, 项目, 科目键): 当期值}；当期无数据的组合不出现在结果里。"""
    sheet = load_workbook(path)[SHEET1]
    header = sheet.rows[0]
    period_cols = {header.get(4 + i): 4 + i for i in range(len(PERIODS))}
    current_col = period_cols[CURRENT_PERIOD]
    result = {}
    for row in sheet.sorted_rows():
        if row.level != 2 or row.index == 0:
            continue  # 只取科目叶子行
        dept, project, key = row.get(0), row.get(1), row.get(2)
        value = row.get(current_col)
        if value is not None:
            result[(dept, project, key)] = value
    return result


def main():
    path = sys.argv[1]
    data = read_current_period(path)
    print(f"文件: {path}  当期: {CURRENT_PERIOD}")
    for (dept, project, key), value in sorted(data.items()):
        print(f"  {dept} / {project} / {key}: {value}")


if __name__ == "__main__":
    main()
