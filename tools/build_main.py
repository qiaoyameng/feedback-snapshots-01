"""生成 02：全年新旧口径对照成品（同一 Excel：并排两序列 + H2 单列 + 待核闸门 + 桥）。"""

from __future__ import annotations

from typing import Any

import fee_data as fd
from build_common import (Book, Spec, addr, col_letter, external_url,
                          internal_url, make_formats, qsheet)

COVER = "00_交付说明"
CLAUSE = "01_条款签发登记"
LEDGER = "02_纸面行台账"
ALLOC = "03_新口径分配明细"
GRID2 = "04_新旧月序列对照"
H2SHEET = "05_下半年新增与累计费率"
GATE = "06_待核与补交闸门"
BRIDGE2 = "07_差额桥与版次"

LEDGER_HEADER_ROW = 3
LEDGER_FIRST_DATA = 4
ALLOC_HEADER_ROW = 3
ALLOC_FIRST_DATA = 4
GRID_FIRST_DATA = 5      # 04 表：月份 m -> 行 4+m
H2_FIRST_DATA = 4        # 05 表 A 块：月份 m -> 行 m-3

# 04 表新口径类别的金额列（1-based）与件列
GRID2_CLAUSE_COLS = {
    "XN-2026-A": (13, 14),       # M 件, N 额
    "XN-2026-B1": (15, 16),      # O, P
    "XN-2026-B2": (17, 18),      # Q, R
    "XN-2026-C1": (19, 20),      # S, T
    "PEND-OLD-D": (21, 22),      # U 件, V 额
    "PEND-ANCHOR-QTY": (23, 24), # W 件, X 额
}
# 05 表 A 块类别金额列
H2_CLAUSE_AMT_COL = {
    "XN-2026-A": 4, "XN-2026-B1": 6, "XN-2026-B2": 8,
    "XN-2026-C1": 10, "XN-2026-C2": 12, "XN-2026-E": 14,
}
H2_TOTAL_QTY_COL = 15
H2_TOTAL_AMT_COL = 16

LEDGER_ROW = {p.paper_id: LEDGER_FIRST_DATA + i for i, p in enumerate(fd.PAPERS)}
ALLOC_ROW = {a.alloc_id: ALLOC_FIRST_DATA + i for i, a in enumerate(fd.ALLOCS)}


def build_main_book(spec: Spec) -> None:
    book = Book(spec, fd.NEW_BOOK)
    formats = make_formats(book)
    build_cover(book, formats)
    build_clause_registry(book, formats)
    build_ledger(book, formats)
    build_alloc_detail(book, formats)
    build_grid_compare(book, formats)
    build_h2_cumulative(book, formats)
    build_gate(book, formats)
    build_bridge_edition(book, formats)
    book.close()


# ---------------------------------------------------------------- 封面
def build_cover(book: Book, f: dict) -> None:
    ws = book.sheet(COVER)
    ws.set_column("A:A", 26)
    ws.set_column("B:H", 20)
    ws.merge_range(0, 0, 0, 7,
                   "2026 年度收费 · 新旧口径同一成品对照（GSB1109-PERSONAL-62975）",
                   f["title"])
    ws.set_row(0, 28)
    rows = [
        ("成品性质", "同一 Excel 成品内并排比较同一组月份（2026-01..06）的旧签口径与全年新分类口径；"
                  "下半年 2026-07..12 新增费用与基数单列于 05 表。"),
        ("共同月份组", "2026-01 至 2026-06（与 01 旧签版完全相同的月份范围，重叠部分只解释一次）"),
        ("范围扩展", "2026-07 至 2026-12（月份范围变化，进入 05 表与全年桥，不混入 1-6 月差额桥）"),
        ("旧口径版次", f"{fd.OLD_BOOK}；批文 {fd.OLD_SIGN_BATCH}；{fd.OLD_SIGN_DATE} 签发；旧分类 HJ-* 条款，冻结可读"),
        ("新口径版次", f"NEW-CLASS-v2；批文 {fd.NEW_SIGN_BATCH}；{fd.NEW_EDITION_DATE} 编制；新分类 XN-* 条款"),
        ("费率重开", f"{fd.RATE_REOPEN_BATCH}：专项处理费 2026-09 起 8.00→9.50，05 表用累计金额/累计件量两项口径核对"),
        ("差额版次", f"{fd.DIFF_BOOK}：逐链接、逐数值、逐公式引用的可核对差额版"),
        ("纸面台账", f"{fd.LEDGER_CSV}：44 条纸面行的扁平 CSV（UTF-8 BOM），可与本成品 02 表对账"),
        ("独立核验", "运行 .venv/bin/python tools/verify_deliverables.py；结果见 audit/核对报告.md 与 audit/verify_result.json"),
    ]
    r = 2
    for label, value in rows:
        book.text(ws, r, 1, label, f["label"])
        ws.merge_range(r - 1, 1, r - 1, 7, value, f["cell"])
        ws.set_row(r - 1, 42)
        r += 1

    book.text(ws, r + 1, 1, "工作表导航（内部链接）", f["label"])
    nav = [
        (CLAUSE, "01 条款签发登记（按条款ID追源，不按科目名合并）"),
        (LEDGER, "02 纸面行台账（44 行 + 到旧签版/新序列的链接）"),
        (ALLOC, "03 新口径分配明细（59 条分配 + 到印发列链接）"),
        (GRID2, "04 新旧月序列对照（并排两序列 + 互斥差额桥校验）"),
        (H2SHEET, "05 下半年新增与累计费率核对"),
        (GATE, "06 待核与补交闸门（120/30 锚点证据状态与费率闸门）"),
        (BRIDGE2, "07 差额桥与版次登记"),
    ]
    nr = r + 2
    for sheet, label in nav:
        book.text(ws, nr, 1, label, f["cell"])
        book.link(ws, COVER, nr, 5, internal_url(sheet, "A1"),
                  f"打开 {sheet}", f["link_plain"], target_book=fd.NEW_BOOK,
                  target_sheet=sheet, target_cell="A1")
        nr += 1

    book.text(ws, nr + 1, 1, "交付文件相对链接（与本成品同目录）", f["label"])
    fr = nr + 2
    file_links = [
        (fd.OLD_BOOK, "01 上半年旧分类签版（旧链接/原签版继续可读）", "签署封面", "A1"),
        (fd.DIFF_BOOK, "03 新旧差额核对版", "00_差额版说明", "A1"),
        (fd.LEDGER_CSV, "04 纸面行台账 CSV", None, None),
    ]
    for fname, label, sheet, cell in file_links:
        book.text(ws, fr, 1, label, f["cell"])
        if sheet:
            url = external_url(fname, sheet, cell)
            book.link(ws, COVER, fr, 5, url, fname, f["link_plain"],
                      target_book=fname, target_sheet=sheet, target_cell=cell)
        else:
            book.link(ws, COVER, fr, 5, f"external:{fname}", fname,
                      f["link_plain"], target_book=fname)
        fr += 1

    rule_row = fr + 1
    book.text(ws, rule_row, 1, "核对规则（本成品的硬性口径）", f["label"])
    rules = [
        "1. 跨版本按「条款ID + 证据号 + 签发批文/范围」追源；显示科目名相同不等于同一条款"
        "（单据登记费 HJ-2026-A≠XN-2026-A；专项处理费 HJ-2026-C / XN-2026-C1 / XN-2026-C2 分立）。",
        "2. 差额桥三个互斥桶：分类变化（一拆多/费率结构）、月底补录（旧月新录）、月份范围变化（H2）；"
        "重叠月份只解释一次，校验差必须为 0。",
        "3. 一拆多且补分规则未获签的金额与计费量留待核（P21：100/20）；有获签凭据或明示规则才分配，"
        "并登记金额与基数各自的来源、签发范围。",
        "4. 锚点 P10=120 元/30 件：两类独立金额凭据 72/48 已获签；件数仅 ≥12 确认到第一类；"
        "严禁把已确认下限 12 同时充作两个新类分母；补交第二类实际件数前费率显示待核，补交情景（12）后两类均 4.00。",
        "5. 跨月重开费率直接从累计金额、累计件量两项累计口径分段核对（05 表）。",
    ]
    rr = rule_row + 1
    for text in rules:
        ws.merge_range(rr - 1, 0, rr - 1, 7, text, f["cell"])
        ws.set_row(rr - 1, 40)
        rr += 1
    ws.freeze_panes(1, 0)


# ---------------------------------------------------------------- 条款登记
def build_clause_registry(book: Book, f: dict) -> None:
    ws = book.sheet(CLAUSE)
    headers = ["条款ID", "版本口径", "费类编码", "显示科目名", "单位",
               "费率(元/件)", "费率适用月份/生效", "签发/凭据来源",
               "签发范围", "分配依据", "状态", "追源键提示（同名不同条款不得合账）"]
    widths = [16, 10, 10, 16, 6, 11, 20, 30, 34, 22, 14, 40]
    for c, (h, w) in enumerate(zip(headers, widths), start=1):
        ws.set_column(c - 1, c - 1, w)
        book.text(ws, 3, c, h, f["header"])
    ws.merge_range(0, 0, 0, 11,
                   "条款与签发范围登记：合账键是条款ID/证据/批文，不是显示科目名", f["title"])
    ws.merge_range(1, 0, 1, 11,
                   "下表每一行都是独立条款身份；即使「单据登记费」「专项处理费」在两版同名，"
                   "其费率、适用月份与签发范围不同，所有序列与公式均按条款ID统计。", f["subtitle"])
    ws.set_row(1, 28)
    for i, row in enumerate(fd.CLAUSES):
        r = 4 + i
        clause_id, version, code, name, unit, rate, scope_month, source, sign_scope, basis, status, hint = row
        values = [clause_id, version, code, name, unit]
        for c, val in enumerate(values, start=1):
            book.text(ws, r, c, val, f["cell_center"] if c in (2, 3, 5) else f["cell"])
        if rate is None:
            book.text(ws, r, 6, "待核", f["warn"])
        else:
            book.num(ws, CLAUSE, r, 6, rate, f["cell_rate2"])
        for c, val in enumerate([scope_month, source, sign_scope, basis, status, hint],
                                start=7):
            fmt = f["warn"] if (c == 11 and ("待核" in str(val) or "未签" in str(val))) else f["cell"]
            book.text(ws, r, c, val, fmt)
        ws.set_row(r - 1, 42)
    ws.autofilter(2, 0, 3 + len(fd.CLAUSES), 11)
    ws.freeze_panes(3, 0)


# ---------------------------------------------------------------- 纸面行台账
def build_ledger(book: Book, f: dict) -> None:
    ws = book.sheet(LEDGER)
    headers = ["纸面行号", "原始单据编号", "业务日期", "归属月", "序列类型",
               "旧条款ID", "旧科目名", "旧印发件数", "旧印发金额", "凭据/证据号",
               "新口径金额(统计)", "新口径计费量(统计)", "数量/证据状态",
               "分配依据", "签发范围", "→旧签版件列", "→旧签版额列", "→本成品新序列"]
    widths = [9, 19, 11, 7, 10, 14, 13, 10, 11, 22, 12, 12, 34, 26, 34, 20, 20, 22]
    for c, (h, w) in enumerate(zip(headers, widths), start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 17,
                   "纸面行台账（44 条原子纸面行；旧印发值为 01 签版保存值；新口径列为分配明细统计）",
                   f["title"])
    ws.merge_range(1, 0, 1, 17,
                   "P/Q 列是到 01 旧签版印发单元格的相对外链（含定位）；R 列是到本成品 04/05 印发列的内部链接；"
                   "K/L 为 SUMIFS 统计引用 `03_新口径分配明细`，缓存值随文件保存。", f["subtitle"])
    ws.set_row(1, 26)
    for c, h in enumerate(headers, start=1):
        book.text(ws, LEDGER_HEADER_ROW, c, h, f["header"])

    paper_new_amount: dict[str, float] = {}
    paper_new_qty: dict[str, int] = {}
    for a in fd.ALLOCS:
        paper_new_amount[a.paper_id] = round(
            paper_new_amount.get(a.paper_id, 0.0) + a.amount, 2)
        paper_new_qty[a.paper_id] = paper_new_qty.get(a.paper_id, 0) + a.qty

    for i, p in enumerate(fd.PAPERS):
        r = LEDGER_FIRST_DATA + i
        kind_label = {"H1_OLD": "H1旧签", "BACKFILL": "月底补录",
                      "H2_NEW": "下半年新增"}[p.kind]
        basis, scope, qstatus = _paper_trace(p)
        row_values = [p.paper_id, p.paper_no, p.biz_date, p.month, kind_label,
                      p.old_clause, p.old_name, p.old_qty, p.old_amount,
                      p.evidence]
        for c, val in enumerate(row_values, start=1):
            if c == 4:
                book.num(ws, LEDGER, r, c, val, f["cell_center"])
            elif c == 8:
                book.num(ws, LEDGER, r, c, val, f["cell_num"])
            elif c == 9:
                book.num(ws, LEDGER, r, c, val, f["cell_money"])
            else:
                book.text(ws, r, c, str(val), f["cell"])
        k_formula = (f"=SUMIFS({qsheet(ALLOC)}!$G:$G,{qsheet(ALLOC)}!$B:$B,$A{r})")
        l_formula = (f"=SUMIFS({qsheet(ALLOC)}!$H:$H,{qsheet(ALLOC)}!$B:$B,$A{r})")
        book.formula(ws, LEDGER, r, 11, k_formula,
                     paper_new_amount[p.paper_id], f["cell_money"])
        book.formula(ws, LEDGER, r, 12, l_formula,
                     paper_new_qty[p.paper_id], f["cell_num"])
        book.text(ws, r, 13, qstatus, f["cell"])
        book.text(ws, r, 14, basis, f["cell"])
        book.text(ws, r, 15, scope, f["cell"])

        if p.kind == "H1_OLD":
            qcol, acol = fd.OLD_GRID_CLAUSE_COLS[p.old_clause]
            grid_r = fd.OLD_GRID_FIRST_DATA_ROW + p.month - 1
            q_cell = f"{qcol}{grid_r}"
            a_cell = f"{acol}{grid_r}"
            og = fd.sum_old_grid()[(p.month, p.old_clause)]
            book.link(ws, LEDGER, r, 16,
                      external_url(fd.OLD_BOOK, "H1旧签印发表", q_cell),
                      f"01!H1旧签印发表!{q_cell}", f["link"],
                      paper_id=p.paper_id, target_book=fd.OLD_BOOK,
                      target_sheet="H1旧签印发表", target_cell=q_cell,
                      expected=og[0])
            book.link(ws, LEDGER, r, 17,
                      external_url(fd.OLD_BOOK, "H1旧签印发表", a_cell),
                      f"01!H1旧签印发表!{a_cell}", f["link"],
                      paper_id=p.paper_id, target_book=fd.OLD_BOOK,
                      target_sheet="H1旧签印发表", target_cell=a_cell,
                      expected=og[1])
        else:
            book.text(ws, r, 16, "—（旧签版无此行）", f["cell_center"])
            book.text(ws, r, 17, "—（旧签版无此行）", f["cell_center"])

        target_sheet, target_cell, target_expected = _ledger_new_target(p)
        book.link(ws, LEDGER, r, 18,
                  internal_url(target_sheet, target_cell),
                  f"{target_sheet}!{target_cell}", f["link"],
                  paper_id=p.paper_id, target_book=fd.NEW_BOOK,
                  target_sheet=target_sheet, target_cell=target_cell,
                  expected=target_expected)
        ws.set_row(r - 1, 30)
    ws.autofilter(LEDGER_HEADER_ROW - 1, 0, LEDGER_FIRST_DATA + len(fd.PAPERS) - 1, 17)
    ws.freeze_panes(LEDGER_HEADER_ROW, 1)


def _paper_trace(p: fd.PaperRow) -> tuple[str, str, str]:
    if p.paper_id == "P10":
        return ("两类独立获签金额凭据 72/48；件数凭据仅确认第一类≥12；"
                f"专用补分规则 {fd.RULE_ANCHOR_DRAFT} 未签",
                f"金额凭据随 {fd.NEW_SIGN_BATCH} 获签；件数待补交 {fd.ANCHOR_SUPPLEMENT_EVIDENCE}",
                "金额已分两类；件数仅下限12，18件在未分组池；费率见06闸门")
    if p.paper_id == "P18":
        return "沿用旧签账面（旧版自带待核，见01文件`旧版待确认范围`）", fd.OLD_SIGN_BATCH, \
               "旧版待核延续：账面25/200、凭据20件，不在新版重复解释"
    if p.paper_id == "P21":
        return f"拟一拆二；补分规则 {fd.RULE_O4_DRAFT} 未获签、无分项凭据", \
               f"旧签 {fd.OLD_SIGN_BATCH} 含此行；新版 {fd.NEW_SIGN_BATCH} 不分配", \
               "规则未签：100元/20件整体待核"
    if p.paper_id == "P22":
        return f"新版条款 XN-2026-A 直接计费 @2.00；补录批次 BL-2026-12", \
               f"{fd.NEW_SIGN_BATCH} 承认补录归入 2 月", "确认（月底补录）"
    if p.paper_id == "P23":
        return f"已签规则 {fd.RULE_SPLIT_60_40} 60/40 拆分；B1@5、B2@3", \
               f"补录批次 BL-2026-12；{fd.NEW_SIGN_BATCH} 附件3", "规则分摊确认（月底补录）"
    if p.kind == "H2_NEW":
        if p.paper_id in {"P38", "P39", "P40", "P41"}:
            return f"费率重开 {fd.RATE_REOPEN_BATCH}：XN-2026-C2 @9.50", \
                   f"{fd.RATE_REOPEN_BATCH}（{fd.RATE_REOPEN_EFFECTIVE} 生效）", "确认（H2范围扩展）"
        if p.paper_id in {"P36", "P37"}:
            return "XN-2026-C1 @8.00（重开前腿）", fd.NEW_SIGN_BATCH, "确认（H2范围扩展）"
        if p.paper_id in {"P42", "P43", "P44"}:
            return "XN-2026-E 数据复核费 @6.00（旧分类无对应）", fd.NEW_SIGN_BATCH, "确认（H2新增费类）"
        if p.paper_id in {"P30", "P31", "P32", "P33", "P34", "P35"}:
            return f"已签规则 {fd.RULE_SPLIT_60_40} 60/40；B1@5、B2@3", \
                   f"{fd.NEW_SIGN_BATCH} 附件3 H2 新录", "规则分摊确认（H2范围扩展）"
        return "XN-2026-A @2.00 直接计费", fd.NEW_SIGN_BATCH, "确认（H2范围扩展）"
    if p.old_clause == "HJ-2026-B":
        return f"已签规则 {fd.RULE_SPLIT_60_40} 60/40 重述；B1@5、B2@3", \
               f"{fd.NEW_SIGN_BATCH} 附件3，适用 1-12 月重述", "规则分摊确认（分类变化+费率结构）"
    if p.old_clause in ("HJ-2026-A", "HJ-2026-C"):
        return "1:1 映射到同名新条款（条款ID不同，费率不变）", \
               f"{fd.OLD_SIGN_BATCH} 旧签；{fd.NEW_SIGN_BATCH} 重述", "确认（分类映射，净额0）"
    return "按新分类登记", fd.NEW_SIGN_BATCH, "确认"


def _ledger_new_target(p: fd.PaperRow) -> tuple[str, str, Any]:
    ng_overlap = fd.sum_new_grid(fd.WINDOW_OVERLAP)
    ng_h2 = fd.sum_new_grid(fd.WINDOW_H2)
    if p.kind == "H2_NEW":
        r = H2_FIRST_DATA + p.month - 7
        month_total_amt = round(sum(v[1] for (m, _c), v in ng_h2.items() if m == p.month), 2)
        return H2SHEET, f"P{r}", month_total_amt
    r = GRID_FIRST_DATA + p.month - 1
    if p.paper_id == "P21":
        return GRID2, "V10", ng_overlap[ (6, "PEND-OLD-D")][1]
    confirmed_amt = round(sum(ng_overlap.get((p.month, c), (0, 0.0))[1]
                               for c in ("XN-2026-A", "XN-2026-B1", "XN-2026-B2",
                                         "XN-2026-C1")), 2)
    return GRID2, f"Z{r}", confirmed_amt


# ---------------------------------------------------------------- 分配明细
def build_alloc_detail(book: Book, f: dict) -> None:
    ws = book.sheet(ALLOC)
    headers = ["分配ID", "纸面行号", "归属月", "窗口", "目标条款ID", "目标费类显示名",
               "分配金额(元)", "分配计费量(件)", "数量状态", "金额来源",
               "证据/规则ID", "签发范围", "变动分类桶", "同口径旧额对照",
               "同口径旧件对照", "→对应印发列", "↩回纸面行"]
    widths = [10, 9, 7, 15, 17, 26, 12, 12, 14, 14, 34, 38, 16, 13, 13, 22, 18]
    for c, (h, w) in enumerate(zip(headers, widths), start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 16,
                   "新口径分配明细（59 条：每条金额/基数都有来源、规则或凭据与签发范围）",
                   f["title"])
    ws.merge_range(1, 0, 1, 16,
                   "P 列链接到 04/05 表对应印发单元格（同一单元格可被多条分配汇总引用）；"
                   "Q 列回链 02 台账纸面行；M/N/O 列供 04 表差额桥 SUMIFS 统计引用。", f["subtitle"])
    ws.set_row(1, 26)
    for c, h in enumerate(headers, start=1):
        book.text(ws, ALLOC_HEADER_ROW, c, h, f["header_green"])

    for i, a in enumerate(fd.ALLOCS):
        r = ALLOC_FIRST_DATA + i
        values = [a.alloc_id, a.paper_id, a.month, a.window, a.target_clause,
                  a.target_name]
        for c, val in enumerate(values, start=1):
            if c == 3:
                book.num(ws, ALLOC, r, c, val, f["cell_center"])
            else:
                book.text(ws, r, c, str(val), f["cell"])
        book.num(ws, ALLOC, r, 7, a.amount, f["cell_money"])
        book.num(ws, ALLOC, r, 8, a.qty, f["cell_num"])
        for c, val in enumerate([a.qty_state, a.amount_source, a.evidence_rule,
                                 a.sign_scope, a.bucket, a.old_compare_amount,
                                 a.old_compare_qty], start=9):
            if c == 14:
                book.num(ws, ALLOC, r, c, val, f["cell_money"])
            elif c == 15:
                book.num(ws, ALLOC, r, c, val, f["cell_num"])
            else:
                fmt = f["warn"] if a.qty_state in ("PENDING_RULE", "QTY_MISSING", "QTY_POOL") and c == 9 else f["cell"]
                book.text(ws, r, c, val, fmt)
        target_sheet, target_cell, expected = _alloc_issue_target(a)
        book.link(ws, ALLOC, r, 16, internal_url(target_sheet, target_cell),
                  f"{target_sheet}!{target_cell}", f["link"],
                  paper_id=a.paper_id, alloc_id=a.alloc_id,
                  target_book=fd.NEW_BOOK, target_sheet=target_sheet,
                  target_cell=target_cell, expected=expected)
        ledger_r = LEDGER_ROW[a.paper_id]
        book.link(ws, ALLOC, r, 17, internal_url(LEDGER, f"A{ledger_r}"),
                  f"{LEDGER}!A{ledger_r}", f["link"],
                  paper_id=a.paper_id, alloc_id=a.alloc_id,
                  target_book=fd.NEW_BOOK, target_sheet=LEDGER,
                  target_cell=f"A{ledger_r}", expected=a.paper_id)
        ws.set_row(r - 1, 28)
    ws.autofilter(ALLOC_HEADER_ROW - 1, 0,
                   ALLOC_FIRST_DATA + len(fd.ALLOCS) - 1, 16)
    ws.freeze_panes(ALLOC_HEADER_ROW, 1)


def _alloc_issue_target(a: fd.Alloc) -> tuple[str, str, Any]:
    if a.window == fd.WINDOW_H2:
        r = H2_FIRST_DATA + a.month - 7
        col = H2_CLAUSE_AMT_COL[a.target_clause]
        ng = fd.sum_new_grid(fd.WINDOW_H2)
        expected = ng.get((a.month, a.target_clause), (0, 0.0))[1]
        return H2SHEET, f"{col_letter(col)}{r}", expected
    r = GRID_FIRST_DATA + a.month - 1
    if a.target_clause == "PEND-ANCHOR-QTY":
        qcol, _acol = GRID2_CLAUSE_COLS[a.target_clause]
        ng = fd.sum_new_grid(fd.WINDOW_OVERLAP)
        return GRID2, f"{col_letter(qcol)}{r}", ng.get((a.month, a.target_clause), (0, 0))[0]
    _qcol, acol = GRID2_CLAUSE_COLS[a.target_clause]
    ng = fd.sum_new_grid(fd.WINDOW_OVERLAP)
    return GRID2, f"{col_letter(acol)}{r}", ng.get((a.month, a.target_clause), (0, 0.0))[1]


def _month_bridge(m: int) -> dict[str, float]:
    comp = {"ab": 0.0, "ac": 0.0, "ad": 0.0, "ah": 0, "ai": 0, "aj": 0, "an": 0}
    for a in fd.ALLOCS:
        if a.month != m or a.window != fd.WINDOW_OVERLAP:
            continue
        if a.bucket == fd.BUCKET_BACKFILL:
            comp["ab"] = round(comp["ab"] + a.amount, 2)
            comp["ah"] += a.qty
        elif a.bucket == fd.BUCKET_CLASS_RATE:
            comp["ac"] = round(comp["ac"] + a.amount - a.old_compare_amount, 2)
            comp["ai"] += a.qty - a.old_compare_qty
        elif a.bucket == fd.BUCKET_PENDING:
            comp["ad"] = round(comp["ad"] + a.old_compare_amount, 2)
            comp["aj"] += a.old_compare_qty
        elif a.bucket == fd.BUCKET_ANCHOR_QTY:
            comp["an"] += a.qty
    return comp


# ---------------------------------------------------------------- 04 并排序列
def build_grid_compare(book: Book, f: dict) -> None:
    ws = book.sheet(GRID2)
    widths = {1: 8, 2: 9, 3: 10, 4: 9, 5: 10, 6: 9, 7: 10, 8: 9, 9: 10,
              10: 10, 11: 12, 12: 11, 13: 9, 14: 10, 15: 9, 16: 10, 17: 9,
              18: 10, 19: 9, 20: 10, 21: 11, 22: 11, 23: 11, 24: 11,
              25: 11, 26: 12, 27: 12, 28: 11, 29: 12, 30: 12, 31: 12,
              32: 12, 33: 10, 34: 10, 35: 10, 36: 11, 37: 11, 38: 11,
              39: 10, 40: 12, 41: 26}
    for c, w in widths.items():
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 40,
                   "同一组月份（2026-01..06）新旧口径并排两序列与互斥差额桥", f["title"])
    ws.merge_range(1, 0, 1, 40,
                   "旧序列统计自 02 台账 H1旧签行（与 01 签版保存值一致）；新序列统计自 03 分配明细"
                   "（现行证据状态：锚点第一类按下限12、第二类件数待交、18件在未分组池）。"
                   "桥列把差额拆成 补录/分类费率/待核停车/锚点件量 四个互斥项，校验差必须为 0。",
                   f["subtitle"])
    ws.set_row(1, 40)

    ws.merge_range(2, 0, 3, 0, "归属月", f["header"])
    ws.merge_range(2, 1, 2, 11,
                   "旧口径序列（" + fd.OLD_SIGN_BATCH + " 原签发冻结值）", f["group_old"])
    ws.merge_range(2, 12, 2, 26,
                   "新口径序列（" + fd.NEW_SIGN_BATCH + " 全年新版 · 现行证据状态）",
                   f["group_new"])
    ws.merge_range(2, 27, 2, 40,
                   "差额分解桥（互斥桶；金额单位元、件量单位件）", f["group_bridge"])

    sub = ["月份",
           "旧A件", "旧A额", "旧B件", "旧B额", "旧C件", "旧C额", "旧D件", "旧D额",
           "旧合计件", "旧合计额", "旧费率",
           "新A件", "新A额", "新B1件", "新B1额", "新B2件", "新B2额",
           "新C件", "新C额", "待核O4件", "待核O4额", "锚点池件", "锚点池额",
           "已确认件", "已确认额", "已确认费率",
           "补录额", "分类费率差", "待核停车额", "桥金额合计", "实际差额额", "金额校验差",
           "补录件", "分类件差", "待核停车件", "桥件合计", "实际差额件", "件校验差",
           "锚点未闭合件", "新费率可确认性"]
    for c, h in enumerate(sub, start=1):
        if c == 1:
            continue
        fmt = f["header"] if c <= 12 else (f["header_green"] if c <= 27 else f["header_amber"])
        book.text(ws, 4, c, h, fmt)
    ws.set_row(2, 22)
    ws.set_row(3, 30)

    og = fd.sum_old_grid()
    ng = fd.sum_new_grid(fd.WINDOW_OVERLAP)
    old_clause_cols = [("HJ-2026-A", 2, 3), ("HJ-2026-B", 4, 5),
                       ("HJ-2026-C", 6, 7), ("HJ-2026-D", 8, 9)]
    new_clause_cols = [("XN-2026-A", 13, 14), ("XN-2026-B1", 15, 16),
                       ("XN-2026-B2", 17, 18), ("XN-2026-C1", 19, 20),
                       ("PEND-OLD-D", 21, 22), ("PEND-ANCHOR-QTY", 23, 24)]

    for m in range(1, 7):
        r = GRID_FIRST_DATA + m - 1
        bridge = _month_bridge(m)
        book.num(ws, GRID2, r, 1, m, f["cell_center"])
        for clause, qcol, acol in old_clause_cols:
            qty, amount = og.get((m, clause), (0, 0.0))
            qf = (f"=SUMIFS({qsheet(LEDGER)}!$H:$H,{qsheet(LEDGER)}!$D:$D,$A{r},"
                  f"{qsheet(LEDGER)}!$F:$F,\"{clause}\",{qsheet(LEDGER)}!$E:$E,\"H1旧签\")")
            af = (f"=SUMIFS({qsheet(LEDGER)}!$I:$I,{qsheet(LEDGER)}!$D:$D,$A{r},"
                  f"{qsheet(LEDGER)}!$F:$F,\"{clause}\",{qsheet(LEDGER)}!$E:$E,\"H1旧签\")")
            book.formula(ws, GRID2, r, qcol, qf, qty, f["cell_num"])
            book.formula(ws, GRID2, r, acol, af, round(amount, 2), f["cell_money"])
        old_q = sum(og.get((m, c), (0, 0.0))[0] for c, _, _ in old_clause_cols)
        old_a = round(sum(og.get((m, c), (0, 0.0))[1] for c, _, _ in old_clause_cols), 2)
        book.formula(ws, GRID2, r, 10, f"=B{r}+D{r}+F{r}+H{r}", old_q, f["total_num"])
        book.formula(ws, GRID2, r, 11, f"=C{r}+E{r}+G{r}+I{r}", old_a, f["total_money"])
        book.formula(ws, GRID2, r, 12, f"=K{r}/J{r}",
                     round(old_a / old_q, 10), f["cell_rate"])

        for clause, qcol, acol in new_clause_cols:
            qty, amount = ng.get((m, clause), (0, 0.0))
            qf = (f"=SUMIFS({qsheet(ALLOC)}!$H:$H,{qsheet(ALLOC)}!$C:$C,$A{r},"
                  f"{qsheet(ALLOC)}!$E:$E,\"{clause}\")")
            af = (f"=SUMIFS({qsheet(ALLOC)}!$G:$G,{qsheet(ALLOC)}!$C:$C,$A{r},"
                  f"{qsheet(ALLOC)}!$E:$E,\"{clause}\")")
            book.formula(ws, GRID2, r, qcol, qf, qty, f["cell_num"])
            book.formula(ws, GRID2, r, acol, af, round(amount, 2), f["cell_money"])
        conf_q = sum(ng.get((m, c), (0, 0))[0] for c in
                     ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1"))
        conf_a = round(sum(ng.get((m, c), (0, 0.0))[1] for c in
                           ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1")), 2)
        book.formula(ws, GRID2, r, 25, f"=M{r}+O{r}+Q{r}+S{r}", conf_q, f["total_num"])
        book.formula(ws, GRID2, r, 26, f"=N{r}+P{r}+R{r}+T{r}", conf_a, f["total_money"])
        book.formula(ws, GRID2, r, 27, f"=Z{r}/Y{r}",
                     round(conf_a / conf_q, 10), f["cell_rate"])

        book.formula(ws, GRID2, r, 28,
                     f"=SUMIFS({qsheet(ALLOC)}!$G:$G,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_BACKFILL}\")",
                     bridge["ab"], f["cell_money"])
        book.formula(ws, GRID2, r, 29,
                     f"=SUMIFS({qsheet(ALLOC)}!$G:$G,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")"
                     f"-SUMIFS({qsheet(ALLOC)}!$N:$N,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")",
                     bridge["ac"], f["cell_money"])
        book.formula(ws, GRID2, r, 30,
                     f"=SUMIFS({qsheet(ALLOC)}!$N:$N,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_PENDING}\")",
                     bridge["ad"], f["cell_money"])
        ae = round(bridge["ab"] + bridge["ac"] - bridge["ad"], 2)
        af = round(conf_a - old_a, 2)
        book.formula(ws, GRID2, r, 31, f"=AB{r}+AC{r}-AD{r}", ae, f["cell_money"])
        book.formula(ws, GRID2, r, 32, f"=Z{r}-K{r}", af, f["cell_money"])
        book.formula(ws, GRID2, r, 33, f"=AF{r}-AE{r}", round(af - ae, 6), f["cell_num"])

        book.formula(ws, GRID2, r, 34,
                     f"=SUMIFS({qsheet(ALLOC)}!$H:$H,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_BACKFILL}\")",
                     bridge["ah"], f["cell_num"])
        book.formula(ws, GRID2, r, 35,
                     f"=SUMIFS({qsheet(ALLOC)}!$H:$H,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")"
                     f"-SUMIFS({qsheet(ALLOC)}!$O:$O,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")",
                     bridge["ai"], f["cell_num"])
        book.formula(ws, GRID2, r, 36,
                     f"=SUMIFS({qsheet(ALLOC)}!$O:$O,{qsheet(ALLOC)}!$C:$C,$A{r},"
                     f"{qsheet(ALLOC)}!$M:$M,\"{fd.BUCKET_PENDING}\")",
                     bridge["aj"], f["cell_num"])
        book.formula(ws, GRID2, r, 40, f"=W{r}", bridge["an"], f["cell_num"])
        ak = bridge["ah"] + bridge["ai"] - bridge["aj"] - bridge["an"]
        al = conf_q - old_q
        book.formula(ws, GRID2, r, 37, f"=AH{r}+AI{r}-AJ{r}-AN{r}", ak, f["cell_num"])
        book.formula(ws, GRID2, r, 38, f"=Y{r}-J{r}", al, f["cell_num"])
        book.formula(ws, GRID2, r, 39, f"=AL{r}-AK{r}", al - ak, f["cell_num"])

        if bridge["an"] > 0 or bridge["aj"] > 0:
            status_text = ("存在待核基数：锚点18件未分组，费率见06闸门" if bridge["an"]
                           else "存在待核基数：P21 规则未签 100/20")
            book.text(ws, r, 41, status_text, f["warn"])
        else:
            book.text(ws, r, 41, "可按已确认基数计算", f["cell_center"])
        ws.set_row(r - 1, 26)

    tr = 11
    book.text(ws, tr, 1, "共同组合计", f["total"])
    sum_cols_num = [2, 4, 6, 8, 10, 13, 15, 17, 19, 21, 23, 25,
                    34, 35, 36, 37, 38, 39, 40]
    sum_cols_money = [3, 5, 7, 9, 11, 14, 16, 18, 20, 22, 24, 26,
                     28, 29, 30, 31, 32, 33]
    for c in sum_cols_num + sum_cols_money:
        cl = col_letter(c)
        cached = 0
        for m in range(1, 7):
            r = GRID_FIRST_DATA + m - 1
            if c in sum_cols_num:
                cached += _cell_cached_int(og, ng, bridge_cache, m, c)
            else:
                cached += _cell_cached_money(og, ng, bridge_cache, m, c)
        fmt = f["total_num"] if c in sum_cols_num else f["total_money"]
        book.formula(ws, GRID2, tr, c, f"=SUM({cl}5:{cl}10)",
                     round(cached, 6), fmt)
    book.formula(ws, GRID2, tr, 12, "=K11/J11",
                 round(fd.EXPECTED_OLD_TOTAL_AMOUNT / fd.EXPECTED_OLD_TOTAL_QTY, 10),
                 f["cell_rate"])
    book.formula(ws, GRID2, tr, 27, "=Z11/Y11",
                 round(fd.EXPECTED_OVERLAP_NEW_CONFIRMED_AMOUNT /
                       fd.EXPECTED_OVERLAP_NEW_CONFIRMED_QTY_NOW, 10), f["cell_rate"])
    book.text(ws, tr, 41, "合计含待核基数时费率仅供参考", f["warn"])

    conclusion = ('=IF(AND(ROUND(AG11,6)=0,ROUND(AM11,6)=0),"共同月份组差额桥闭合：'
                  '新确认额 "&TEXT(Z11,"0.00")&" − 旧签额 "&TEXT(K11,"0.00")&" = '
                  '"&TEXT(AF11,"0.00")&" 元；件量 "&Y11&" − "&J11&" = "&AL11&'
                  '" 件（补录/分类/待核/锚点逐项可追）","桥接异常")')
    conclusion_text = (
        "共同月份组差额桥闭合：新确认额 4627.00 − 旧签额 4482.00 = 145.00 元；"
        "件量 1351 − 1329 = 22 件（补录/分类/待核/锚点逐项可追）")
    book.formula(ws, GRID2, 12, 1, conclusion, conclusion_text, f["ok"])
    ws.set_row(11, 24)
    book.text(ws, 14, 1, "证据闸门与补交情景 →", f["label"])
    book.link(ws, GRID2, 14, 3, internal_url(GATE, "A1"),
              f"打开 {GATE}", f["link"], target_book=fd.NEW_BOOK,
              target_sheet=GATE, target_cell="A1")
    ws.freeze_panes(4, 1)


bridge_cache = {m: _month_bridge(m) for m in range(1, 7)}


def _cell_cached_int(og, ng, cache, m, c):
    r = GRID_FIRST_DATA + m - 1
    old_map = {2: ("HJ-2026-A", 0), 4: ("HJ-2026-B", 0), 6: ("HJ-2026-C", 0),
               8: ("HJ-2026-D", 0), 10: None}
    new_map = {13: "XN-2026-A", 15: "XN-2026-B1", 17: "XN-2026-B2",
               19: "XN-2026-C1", 21: "PEND-OLD-D", 23: "PEND-ANCHOR-QTY", 25: None}
    if c in old_map and old_map[c]:
        return og.get((m, old_map[c][0]), (0, 0.0))[0]
    if c == 10:
        return sum(og.get((m, cl), (0, 0.0))[0] for cl in
                   ("HJ-2026-A", "HJ-2026-B", "HJ-2026-C", "HJ-2026-D"))
    if c in new_map and new_map[c]:
        return ng.get((m, new_map[c]), (0, 0))[0]
    if c == 25:
        return sum(ng.get((m, cl), (0, 0))[0] for cl in
                   ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1"))
    b = cache[m]
    return {34: b["ah"], 35: b["ai"], 36: b["aj"], 37: b["ah"] + b["ai"] - b["aj"] - b["an"],
            38: (sum(ng.get((m, cl), (0, 0))[0] for cl in
                     ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1"))
                 - sum(og.get((m, cl), (0, 0.0))[0] for cl in
                       ("HJ-2026-A", "HJ-2026-B", "HJ-2026-C", "HJ-2026-D"))),
            39: 0, 40: b["an"]}.get(c, 0)


def _cell_cached_money(og, ng, cache, m, c):
    old_amt = {3: "HJ-2026-A", 5: "HJ-2026-B", 7: "HJ-2026-C", 9: "HJ-2026-D",
               11: None}
    new_amt = {14: "XN-2026-A", 16: "XN-2026-B1", 18: "XN-2026-B2",
               20: "XN-2026-C1", 22: "PEND-OLD-D", 24: "PEND-ANCHOR-QTY", 26: None}
    if c in old_amt and old_amt[c]:
        return og.get((m, old_amt[c]), (0, 0.0))[1]
    if c == 11:
        return round(sum(og.get((m, cl), (0, 0.0))[1] for cl in
                          ("HJ-2026-A", "HJ-2026-B", "HJ-2026-C", "HJ-2026-D")), 2)
    if c in new_amt and new_amt[c]:
        return ng.get((m, new_amt[c]), (0, 0.0))[1]
    if c == 26:
        return round(sum(ng.get((m, cl), (0, 0.0))[1] for cl in
                         ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1")), 2)
    b = cache[m]
    conf_a = round(sum(ng.get((m, cl), (0, 0.0))[1] for cl in
                       ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1")), 2)
    old_a = round(sum(og.get((m, cl), (0, 0.0))[1] for cl in
                      ("HJ-2026-A", "HJ-2026-B", "HJ-2026-C", "HJ-2026-D")), 2)
    ae = round(b["ab"] + b["ac"] - b["ad"], 2)
    af = round(conf_a - old_a, 2)
    return {28: b["ab"], 29: b["ac"], 30: b["ad"], 31: ae, 32: af, 33: 0}.get(c, 0)


# ---------------------------------------------------------------- 05 H2 + 累计费率
def build_h2_cumulative(book: Book, f: dict) -> None:
    ws = book.sheet(H2SHEET)
    widths = [10, 7, 9, 10, 9, 10, 9, 10, 9, 10, 9, 11, 9, 10, 11, 12, 11]
    for c, w in enumerate(widths, start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 16,
                   "下半年新增费用与基数（2026-07..12，月份范围扩展，单列不进 1-6 月桥）",
                   f["title"])
    ws.merge_range(1, 0, 1, 16,
                   "A 块按新条款月度统计（SUMIFS 引用 03 分配明细）；B 块对跨月重开的"
                   "专项处理费 8.00→9.50 用累计金额、累计件量两项口径分段核对。", f["subtitle"])
    ws.set_row(1, 28)

    headers = ["月份", "月序", "新A件", "新A额", "新B1件", "新B1额", "新B2件", "新B2额",
               "新C1件", "新C1额", "新C2件", "新C2额", "新E件", "新E额",
               "月新增件合计", "月新增额合计", "当月综合费率"]
    for c, h in enumerate(headers, start=1):
        book.text(ws, 3, c, h, f["header_green"])
    ng = fd.sum_new_grid(fd.WINDOW_H2)
    clause_pairs = [("XN-2026-A", 3, 4), ("XN-2026-B1", 5, 6),
                     ("XN-2026-B2", 7, 8), ("XN-2026-C1", 9, 10),
                     ("XN-2026-C2", 11, 12), ("XN-2026-E", 13, 14)]
    for k, m in enumerate(range(7, 13)):
        r = H2_FIRST_DATA + k
        book.text(ws, r, 1, f"{m}月", f["cell_center"])
        book.num(ws, H2SHEET, r, 2, m, f["cell_center"])
        for clause, qcol, acol in clause_pairs:
            qty, amount = ng.get((m, clause), (0, 0.0))
            qf = (f"=SUMIFS({qsheet(ALLOC)}!$H:$H,{qsheet(ALLOC)}!$C:$C,$B{r},"
                  f"{qsheet(ALLOC)}!$E:$E,\"{clause}\")")
            af = (f"=SUMIFS({qsheet(ALLOC)}!$G:$G,{qsheet(ALLOC)}!$C:$C,$B{r},"
                  f"{qsheet(ALLOC)}!$E:$E,\"{clause}\")")
            book.formula(ws, H2SHEET, r, qcol, qf, qty, f["cell_num"])
            book.formula(ws, H2SHEET, r, acol, af, round(amount, 2), f["cell_money"])
        book.formula(ws, H2SHEET, r, 15,
                     f"=C{r}+E{r}+G{r}+I{r}+K{r}+M{r}",
                     sum(ng.get((m, c), (0, 0))[0] for c, *_ in clause_pairs),
                     f["total_num"])
        month_amt = round(sum(ng.get((m, c), (0, 0.0))[1] for c, *_ in clause_pairs), 2)
        month_qty = sum(ng.get((m, c), (0, 0))[0] for c, *_ in clause_pairs)
        book.formula(ws, H2SHEET, r, 16,
                     f"=D{r}+F{r}+H{r}+J{r}+L{r}+N{r}", month_amt, f["total_money"])
        book.formula(ws, H2SHEET, r, 17, f"=P{r}/O{r}",
                     round(month_amt / month_qty, 10), f["cell_rate"])
    tr = 10
    book.text(ws, tr, 1, "H2合计", f["total"])
    book.text(ws, tr, 2, "7-12", f["total"])
    qty_col_clause = {3: "XN-2026-A", 5: "XN-2026-B1", 7: "XN-2026-B2",
                      9: "XN-2026-C1", 11: "XN-2026-C2", 13: "XN-2026-E"}
    for c in [3, 5, 7, 9, 11, 13, 15]:
        cl = col_letter(c)
        if c == 15:
            cached = fd.EXPECTED_H2_QTY
        else:
            cached = sum(ng.get((m, qty_col_clause[c]), (0, 0))[0]
                         for m in range(7, 13))
        book.formula(ws, H2SHEET, tr, c, f"=SUM({cl}4:{cl}9)", cached, f["total_num"])
    for c in [4, 6, 8, 10, 12, 14, 16]:
        cl = col_letter(c)
        clause = {4: "XN-2026-A", 6: "XN-2026-B1", 8: "XN-2026-B2",
                  10: "XN-2026-C1", 12: "XN-2026-C2", 14: "XN-2026-E",
                  16: None}[c]
        cached = (fd.EXPECTED_H2_AMOUNT if c == 16 else
                  round(sum(ng.get((m, clause), (0, 0.0))[1] for m in range(7, 13)), 2))
        book.formula(ws, H2SHEET, tr, c, f"=SUM({cl}4:{cl}9)", cached, f["total_money"])
    book.formula(ws, H2SHEET, tr, 17, "=P10/O10",
                 round(fd.EXPECTED_H2_AMOUNT / fd.EXPECTED_H2_QTY, 10), f["cell_rate"])

    # B 块：累计口径核对 C 费率重开
    ws.merge_range(11, 0, 11, 10,
                   "跨月重开费率核对 · NEW-C 专项处理费（JG-FY-09：M7-8 @8.00，M9-12 @9.50）",
                   f["group_bridge"])
    cum_headers = ["月份", "当月C件", "当月C额", "累计C件", "累计C额", "累计费率",
                   "当月增量件", "当月增量额", "当月费率", "适用条款/费率", "核对结论"]
    for c, h in enumerate(cum_headers, start=1):
        book.text(ws, 13, c, h, f["header_amber"])
    c_monthly = [(30, 240.0, "XN-2026-C1 @8.00", 8.0),
                 (32, 256.0, "XN-2026-C1 @8.00", 8.0),
                 (35, 332.5, "XN-2026-C2 @9.50", 9.5),
                 (38, 361.0, "XN-2026-C2 @9.50", 9.5),
                 (40, 380.0, "XN-2026-C2 @9.50", 9.5),
                 (42, 399.0, "XN-2026-C2 @9.50", 9.5)]
    cum_q = cum_a = 0
    for k, (qty, amt, clause_text, reg_rate) in enumerate(c_monthly):
        r = 15 + k
        block_r = H2_FIRST_DATA + k  # A 块对应行 4..9
        book.text(ws, r, 1, f"{7 + k}月", f["cell_center"])
        book.formula(ws, H2SHEET, r, 2, f"=I{block_r}+K{block_r}", qty, f["cell_num"])
        book.formula(ws, H2SHEET, r, 3, f"=J{block_r}+L{block_r}", amt, f["cell_money"])
        cum_q += qty
        cum_a = round(cum_a + amt, 2)
        if k == 0:
            book.formula(ws, H2SHEET, r, 4, f"=B{r}", qty, f["cell_num"])
            book.formula(ws, H2SHEET, r, 5, f"=C{r}", amt, f["cell_money"])
        else:
            book.formula(ws, H2SHEET, r, 4, f"=D{r - 1}+B{r}", cum_q, f["cell_num"])
            book.formula(ws, H2SHEET, r, 5, f"=E{r - 1}+C{r}", cum_a, f["cell_money"])
        book.formula(ws, H2SHEET, r, 6, f"=E{r}/D{r}", round(cum_a / cum_q, 10),
                     f["cell_rate"])
        book.formula(ws, H2SHEET, r, 7, f"=B{r}", qty, f["cell_num"])
        book.formula(ws, H2SHEET, r, 8, f"=C{r}", amt, f["cell_money"])
        book.formula(ws, H2SHEET, r, 9, f"=H{r}/G{r}",
                     round(amt / qty, 10), f["cell_rate"])
        book.text(ws, r, 10, clause_text, f["cell"])
        book.formula(ws, H2SHEET, r, 11,
                     f'=IF(ROUND(I{r}-{reg_rate},6)=0,"一致（"&TEXT({reg_rate},"0.00")&"）","差异")',
                     f"一致（{reg_rate:.2f}）", f["ok"])

    leg_headers = ["费率段", "月份范围", "段累计件", "段累计额", "段费率",
                   "登记费率", "结论"]
    for c, h in enumerate(leg_headers, start=1):
        book.text(ws, 22, c, h, f["header"])
    legs = [
        (23, "重开前腿 XN-2026-C1", "2026-07..08", "=D16", "=E16",
         fd.EXPECTED_C_LEG1_QTY, fd.EXPECTED_C_LEG1_AMOUNT,
         "=D23/C23", fd.EXPECTED_C_LEG1_RATE, 8.0,
         '=IF(ROUND(E23-F23,6)=0,"两项累计口径一致：8.00","差异")',
         "两项累计口径一致：8.00"),
        (24, "重开后腿 XN-2026-C2", "2026-09..12", "=D20-D16", "=E20-E16",
         fd.EXPECTED_C_LEG2_QTY, fd.EXPECTED_C_LEG2_AMOUNT,
         "=D24/C24", fd.EXPECTED_C_LEG2_RATE, 9.5,
         '=IF(ROUND(E24-F24,6)=0,"两项累计口径一致：9.50","差异")',
         "两项累计口径一致：9.50"),
        (25, "下半年合计（混合加权，备忘）", "2026-07..12", "=D20", "=E20",
         217, 1968.5,
         "=D25/C25", None, None,
         '="混合费率 "&TEXT(E25,"0.0000")&"（非条款费率，仅供参考）"',
         f"混合费率 {1968.5 / 217:.4f}（非条款费率，仅供参考）"),
    ]
    for (r, name, span, qf, af, qcached, acached, ratef, rate_cached,
         reg, checkf, check_text) in legs:
        book.text(ws, r, 1, name, f["cell"])
        book.text(ws, r, 2, span, f["cell_center"])
        book.formula(ws, H2SHEET, r, 3, qf, qcached, f["cell_num"])
        book.formula(ws, H2SHEET, r, 4, af, acached, f["cell_money"])
        book.formula(ws, H2SHEET, r, 5, ratef,
                     round(acached / qcached, 10) if qcached else 0, f["cell_rate"])
        if reg is None:
            book.text(ws, r, 6, "—", f["cell_center"])
        else:
            book.num(ws, H2SHEET, r, 6, reg, f["cell_rate2"])
        book.formula(ws, H2SHEET, r, 7, checkf, check_text, f["ok"])
    book.text(ws, 27, 1,
               "核对方法：以累计金额 E 列与累计件量 D 列两项口径为锚；重开段费率=段末累计差之商，"
               "直接验证 JG-FY-09 的 8.00→9.50，不依赖逐月主观归类；03 差额版 05 表有同式独立副本。",
               f["note"])
    ws.merge_range(26, 0, 27, 10,
                   "核对方法：以累计金额 E 列与累计件量 D 列两项口径为锚；重开段费率=段末累计差之商，"
                   "直接验证 JG-FY-09 的 8.00→9.50，不依赖逐月主观归类；03 差额版 05 表有同式独立副本。",
                   f["note"])
    ws.freeze_panes(3, 2)


# ---------------------------------------------------------------- 06 待核闸门
def build_gate(book: Book, f: dict) -> None:
    ws = book.sheet(GATE)
    widths = [22, 22, 12, 26, 30, 13, 12, 34, 34, 30, 20, 18]
    for c, w in enumerate(widths, start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 11,
                   "待核与补交闸门：未签规则的金额/基数留待核；锚点费率按补交件数条件展示",
                   f["title"])
    ws.merge_range(1, 0, 1, 11,
                   "本表现行状态与补交情景分开保存：B15 为现行录入（空=未补交，费率显示待核）；"
                   "B28 为登记补交凭据支撑的情景值 12，公式给出可确认费率。两套结果都带缓存值，可被独立核验。",
                   f["subtitle"])
    ws.set_row(1, 30)

    book.text(ws, 3, 1, "一、未获签补分规则/证据不全的待核登记", f["label"])
    h1 = ["待核ID", "纸面行ID", "归属月", "旧条款/科目", "拟拆去向", "待核金额",
          "待核件量", "缺失要件", "规则/凭据状态", "签发范围/来源", "定位链接"]
    for c, h in enumerate(h1, start=1):
        book.text(ws, 4, c, h, f["header_amber"])
    pending_rows = [
        ("PEND-O4", "P21", 6, "HJ-2026-D 杂项处理费",
         "拟拆 XN-2026-D1 杂项复核费 / D2 杂项归档费", 100.0, 20,
         f"补分规则 {fd.RULE_O4_DRAFT} 未获签；无分项金额/件数凭据",
         "未签-全量待核",
         f"旧签 {fd.OLD_SIGN_BATCH} 含 P21；新版 {fd.NEW_SIGN_BATCH} 不分配",
         GRID2, "V10", 100.0),
        ("PEND-ANCHOR-QTY", "P10", 4, "HJ-2026-B 分拣作业费",
         "XN-2026-B1/B2（金额已由 72/48 凭据分至两类）", 0.0, 18,
         "第二类实际件数未补交；专用规则 " + fd.RULE_ANCHOR_DRAFT + " 未签；18=30−已确认下限12",
         "金额凭据已获签；件数仅 EV-QTY-S1 确认≥12 到第一类",
         f"金额来源 {fd.ANCHOR_AMT_EVIDENCE_B1}/{fd.ANCHOR_AMT_EVIDENCE_B2}；"
         f"件数下限 {fd.ANCHOR_QTY_EVIDENCE_B1}",
         GRID2, "W8", 18),
    ]
    for i, row in enumerate(pending_rows):
        r = 5 + i
        pid, paper, month, clause, dest, amt, qty, missing, status, scope, tsheet, tcell, expected = row
        vals = [pid, paper, month, clause, dest]
        for c, val in enumerate(vals, start=1):
            if c == 3:
                book.num(ws, GATE, r, c, val, f["cell_center"])
            else:
                book.text(ws, r, c, val, f["cell"])
        book.num(ws, GATE, r, 6, amt, f["warn"] if amt else f["cell_money"])
        book.num(ws, GATE, r, 7, qty, f["warn"] if qty else f["cell_num"])
        book.text(ws, r, 8, missing, f["cell"])
        book.text(ws, r, 9, status, f["cell"])
        book.text(ws, r, 10, scope, f["cell"])
        book.link(ws, GATE, r, 11, internal_url(tsheet, tcell),
                  f"{tsheet}!{tcell}", f["link"], paper_id=paper,
                  target_book=fd.NEW_BOOK, target_sheet=tsheet,
                  target_cell=tcell, expected=expected)
        ws.set_row(r - 1, 44)
    book.text(ws, 7, 1, "待核合计", f["total"])
    book.formula(ws, GATE, 7, 6, "=SUM(F5:F6)", 100.0, f["total_money"])
    book.formula(ws, GATE, 7, 7, "=SUM(G5:G6)", 38, f["total_num"])
    book.text(ws, 7, 8, "金额待核 100（P21）；件量待核 38 = P21 的20 + 锚点池18", f["cell"])

    ws.merge_range(8, 0, 8, 11,
                   "二、锚点小账 P10：同一个旧科目 120 元 / 30 件的证据闸门", f["group_bridge"])
    book.text(ws, 10, 1, "项目", f["header"])
    book.text(ws, 10, 2, "第一类 XN-2026-B1 分拣一类费", f["header_green"])
    book.text(ws, 10, 3, "第二类 XN-2026-B2 分拣二类费", f["header_green"])
    book.text(ws, 10, 4, "合计/校验", f["header"])
    book.text(ws, 11, 1, "获签金额凭据（元）", f["label"])
    book.num(ws, GATE, 11, 2, fd.ANCHOR_B1_AMOUNT, f["cell_money"])
    book.num(ws, GATE, 11, 3, fd.ANCHOR_B2_AMOUNT, f["cell_money"])
    book.formula(ws, GATE, 11, 4, "=B11+C11", 120.0, f["total_money"])
    book.text(ws, 12, 1, "金额凭据号（两类独立）", f["label"])
    book.text(ws, 12, 2, f"{fd.ANCHOR_AMT_EVIDENCE_B1}（独立获签）", f["cell"])
    book.text(ws, 12, 3, f"{fd.ANCHOR_AMT_EVIDENCE_B2}（独立获签）", f["cell"])
    book.text(ws, 12, 4, "两份凭据独立，合计 120=旧口径总额", f["cell"])
    book.text(ws, 13, 1, "件数凭据现状", f["label"])
    book.text(ws, 13, 2, f"{fd.ANCHOR_QTY_EVIDENCE_B1}：至少 {fd.ANCHOR_QTY_FLOOR_B1} 件确认到第一类（下限，非确定数）",
              f["warn"])
    book.text(ws, 13, 3, "第二类实际件数凭据暂缺", f["warn"])
    book.text(ws, 13, 4, f"旧口径总量 {fd.ANCHOR_OLD_QTY} 件（P10 旧签印列）", f["cell"])

    book.text(ws, 15, 1, "【现行版次】补交第二类实际件数录入 →", f["label"])
    ws.write_blank(14, 1, None, f["input"])
    ws.data_validation("B15", {
        "validate": "integer", "criteria": "between", "minimum": 0, "maximum": 30,
        "input_title": "补交第二类件数",
        "input_message": "录入补交的第二类实际件数；留空表示尚未补交，费率保持待核。"})
    ws.merge_range(14, 2, 14, 11,
                   "B15 留空＝尚未补交：下方现行费率显示「待补交」；不得把第一类下限 12 当作第二类分母。",
                   f["note"])
    for c, h in enumerate(["口径", "获签金额", "有效分母", "可确认费率", "状态说明"], start=1):
        book.text(ws, 16, c, h, f["header"])
    book.text(ws, 17, 1, "第一类（现行）", f["cell"])
    book.num(ws, GATE, 17, 2, fd.ANCHOR_B1_AMOUNT, f["cell_money"])
    book.formula(ws, GATE, 17, 3,
                 '=IF($B$15="","仅下限12，非确定分母",30-$B$15)',
                 "仅下限12，非确定分母", f["cell_center"])
    book.formula(ws, GATE, 17, 4,
                 '=IF($B$15="","待补交第二类件数后确认",B17/(30-$B$15))',
                 "待补交第二类件数后确认", f["warn"])
    book.text(ws, 17, 5, "闭合推导：第一类实际件数 = 旧总量30 − 第二类补交数", f["cell"])
    book.text(ws, 18, 1, "第二类（现行）", f["cell"])
    book.num(ws, GATE, 18, 2, fd.ANCHOR_B2_AMOUNT, f["cell_money"])
    book.formula(ws, GATE, 18, 3, '=IF($B$15="","无有效分母",$B$15)',
                 "无有效分母", f["cell_center"])
    book.formula(ws, GATE, 18, 4,
                 '=IF($B$15="","待补交第二类件数后确认",B18/$B$15)',
                 "待补交第二类件数后确认", f["warn"])
    book.text(ws, 18, 5, "严禁引用第一类已确认下限 12 作为本类分母（防双充）", f["warn"])
    book.text(ws, 19, 1, "件量闭合状态", f["label"])
    book.formula(ws, GATE, 19, 4,
                 '=IF($B$15="","待补交",IF((30-$B$15)+$B$15=30,"30=第一类推导+第二类补交，闭合","证据冲突"))',
                 "待补交", f["warn"])

    ws.merge_range(20, 0, 20, 11,
                   "错误用法隔离区（禁止入表的算法，仅留痕对照；核验器会确认其未进入正式序列）",
                   f["warn"])
    for c, h in enumerate(["错误算法", "误用分母", "错误费率", "错误原因"], start=1):
        book.text(ws, 22, c, h, f["header"])
    book.text(ws, 23, 1, "第一类：72 ÷ 已确认下限 12", f["cell"])
    book.num(ws, GATE, 23, 2, 12, f["cell_num"])
    book.formula(ws, GATE, 23, 3, "=B11/B23", 6.0, f["cell_rate2"])
    book.text(ws, 23, 4, "12 是「至少」下限而非确定件量；用它算出的 6.00 不是可确认费率", f["cell"])
    book.text(ws, 24, 1, "第二类：48 ÷ 同一个 12", f["cell"])
    book.num(ws, GATE, 24, 2, 12, f["cell_num"])
    book.formula(ws, GATE, 24, 3, "=C11/B24", 4.0, f["cell_rate2"])
    book.text(ws, 24, 4, "把同一个已确认数同时充作两个新类分母＝重复计数，禁止", f["cell"])
    book.formula(ws, GATE, 25, 1,
                 '=IF(AND(ROUND(C23,2)=6,ROUND(C24,2)=4),"错误演示已隔离：12 不得双充分母；'
                 '正确分母见下方补交情景 C30/C31","")',
                 "错误演示已隔离：12 不得双充分母；正确分母见下方补交情景 C30/C31", f["ok"])

    ws.merge_range(26, 0, 26, 11,
                   "三、补交后新版展示：登记凭据 " + fd.ANCHOR_SUPPLEMENT_EVIDENCE +
                   "（2026-12-08 登记）第二类实际件数 = " + str(fd.ANCHOR_SUPPLEMENT_Q2),
                   f["group_new"])
    book.text(ws, 28, 1, "情景输入：补交第二类件数（有凭据）", f["label"])
    book.num(ws, GATE, 28, 2, fd.ANCHOR_SUPPLEMENT_Q2, f["input"])
    ws.merge_range(27, 2, 27, 11,
                   "B28 为登记情景值；第一类件数按旧总量闭合推导 30−12=18（与「至少12」一致）。",
                   f["note"])
    for c, h in enumerate(["补交情景口径", "获签金额", "有效分母", "可确认费率", "确认状态"], start=1):
        book.text(ws, 29, c, h, f["header_green"])
    book.text(ws, 30, 1, "第一类 XN-2026-B1", f["cell"])
    book.num(ws, GATE, 30, 2, fd.ANCHOR_B1_AMOUNT, f["cell_money"])
    book.formula(ws, GATE, 30, 3, "=30-$B$28", 18, f["cell_num"])
    book.formula(ws, GATE, 30, 4, "=B30/C30", 4.0, f["cell_rate"])
    book.formula(ws, GATE, 30, 5,
                 '=IF(AND(C30>=12,C30+C31=30),"可确认：72/18=4.00 元/件（与旧口径同率）","证据冲突")',
                 "可确认：72/18=4.00 元/件（与旧口径同率）", f["ok"])
    book.text(ws, 31, 1, "第二类 XN-2026-B2", f["cell"])
    book.num(ws, GATE, 31, 2, fd.ANCHOR_B2_AMOUNT, f["cell_money"])
    book.formula(ws, GATE, 31, 3, "=$B$28", 12, f["cell_num"])
    book.formula(ws, GATE, 31, 4, "=B31/C31", 4.0, f["cell_rate"])
    book.formula(ws, GATE, 31, 5, '=IF(C31>0,"可确认：48/12=4.00 元/件","待补交")',
                 "可确认：48/12=4.00 元/件", f["ok"])
    book.text(ws, 32, 1, "合计/闭合", f["total"])
    book.formula(ws, GATE, 32, 2, "=B30+B31", 120.0, f["total_money"])
    book.formula(ws, GATE, 32, 3, "=C30+C31", 30, f["total_num"])
    book.formula(ws, GATE, 32, 4, "=B32/C32", 4.0, f["cell_rate"])
    final_check = ('=IF(AND(ROUND(D30,4)=4,ROUND(D31,4)=4,B32=120,C32=30),'
                   '"补交后费率可确认：两类均 4.00 元/件，旧口径 120/30 闭合，分类变化不改变锚点总额",'
                   '"未闭合")')
    book.formula(ws, GATE, 32, 5, final_check,
                 "补交后费率可确认：两类均 4.00 元/件，旧口径 120/30 闭合，分类变化不改变锚点总额",
                 f["ok"])
    book.text(ws, 34, 1,
              "注：04 表现行序列按证据现状统计；本情景与 03 差额版 `04_补交后费率确认` 同式同值。"
              "B15 录入 0..30 任意值可实时试算现行块，但只有 B28=12 有补交凭据支撑。", f["note"])
    ws.merge_range(33, 0, 34, 11,
                  "注：04 表现行序列按证据现状统计；本情景与 03 差额版 `04_补交后费率确认` 同式同值。"
                  "B15 录入 0..30 任意值可实时试算现行块，但只有 B28=12 有补交凭据支撑。", f["note"])
    book.link(ws, GATE, 36, 1, external_url(fd.DIFF_BOOK, "04_补交后费率确认", "A1"),
              f"打开 {fd.DIFF_BOOK} · 04_补交后费率确认", f["link"],
              target_book=fd.DIFF_BOOK, target_sheet="04_补交后费率确认", target_cell="A1")
    ws.freeze_panes(3, 0)


# ---------------------------------------------------------------- 07 桥与版次
def build_bridge_edition(book: Book, f: dict) -> None:
    ws = book.sheet(BRIDGE2)
    widths = [42, 15, 13, 52, 4, 20]
    for c, w in enumerate(widths, start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 5,
                   "差额桥与版次登记（主成品内的可核对版次视图；独立全量索引见 03 差额版）",
                   f["title"])
    ws.merge_range(1, 0, 1, 5,
                   "所有数值为同工作簿公式引用 04/05 表统计结果并保存缓存；桥项与 03 差额版 01 总表一致。",
                   f["subtitle"])
    for c, h in enumerate(["桥项（共同月份组 1-6）", "金额(元)", "件量(件)",
                           "统计引用 / 计算式", "", "打开"], start=1):
        book.text(ws, 4, c, h, f["header"])
    rows = [
        (5, "旧签版 H1 合计（01 文件保存值）",
         f"='{GRID2}'!K11", 4482.0, f"='{GRID2}'!J11", 1329,
         "04!K11/J11 ← 01 签版 H1 合计 4482/1329", "money"),
        (6, "+ 月底补录（归入 1-6 月，新有旧无）",
         f"='{GRID2}'!AB11", 164.0, f"='{GRID2}'!AH11", 60,
         "04!AB11/AH11（桶 BACKFILL：P22 80/40、P23 84/20）", "money"),
        (7, "+ 分类费率结构差（GF-FY-03 一拆多）",
         f"='{GRID2}'!AC11", 81.0, f"='{GRID2}'!AI11", 0,
         "04!AC11/AI11（桶 CLASS_RATE：常规 B 行新费率 5/3 对旧 4 的结构差，件量守恒）", "money"),
        (8, "− 待核停车（P21 补分规则未签）",
         f"=-'{GRID2}'!AD11", -100.0, f"=-'{GRID2}'!AJ11", -20,
         "04!AD11/AJ11（桶 PENDING_PARK：100/20 不进新确认列）", "money"),
        (9, "− 锚点件量未闭合（现行证据状态）",
         f"='{GRID2}'!X11", 0.0, f"=-'{GRID2}'!AN11", -18,
         "04!X11/AN11（PEND-ANCHOR-QTY：30−已确认下限12=18 件池；金额已由凭据闭合）", "money"),
        (10, "= 新口径共同组 · 现行已确认",
         "=SUM(B5:B9)", 4627.0, "=SUM(C5:C9)", 1351,
         "4482+164+81−100+0=4627；1329+60+0−20−18=1351", "total"),
        (11, "备忘：加回 O4 待核停车",
         f"='{GRID2}'!V11", 100.0, f"='{GRID2}'!U11", 20,
         "待核全量口径备忘（P21）", "money"),
        (12, "备忘：加回锚点未分组基数池",
         f"='{GRID2}'!X11", 0.0, f"='{GRID2}'!W11", 18,
         "未分组基数加回（补交后归位）", "money"),
        (13, "新口径共同组全量（含待核）",
         "=B10+B11+B12", 4727.0, "=C10+C11+C12", 1389,
         "4627+100+0=4727；1351+20+18=1389", "total"),
        (14, "+ 下半年范围扩展 M7-12",
         f"='{H2SHEET}'!P10", 7318.5, f"='{H2SHEET}'!O10", 1972,
         "05!P10/O10（桶 H2_RANGE；月份范围变化，不与 1-6 重叠）", "money"),
        (15, "全年新口径全量",
         "=B13+B14", 12045.5, "=C13+C14", 3361,
         "4727+7318.5=12045.5；1389+1972=3361", "total"),
        (16, "补交闭合后共同组已确认（情景）",
         "=B10", 4627.0, f"=C10+'{GRID2}'!AN11", 1369,
         "补交第二类12后锚点 18/12 归位、18 件池消失；金额不变", "money"),
    ]
    for r, label, bf, bcached, cf, ccached, ref_text, kind in rows:
        fmt_b = f["total_money"] if kind == "total" else f["cell_money"]
        fmt_c = f["total_num"] if kind == "total" else f["cell_num"]
        label_fmt = f["total"] if kind == "total" else f["cell"]
        book.text(ws, r, 1, label, label_fmt)
        book.formula(ws, BRIDGE2, r, 2, bf, bcached, fmt_b)
        book.formula(ws, BRIDGE2, r, 3, cf, ccached, fmt_c)
        book.text(ws, r, 4, ref_text, f["cell"])
        ws.set_row(r - 1, 30)
    check_formula = ('=IF(AND(ROUND(B10-4627,6)=0,ROUND(C10-1351,6)=0,'
                     'ROUND(B13-4727,6)=0,ROUND(C13-1389,6)=0,'
                     'ROUND(B15-12045.5,6)=0,ROUND(C15-3361,6)=0,'
                     'ROUND(C16-1369,6)=0),"主成品差额桥全部闭合：金额/有效件量/分类证据三向可追",'
                     '"桥接异常")')
    book.formula(ws, BRIDGE2, 17, 1, check_formula,
                 "主成品差额桥全部闭合：金额/有效件量/分类证据三向可追", f["ok"])

    book.text(ws, 19, 1, "版次登记（两个版本不因同名科目合并不同条款）", f["label"])
    for c, h in enumerate(["版次", "文件", "口径/批文", "日期", "本版待核范围", "打开"], start=1):
        book.text(ws, 20, c, h, f["header"])
    editions = [
        ("v1 旧签版", fd.OLD_BOOK, "OLD-CLASS-v1 / " + fd.OLD_SIGN_BATCH,
         fd.OLD_SIGN_DATE, "P18：账面25/200、已核20件、5件待核（旧版自带）",
         fd.OLD_BOOK, "签署封面", "A1", "external"),
        ("v2 主成品", fd.NEW_BOOK, "NEW-CLASS-v2 / " + fd.NEW_SIGN_BATCH,
         fd.NEW_EDITION_DATE, "P21 100/20 规则未签；锚点 18 件池+费率闸门",
         fd.NEW_BOOK, COVER, "A1", "internal"),
        ("v3 差额核对版", fd.DIFF_BOOK, "DIFF-v1（链接/数值/引用核验版）",
         fd.BUILD_DATE, "同 06 闸门，另含补交后 4.00 确认表与链接索引",
         fd.DIFF_BOOK, "00_差额版说明", "A1", "external"),
    ]
    for i, (ver, fname, caliber, date, pend_text, target_book, sheet, cell, kind) in enumerate(editions):
        r = 21 + i
        book.text(ws, r, 1, ver, f["cell_center"])
        book.text(ws, r, 2, fname, f["cell"])
        book.text(ws, r, 3, caliber, f["cell"])
        book.text(ws, r, 4, date, f["cell_center"])
        book.text(ws, r, 5, pend_text, f["cell"])
        if kind == "internal":
            url = internal_url(sheet, cell)
        else:
            url = external_url(target_book, sheet, cell)
        book.link(ws, BRIDGE2, r, 6, url, "打开", f["link"],
                  target_book=target_book, target_sheet=sheet, target_cell=cell)
        ws.set_row(r - 1, 34)
    book.text(ws, 25, 1,
              "逐条链接（纸面行→印发列）、保存数值与 SUMIFS 统计引用由 tools/verify_deliverables.py "
              "独立核验；机器清单 audit/verification_spec.json，报告 audit/核对报告.md。", f["note"])
    ws.merge_range(24, 0, 25, 5,
                   "逐条链接（纸面行→印发列）、保存数值与 SUMIFS 统计引用由 tools/verify_deliverables.py "
                   "独立核验；机器清单 audit/verification_spec.json，报告 audit/核对报告.md。", f["note"])
    ws.freeze_panes(4, 0)


# >>> PART4 APPEND HERE <<<
