"""生成项目账工作簿（旧版/新版）。

- 第一页「收支汇总」：部门 -> 项目 -> 科目（按登记键）三级大纲，月份列，
  无分录的月份留空，正负抵成零写数值 0；小计为带缓存值的公式。
- 第二页「跨部门调拨」：项目 -> 部门 -> 分录明细三级大纲，内部调拨在每个
  参与部门各保一侧；父级按确认配平结果给出已抵销额/待对账净额/待对账笔数；
  明细行带审批批号、原编号与对手方内部链接。
"""

import os

import xlsxwriter
from xlsxwriter.utility import xl_col_to_name

from ledger_data import (
    CURRENT_PERIOD,
    DEPTS,
    PERIODS,
    PROJECTS,
    STATUS_ELIMINATED,
    STATUS_PENDING,
    SUBJECTS,
    confirmed_groups,
    counterpart_dept,
    direction,
    entries_for,
    entry_status,
    sheet1_leaf,
)

DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist")
SHEET1 = "收支汇总"
SHEET2 = "跨部门调拨"

VERSIONS = {"v1": "项目账_旧版.xlsx", "v2": "项目账_新版.xlsx"}


def _cell(row, col):
    return f"{xl_col_to_name(col)}{row + 1}"


def _build_sheet1(wb, entries, formats):
    ws = wb.add_worksheet(SHEET1)
    ws.outline_settings(True, False, True)  # 汇总行在明细上方
    leaf = sheet1_leaf(entries)
    total_col = 4 + len(PERIODS)

    headers = ["部门", "项目", "科目键", "科目名称"] + PERIODS + ["合计"]
    for col, text in enumerate(headers):
        ws.write(0, col, text, formats["header"])
    ws.set_column(0, 3, 12)
    ws.set_column(4, total_col, 12)

    row = 1
    for dept in DEPTS:
        dept_row = row
        row += 1
        project_rows = []
        for project in PROJECTS:
            subjects = sorted(
                {k for (d, p, k) in leaf if d == dept and p == project}
            )
            if not subjects:
                continue
            project_row = row
            row += 1
            first_leaf = row
            for subject_key in subjects:
                values = leaf[(dept, project, subject_key)]
                ws.write(row, 0, dept)
                ws.write(row, 1, project)
                ws.write(row, 2, subject_key)
                ws.write(row, 3, SUBJECTS[subject_key])
                for i, period in enumerate(PERIODS):
                    if period in values:
                        # 有分录即写数（含正负抵成的 0）；无分录期间留空。
                        ws.write_number(row, 4 + i, values[period], formats["money"])
                ws.write_formula(
                    row,
                    total_col,
                    f"=SUM({_cell(row, 4)}:{_cell(row, total_col - 1)})",
                    formats["money"],
                    sum(values.values()),
                )
                ws.set_row(row, None, None, {"level": 2, "hidden": True})
                row += 1
            last_leaf = row - 1
            ws.write(project_row, 0, dept, formats["subtotal"])
            ws.write(project_row, 1, project, formats["subtotal"])
            ws.write(project_row, 2, f"{project}-小计", formats["subtotal"])
            for i, period in enumerate(PERIODS):
                value = sum(
                    leaf[(dept, project, sk)].get(period, 0) for sk in subjects
                )
                ws.write_formula(
                    project_row,
                    4 + i,
                    f"=SUM({_cell(first_leaf, 4 + i)}:{_cell(last_leaf, 4 + i)})",
                    formats["subtotal_money"],
                    value,
                )
            ws.write_formula(
                project_row,
                total_col,
                f"=SUM({_cell(project_row, 4)}:{_cell(project_row, total_col - 1)})",
                formats["subtotal_money"],
                sum(
                    leaf[(dept, project, sk)].get(p, 0)
                    for sk in subjects
                    for p in PERIODS
                ),
            )
            ws.set_row(project_row, None, None, {"level": 1, "collapsed": True})
            project_rows.append(project_row)
        ws.write(dept_row, 0, dept, formats["dept"])
        ws.write(dept_row, 2, f"{dept}-部门合计", formats["dept"])
        for i, period in enumerate(PERIODS):
            formula = "=" + "+".join(_cell(pr, 4 + i) for pr in project_rows)
            value = sum(
                leaf[(dept, p, sk)].get(period, 0)
                for (d, p, sk) in leaf
                if d == dept
            )
            ws.write_formula(
                dept_row, 4 + i, formula, formats["dept_money"], value
            )
        ws.write_formula(
            dept_row,
            total_col,
            f"=SUM({_cell(dept_row, 4)}:{_cell(dept_row, total_col - 1)})",
            formats["dept_money"],
            sum(
                amount
                for (d, _, _), values in leaf.items()
                if d == dept
                for amount in values.values()
            ),
        )
        ws.set_row(dept_row, None, None, {"level": 0})
    return ws


def _build_sheet2(wb, entries, confirmed, formats):
    ws = wb.add_worksheet(SHEET2)
    ws.outline_settings(True, False, True)
    headers = [
        "项目", "部门", "原编号", "期间", "方向", "金额", "审批批号",
        "配对组", "状态", "对方部门", "已抵销额", "待对账净额", "待对账笔数",
        "明细链接",
    ]
    for col, text in enumerate(headers):
        ws.write(0, col, text, formats["header"])
    ws.set_column(0, 13, 12)

    transfers = [e for e in entries if e["transfer_id"]]

    # 先排版，拿到每一行的行号后再写内容（父级公式与对手链接都依赖行号）。
    layout = []  # (project, parent_row, [(dept, subtotal_row, [(row, entry)])])
    row = 1
    for project in PROJECTS:
        project_entries = [e for e in transfers if e["project"] == project]
        if not project_entries:
            continue
        parent_row = row
        row += 1
        blocks = []
        for dept in DEPTS:
            dept_entries = [e for e in project_entries if e["dept"] == dept]
            if not dept_entries:
                continue
            subtotal_row = row
            row += 1
            details = []
            for e in dept_entries:
                details.append((row, e))
                row += 1
            blocks.append((dept, subtotal_row, details))
        layout.append((project, parent_row, blocks))

    # 配对组 -> 行号，用于对手方明细链接。
    rows_by_group = {}
    for _, _, blocks in layout:
        for _, _, details in blocks:
            for r, e in details:
                rows_by_group.setdefault((e["transfer_id"], e["batch"]), []).append(
                    (r, e)
                )

    for project, parent_row, blocks in layout:
        all_details = [item for _, _, details in blocks for item in details]
        first_detail = all_details[0][0]
        last_detail = all_details[-1][0]
        statuses = {id(e): entry_status(e, confirmed) for _, e in all_details}
        eliminated = -sum(
            e["amount"]
            for _, e in all_details
            if statuses[id(e)] == STATUS_ELIMINATED and e["amount"] < 0
        )
        pending_net = sum(
            e["amount"]
            for _, e in all_details
            if statuses[id(e)] == STATUS_PENDING
        )
        pending_count = sum(
            1 for _, e in all_details if statuses[id(e)] == STATUS_PENDING
        )
        amount_range = f"F{first_detail + 1}:F{last_detail + 1}"
        status_range = f"I{first_detail + 1}:I{last_detail + 1}"

        ws.write(parent_row, 0, f"{project} {PROJECTS[project]}", formats["dept"])
        ws.write_formula(
            parent_row,
            10,
            f'=-SUMIFS({amount_range},{status_range},"{STATUS_ELIMINATED}",'
            f'{amount_range},"<0")',
            formats["dept_money"],
            eliminated,
        )
        ws.write_formula(
            parent_row,
            11,
            f'=SUMIF({status_range},"{STATUS_PENDING}",{amount_range})',
            formats["dept_money"],
            pending_net,
        )
        ws.write_formula(
            parent_row,
            12,
            f'=COUNTIF({status_range},"{STATUS_PENDING}")',
            formats["dept"],
            pending_count,
        )
        ws.write_url(
            parent_row,
            13,
            f"internal:'{SHEET2}'!A{first_detail + 1}",
            formats["link"],
            string="查看明细",
        )
        ws.set_row(parent_row, None, None, {"level": 0})

        for dept, subtotal_row, details in blocks:
            ws.write(subtotal_row, 0, project, formats["subtotal"])
            ws.write(subtotal_row, 1, dept, formats["subtotal"])
            dept_total = sum(e["amount"] for _, e in details)
            ws.write_formula(
                subtotal_row,
                5,
                f"=SUM(F{details[0][0] + 1}:F{details[-1][0] + 1})",
                formats["subtotal_money"],
                dept_total,
            )
            ws.set_row(subtotal_row, None, None, {"level": 1, "collapsed": True})

            for r, e in details:
                status = statuses[id(e)]
                ws.write(r, 0, project)
                ws.write(r, 1, dept)
                ws.write(r, 2, e["entry_no"])
                ws.write(r, 3, e["period"])
                ws.write(r, 4, direction(e["amount"]))
                ws.write_number(r, 5, e["amount"], formats["money"])
                ws.write(r, 6, e["batch"])
                ws.write(r, 7, e["transfer_id"])
                ws.write(r, 8, status)
                ws.write(r, 9, counterpart_dept(e, entries))
                # 成对分录可追原编号：明细链接跳到对方分录行。
                if status == STATUS_ELIMINATED:
                    for other_row, other in rows_by_group[
                        (e["transfer_id"], e["batch"])
                    ]:
                        if other["dept"] != e["dept"]:
                            ws.write_url(
                                r,
                                13,
                                f"internal:'{SHEET2}'!A{other_row + 1}",
                                formats["link"],
                                string=other["entry_no"],
                            )
                            break
                ws.set_row(r, None, None, {"level": 2, "hidden": True})
    return ws


def build(version, path):
    entries = entries_for(version)
    confirmed = confirmed_groups(entries)
    wb = xlsxwriter.Workbook(path)
    formats = {
        "header": wb.add_format({"bold": True, "bg_color": "#D9E1F2", "border": 1}),
        "dept": wb.add_format({"bold": True}),
        "dept_money": wb.add_format({"bold": True, "num_format": "#,##0.00"}),
        "subtotal": wb.add_format({"bold": True}),
        "subtotal_money": wb.add_format({"bold": True, "num_format": "#,##0.00"}),
        "money": wb.add_format({"num_format": "#,##0.00"}),
        "link": wb.add_format({"font_color": "blue", "underline": 1}),
    }
    _build_sheet1(wb, entries, formats)
    _build_sheet2(wb, entries, confirmed, formats)
    wb.close()
    return path


def main():
    os.makedirs(DIST, exist_ok=True)
    for version, filename in VERSIONS.items():
        path = build(version, os.path.join(DIST, filename))
        print(f"已生成 {path}")


if __name__ == "__main__":
    main()
