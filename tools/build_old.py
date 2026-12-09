"""生成 01：上半年旧分类签发版（冻结可读，保留它自己的待确认范围）。"""

from __future__ import annotations

import fee_data as fd
from build_common import (Book, Spec, col_letter, external_url,
                          internal_url, make_formats, qsheet)

COVER = "签署封面"
GRID = "H1旧签印发表"
PAPER_SHEET = "纸面行对照"
PENDING_SHEET = "旧版待确认范围"

MONTHS = list(range(1, 7))
GRID_FIRST_ROW = 5  # 1-based；月份 m 在第 4+m 行

# 旧签印发表列布局：A 月份；每个条款占 件/额 两列（列号为 1-based）
CLAUSE_LAYOUT = [
    ("HJ-2026-A", "OLD-A 单据登记费", 2, 3),
    ("HJ-2026-B", "OLD-B 分拣作业费", 4, 5),
    ("HJ-2026-C", "OLD-C 专项处理费", 6, 7),
    ("HJ-2026-D", "OLD-D 杂项处理费", 8, 9),
]
TOTAL_QTY_COL = 10
TOTAL_AMT_COL = 11
RATE_COL = 12


def build_old_book(spec: Spec) -> None:
    book = Book(spec, fd.OLD_BOOK)
    f = make_formats(book)
    grid_values = fd.sum_old_grid()

    # ---------------- 签署封面 ----------------
    cover = book.sheet(COVER)
    cover.set_column("A:A", 24)
    cover.set_column("B:F", 34)
    cover.merge_range(0, 0, 0, 5,
                      "2026年上半年收费表 · 旧分类签发版（冻结副本）", f["title"])
    cover.set_row(0, 26)
    meta_rows = [
        ("任务编号", fd.TASK_ID),
        ("版次口径", "OLD-CLASS-v1（旧分类，一科目一印列）"),
        ("签发批文", fd.OLD_SIGN_BATCH),
        ("签发日期", fd.OLD_SIGN_DATE),
        ("签发范围", "2026-01-01 至 2026-06-30，旧分类全部收费纸面行 P01–P21"),
        ("保存说明", "已签发旧表的 XlsxWriter 重建成品；数值与纸面行、印发列、统计引用一一对应；"
                  "冻结后不再改账，重开仍可看到本版自带待确认范围。"),
        ("旧版待核", "P18（ZM-2026-0520-C2）：账面 25 件/200 元，计量凭据仅确认 20 件，5 件待核。"),
    ]
    row = 3
    for label, value in meta_rows:
        book.text(cover, row, 1, label, f["label"])
        book.text(cover, row, 2, value, f["cell"])
        cover.set_row(row - 1, 30)
        row += 1

    book.text(cover, row + 1, 1, "本工作簿导航（内部链接，点击直达印发列）", f["label"])
    nav = [
        ("H1旧签印发表（按月×旧条款印发列）", GRID, "A1"),
        ("纸面行对照（21 条纸面行 → 印发列链接）", PAPER_SHEET, "A1"),
        ("旧版待确认范围（本签版自己的待核）", PENDING_SHEET, "A1"),
    ]
    nav_row = row + 2
    for label, sheet, cell in nav:
        book.text(cover, nav_row, 1, label, f["cell"])
        book.link(cover, COVER, nav_row, 2, internal_url(sheet, cell),
                   f"打开 {sheet}", f["link_plain"],
                   target_book=fd.OLD_BOOK, target_sheet=sheet, target_cell=cell)
        nav_row += 1

    book.text(cover, nav_row + 1, 1, "关联交付物（同一目录相对链接，旧链接继续可读）", f["label"])
    rel_row = nav_row + 2
    for label, fname, sheet, cell in [
        ("全年新旧口径对照成品（主成品）", fd.NEW_BOOK, "00_交付说明", "A1"),
        ("新旧差额核对版", fd.DIFF_BOOK, "00_差额版说明", "A1"),
    ]:
        book.text(cover, rel_row, 1, label, f["cell"])
        book.link(cover, COVER, rel_row, 2, external_url(fname, sheet, cell),
                  f"打开 {fname}", f["link_plain"],
                  target_book=fname, target_sheet=sheet, target_cell=cell)
        rel_row += 1
    cover.freeze_panes(2, 0)

    # ---------------- H1旧签印发表 ----------------
    grid = book.sheet(GRID)
    grid.set_column(1, 1, 8)
    grid.set_column(2, 9, 11)
    grid.set_column(10, 12, 13)
    grid.merge_range(0, 0, 0, 11,
                      "2026年上半年收费表（旧分类签发版 " + fd.OLD_SIGN_BATCH + "）",
                      f["title"])
    note = ("金额单位：元；计费量单位：件；费率=金额/件量。B5:I10 为 SUMIFS 统计引用"
            "`纸面行对照`（归属月+旧条款），J/K/L 为行合计与综合费率；第 11 行为 H1 合计。")
    grid.merge_range(1, 0, 1, 11, note, f["subtitle"])
    grid.set_row(1, 30)

    grid.merge_range(2, 0, 3, 0, "归属月", f["header"])
    for clause, title, qcol, acol in CLAUSE_LAYOUT:
        grid.merge_range(2, qcol - 1, 2, acol - 1, f"{title}\n{clause}",
                         f["group_old"])
        book.text(grid, 4, qcol, "件数", f["header"])
        book.text(grid, 4, acol, "金额", f["header"])
    grid.merge_range(2, TOTAL_QTY_COL - 1, 2, TOTAL_AMT_COL - 1, "月合计",
                      f["group_old"])
    book.text(grid, 4, TOTAL_QTY_COL, "合计件", f["header"])
    book.text(grid, 4, TOTAL_AMT_COL, "合计金额", f["header"])
    grid.merge_range(2, RATE_COL - 1, 3, RATE_COL - 1,
                      "旧口径综合费率\n(元/件)", f["group_old"])
    grid.set_row(2, 30)
    grid.set_row(3, 20)

    for month in MONTHS:
        r = GRID_FIRST_ROW + month - 1
        book.num(grid, GRID, r, 1, month, f["cell_center"])
        for clause, _title, qcol, acol in CLAUSE_LAYOUT:
            qty, amount = grid_values.get((month, clause), (0, 0.0))
            q_formula = (
                f"=SUMIFS({qsheet(PAPER_SHEET)}!$G:$G,"
                f"{qsheet(PAPER_SHEET)}!$C:$C,$A{r},"
                f"{qsheet(PAPER_SHEET)}!$D:$D,\"{clause}\")"
            )
            a_formula = (
                f"=SUMIFS({qsheet(PAPER_SHEET)}!$H:$H,"
                f"{qsheet(PAPER_SHEET)}!$C:$C,$A{r},"
                f"{qsheet(PAPER_SHEET)}!$D:$D,\"{clause}\")"
            )
            book.formula(grid, GRID, r, qcol, q_formula, qty, f["cell_num"])
            book.formula(grid, GRID, r, acol, a_formula, round(amount, 2),
                         f["cell_money"])
        month_qty = sum(grid_values.get((month, c[0]), (0, 0.0))[0]
                        for c in CLAUSE_LAYOUT)
        month_amount = round(sum(grid_values.get((month, c[0]), (0, 0.0))[1]
                                 for c in CLAUSE_LAYOUT), 2)
        book.formula(grid, GRID, r, TOTAL_QTY_COL,
                     f"=B{r}+D{r}+F{r}+H{r}", month_qty, f["total_num"])
        book.formula(grid, GRID, r, TOTAL_AMT_COL,
                     f"=C{r}+E{r}+G{r}+I{r}", month_amount, f["total_money"])
        book.formula(grid, GRID, r, RATE_COL,
                     f"=IF(J{r}=0,\"\",K{r}/J{r})",
                     round(month_amount / month_qty, 10) if month_qty else 0,
                     f["cell_rate"])

    total_row = 11
    book.text(grid, total_row, 1, "H1合计", f["total"])
    col_totals: dict[int, float] = {c: 0 for c in range(2, 12)}
    for month in MONTHS:
        for clause, _t, qcol, acol in CLAUSE_LAYOUT:
            qty, amount = grid_values.get((month, clause), (0, 0.0))
            col_totals[qcol] += qty
            col_totals[acol] += amount
        col_totals[TOTAL_QTY_COL] += sum(
            grid_values.get((month, c[0]), (0, 0.0))[0] for c in CLAUSE_LAYOUT)
        col_totals[TOTAL_AMT_COL] += sum(
            grid_values.get((month, c[0]), (0, 0.0))[1] for c in CLAUSE_LAYOUT)
    for col in range(2, 12):
        cl = col_letter(col)
        fmt = f["total_num"] if col in (2, 4, 6, 8, 10) else f["total_money"]
        book.formula(grid, GRID, total_row, col,
                     f"=SUM({cl}5:{cl}10)", round(col_totals[col], 2), fmt)
    book.formula(grid, GRID, total_row, RATE_COL, "=K11/J11",
                 round(fd.EXPECTED_OLD_TOTAL_AMOUNT /
                       fd.EXPECTED_OLD_TOTAL_QTY, 10), f["cell_rate"])

    book.text(grid, 13, 1,
              "签发批文：" + fd.OLD_SIGN_BATCH + "（纸质签署页留档）", f["note"])
    book.text(grid, 14, 1,
              "签发日期：" + fd.OLD_SIGN_DATE +
              "；签发范围：2026-01..06 旧分类全部收费行。", f["note"])
    book.text(grid, 15, 1, "本签版自带待确认范围见 →", f["note"])
    book.link(grid, GRID, 15, 4, internal_url(PENDING_SHEET, "A1"),
              f"打开 {PENDING_SHEET}", f["link"],
              target_book=fd.OLD_BOOK, target_sheet=PENDING_SHEET,
              target_cell="A1")
    grid.freeze_panes(4, 1)

    # ---------------- 纸面行对照（21 条 H1 行） ----------------
    psheet = book.sheet(PAPER_SHEET)
    headers = ["纸面行号", "原始单据编号", "业务日期", "归属月", "旧条款ID",
               "旧科目名", "凭据/证据号", "计费量(件)", "金额(元)",
               "证据状态/备注", "→印发件列", "→印发额列"]
    widths = [10, 20, 12, 8, 14, 14, 22, 11, 11, 46, 20, 20]
    for idx, (h, w) in enumerate(zip(headers, widths), start=1):
        psheet.set_column(idx - 1, idx - 1, w)
        book.text(psheet, 1, idx, h, f["header"])
    h1_papers = [p for p in fd.PAPERS if p.kind == "H1_OLD"]
    assert len(h1_papers) == 21
    for i, paper in enumerate(h1_papers):
        r = 2 + i
        values = [paper.paper_id, paper.paper_no, paper.biz_date, paper.month,
                  paper.old_clause, paper.old_name, paper.evidence,
                  paper.old_qty, paper.old_amount, paper.status_note]
        for c, val in enumerate(values, start=1):
            if c == 4:
                book.num(psheet, PAPER_SHEET, r, c, val, f["cell_center"])
            elif c == 8:
                book.num(psheet, PAPER_SHEET, r, c, val, f["cell_num"])
            elif c == 9:
                book.num(psheet, PAPER_SHEET, r, c, val, f["cell_money"])
            else:
                book.text(psheet, r, c, str(val), f["cell"])
        qcol, acol = fd.OLD_GRID_CLAUSE_COLS[paper.old_clause]
        grid_r = GRID_FIRST_ROW + paper.month - 1
        q_cell = f"{qcol}{grid_r}"
        a_cell = f"{acol}{grid_r}"
        q_expected = grid_values[(paper.month, paper.old_clause)][0]
        a_expected = grid_values[(paper.month, paper.old_clause)][1]
        book.link(psheet, PAPER_SHEET, r, 11,
                  internal_url(GRID, q_cell), f"{GRID}!{q_cell}", f["link"],
                  paper_id=paper.paper_id, target_book=fd.OLD_BOOK,
                  target_sheet=GRID, target_cell=q_cell, expected=q_expected)
        book.link(psheet, PAPER_SHEET, r, 12,
                  internal_url(GRID, a_cell), f"{GRID}!{a_cell}", f["link"],
                  paper_id=paper.paper_id, target_book=fd.OLD_BOOK,
                  target_sheet=GRID, target_cell=a_cell, expected=a_expected)
    psheet.autofilter(0, 0, 21, 11)
    psheet.freeze_panes(1, 0)

    # ---------------- 旧版待确认范围 ----------------
    pend = book.sheet(PENDING_SHEET)
    pend_widths = [12, 10, 20, 12, 8, 14, 42, 10, 11, 14, 12, 24, 22, 22]
    for idx, w in enumerate(pend_widths, start=1):
        pend.set_column(idx - 1, idx - 1, w)
    pend.merge_range(0, 0, 0, 13,
                     "旧签版自带待确认范围（随 " + fd.OLD_SIGN_BATCH +
                     " 冻结，重开仍可见）", f["title"])
    pend_note = ("本范围是旧分类签版签发时已披露的事项，属于 01 文件自己的待核；"
                 "不改变签发表账面打印值（P18 仍按 25 件/200 元印列），也不进入新版待核闸门，"
                 "避免两个版本对同一重叠事项重复解释。")
    pend.merge_range(1, 0, 1, 13, pend_note, f["subtitle"])
    pend.set_row(1, 42)
    ph = ["范围编号", "纸面行ID", "原始单据编号", "业务日期", "归属月", "旧条款ID",
          "待确认事项", "账面件数", "账面金额", "已核凭据件数", "待确认件数",
          "状态", "→印发件列", "→印发额列"]
    for c, h in enumerate(ph, start=1):
        book.text(pend, 4, c, h, f["header_amber"])
    item = fd.OLD_PENDING_ITEM
    r = 5
    row_vals = [item["id"], item["paper_id"], item["paper_no"], "2026-05-20",
                item["month"], item["clause"],
                "计量凭据 JL-2026-0520-C2 仅确认 20 件；账面 25 件中 5 件计费量待核",
                item["book_qty"], item["book_amount"], item["evidenced_qty"],
                item["pending_qty"], "旧签版自带待确认（冻结）"]
    for c, val in enumerate(row_vals, start=1):
        if c in (8, 10, 11):
            book.num(pend, PENDING_SHEET, r, c, val, f["cell_num"])
        elif c == 9:
            book.num(pend, PENDING_SHEET, r, c, val, f["cell_money"])
        elif c == 5:
            book.num(pend, PENDING_SHEET, r, c, val, f["cell_center"])
        else:
            book.text(pend, r, c, str(val), f["cell"])
    book.link(pend, PENDING_SHEET, r, 13, internal_url(GRID, "F9"),
              f"{GRID}!F9（M5-C 合计件30）", f["link"], paper_id="P18",
              target_book=fd.OLD_BOOK, target_sheet=GRID, target_cell="F9",
              expected=30)
    book.link(pend, PENDING_SHEET, r, 14, internal_url(GRID, "G9"),
              f"{GRID}!G9（M5-C 合计额240）", f["link"], paper_id="P18",
              target_book=fd.OLD_BOOK, target_sheet=GRID, target_cell="G9",
              expected=240.0)
    book.link(pend, PENDING_SHEET, 6, 1, internal_url(PAPER_SHEET, "A19"),
              "P18 纸面行定位 → 纸面行对照!A19", f["link"], paper_id="P18",
              target_book=fd.OLD_BOOK, target_sheet=PAPER_SHEET,
              target_cell="A19", expected="P18")
    conclusion = ('=IF(AND(H5=25,I5=200,J5=20,K5=5),"旧版待核范围数值一致：'
                 '25/200 账面、20 已核、5 待核（随签版冻结）","旧版待核数值异常")')
    book.formula(pend, PENDING_SHEET, 7, 1, conclusion,
                 "旧版待核范围数值一致：25/200 账面、20 已核、5 待核（随签版冻结）",
                 f["ok"])
    pend.set_row(6, 22)
    pend.freeze_panes(4, 0)

    book.close()
