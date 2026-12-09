"""生成 03：可核对的差额版次（桥总表 + 桥接明细 + 全量链接索引 + 补交确认 + 累计核对）。"""

from __future__ import annotations

import fee_data as fd
from build_common import (Book, Spec, col_letter, external_url,
                          internal_url, make_formats, qsheet)
from build_main import GATE

D0 = "00_差额版说明"
D1 = "01_差额桥总表"
D2 = "02_桥接明细"
D3 = "03_链接核对索引"
D4 = "04_补交后费率确认"
D5 = "05_累计费率核对"
D6 = "06_核验结论"


def build_diff_book(spec: Spec) -> None:
    book = Book(spec, fd.DIFF_BOOK)
    f = make_formats(book)
    build_cover_diff(book, f)
    index_ws = book.sheet(D3)  # 先建表占住第 4 个页签顺序，内容最后写
    detail_ws = book.sheet(D2)
    build_bridge_detail(book, f, detail_ws)
    build_bridge_total(book, f)
    build_supplement_confirm(book, f)
    build_cumulative_diff(book, f)
    build_conclusion(book, f)
    build_link_index(book, f, index_ws, spec)
    book.close()


# ---------------------------------------------------------------- 说明页
def build_cover_diff(book: Book, f: dict) -> None:
    ws = book.sheet(D0)
    ws.set_column("A:A", 24)
    ws.set_column("B:H", 32)
    ws.merge_range(0, 0, 0, 7,
                   "新旧收费差额核对版（可核对版次 DIFF-v1 / " + fd.BUILD_DATE + "）",
                   f["title"])
    rows = [
        ("任务编号", fd.TASK_ID),
        ("核对对象", f"{fd.OLD_BOOK}（旧签 v1） vs {fd.NEW_BOOK}（新成品 v2）"),
        ("核对方法", "每条差额都能从 金额、有效计费量、实际分类证据 三个维度算回；桥项互斥，"
                  "重叠月份不重复解释；链接逐条指向纸面行→印发列；数值带缓存、公式带统计引用。"),
        ("共同月份组", "2026-01..06：旧签合计 4482.00 元 / 1329 件；新口径现行已确认 4627.00 / 1351，"
                  "全量含待核 4727.00 / 1389。"),
        ("范围扩展", "2026-07..12 H2 新增 7318.50 元 / 1972 件；全年新口径全量 12045.50 / 3361。"),
        ("锚点结论", "P10 120/30：金额凭据 72/48 独立获签；件数仅 ≥12 到第一类；"
                  "补交第二类 12（凭据 " + fd.ANCHOR_SUPPLEMENT_EVIDENCE + "）后两类费率均 4.00。"),
        ("待核范围", "P21 规则未签 100/20 全量待核；锚点 18 件未分组池；01 旧签版另有自己的 P18 待核 5 件（冻结）。"),
        ("独立核验", "tools/verify_deliverables.py 解析 xlsx XML 与 rels，逐条核对链接、保存值、公式引用，"
                  "输出 audit/核对报告.md。"),
    ]
    r = 2
    for label, value in rows:
        book.text(ws, r, 1, label, f["label"])
        ws.merge_range(r - 1, 1, r - 1, 7, value, f["cell"])
        ws.set_row(r - 1, 46)
        r += 1
    book.text(ws, r + 1, 1, "本版各表", f["label"])
    nav = [(D1, "差额桥总表（SUMIFS 统计 D2 明细）"),
           (D2, "桥接明细（59 条分配 + 互斥桶）"),
           (D3, "链接核对索引（全部链接的可点击清单）"),
           (D4, "补交后费率确认（闸门与 4.00 可确认费率）"),
           (D5, "累计费率核对（8.00→9.50 两项累计口径）"),
           (D6, "核验结论")]
    nr = r + 2
    for sheet, label in nav:
        book.text(ws, nr, 1, label, f["cell"])
        book.link(ws, D0, nr, 2, internal_url(sheet, "A1"), f"打开 {sheet}",
                   f["link_plain"], target_book=fd.DIFF_BOOK,
                   target_sheet=sheet, target_cell="A1")
        nr += 1
    book.text(ws, nr + 1, 1, "回交付物", f["label"])
    fr = nr + 2
    for fname, sheet, label in [(fd.OLD_BOOK, "签署封面", "01 旧分类签版"),
                                (fd.NEW_BOOK, "00_交付说明", "02 全年对照成品")]:
        book.text(ws, fr, 1, label, f["cell"])
        book.link(ws, D0, fr, 2, external_url(fname, sheet, "A1"),
                  f"打开 {fname}", f["link_plain"], target_book=fname,
                  target_sheet=sheet, target_cell="A1")
        fr += 1
    ws.freeze_panes(1, 0)


# ---------------------------------------------------------------- 桥接明细
def build_bridge_detail(book: Book, f: dict, ws) -> None:
    headers = ["分配ID", "纸面行号", "归属月", "窗口", "目标条款ID", "目标费类显示名",
               "分配金额(元)", "分配计费量(件)", "数量状态", "金额来源",
               "证据/规则ID", "签发范围", "变动分类桶", "同口径旧额对照", "同口径旧件对照"]
    widths = [10, 9, 7, 15, 17, 26, 12, 12, 14, 14, 34, 38, 16, 13, 13]
    for c, (h, w) in enumerate(zip(headers, widths), start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 14, "桥接明细：59 条新口径分配（与 02 成品 03 表同数据，供本版 SUMIFS 独立统计）",
                   f["title"])
    for c, h in enumerate(headers, start=1):
        book.text(ws, 3, c, h, f["header"])
    for i, a in enumerate(fd.ALLOCS):
        r = 4 + i
        vals = [a.alloc_id, a.paper_id, a.month, a.window, a.target_clause, a.target_name]
        for c, val in enumerate(vals, start=1):
            if c == 3:
                book.num(ws, D2, r, c, val, f["cell_center"])
            else:
                book.text(ws, r, c, str(val), f["cell"])
        book.num(ws, D2, r, 7, a.amount, f["cell_money"])
        book.num(ws, D2, r, 8, a.qty, f["cell_num"])
        book.text(ws, r, 9, a.qty_state, f["cell"])
        book.text(ws, r, 10, a.amount_source, f["cell"])
        book.text(ws, r, 11, a.evidence_rule, f["cell"])
        book.text(ws, r, 12, a.sign_scope, f["cell"])
        book.text(ws, r, 13, a.bucket, f["cell_center"])
        book.num(ws, D2, r, 14, a.old_compare_amount, f["cell_money"])
        book.num(ws, D2, r, 15, a.old_compare_qty, f["cell_num"])
    ws.autofilter(2, 0, 3 + len(fd.ALLOCS), 14)
    ws.freeze_panes(3, 1)


# ---------------------------------------------------------------- 桥总表
def build_bridge_total(book: Book, f: dict) -> None:
    ws = book.sheet(D1)
    widths = [10, 40, 15, 13, 46, 40]
    for c, w in enumerate(widths, start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 5, "差额桥总表：旧签基线 → 互斥桥项 → 新口径（金额/件量双口径）",
                   f["title"])
    ws.merge_range(1, 0, 1, 5,
                   "C/D 列除基线外全部为 SUMIFS 统计 `02_桥接明细`；桥项分类互斥，"
                   "分类变化/月底补录/月份范围变化可分别追踪，重叠部分不重复解释。", f["subtitle"])
    for c, h in enumerate(["桥项ID", "桥项", "金额(元)", "件量(件)", "统计引用", "口径说明"], start=1):
        book.text(ws, 4, c, h, f["header"])
    detail = qsheet(D2)
    rows = [
        ("B0", "旧签 H1 基线（01 签版保存合计）", None, 4482.0, None, 1329,
         "01!H1旧签印发表!K11/J11", "21 条 H1 纸面行合计（含 P18 旧版待核账面值、P21）"),
        ("B1", "月底补录（归入旧月，新有旧无）",
         f"=SUMIFS({detail}!$G:$G,{detail}!$M:$M,\"{fd.BUCKET_BACKFILL}\")", 164.0,
         f"=SUMIFS({detail}!$H:$H,{detail}!$M:$M,\"{fd.BUCKET_BACKFILL}\")", 60,
         "D2!G/H 按桶 BACKFILL", "P22 归入2月 80/40；P23 归入5月 84/20"),
        ("B2", "分类变化：一拆多+新条款费率结构差",
         f"=SUMIFS({detail}!$G:$G,{detail}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")"
         f"-SUMIFS({detail}!$N:$N,{detail}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")", 81.0,
         f"=SUMIFS({detail}!$H:$H,{detail}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")"
         f"-SUMIFS({detail}!$O:$O,{detail}!$M:$M,\"{fd.BUCKET_CLASS_RATE}\")", 0,
         "D2!G−N / H−O 按桶 CLASS_RATE", "GF-FY-03 常规 B 行 60/40 拆至 B1@5、B2@3，件量守恒"),
        ("B3", "待核停车：P21 补分规则未获签",
         f"=SUMIFS({detail}!$N:$N,{detail}!$M:$M,\"{fd.BUCKET_PENDING}\")", 100.0,
         f"=SUMIFS({detail}!$O:$O,{detail}!$M:$M,\"{fd.BUCKET_PENDING}\")", 20,
         "D2!N/O 按桶 PENDING_PARK", "100/20 不进新确认列，全量留待核"),
        ("B4", "锚点件量未闭合池（现行状态）",
         f"=SUMIFS({detail}!$G:$G,{detail}!$M:$M,\"{fd.BUCKET_ANCHOR_QTY}\")", 0.0,
         f"=SUMIFS({detail}!$H:$H,{detail}!$M:$M,\"{fd.BUCKET_ANCHOR_QTY}\")", 18,
         "D2!G/H 按桶 ANCHOR_QTY_GAP", "30−已确认下限12=18 件池；锚点金额 72/48 已由凭据闭合"),
        ("B5", "新口径共同组·现行已确认", "=C5+C6+C7-C8", 4627.0,
         "=D5+D6+D7-D8-D9", 1351,
         "桥恒等式", "旧基线+补录+费率差−待核停车−锚点件量缺口"),
        ("B6", "备忘：加回 P21 待核", "=C8", 100.0, "=D8", 20, "备忘", "全量口径"),
        ("B7", "备忘：加回锚点未分组池", "=C9", 0.0, "=D9", 18, "备忘", "补交后归位"),
        ("B8", "新口径共同组全量（含待核）", "=C10+C11+C12", 4727.0,
         "=D10+D11+D12", 1389, "全量", "已确认+两类待核"),
        ("B9", "月份范围扩展：H2 M7-12 新增",
         f"=SUMIFS({detail}!$G:$G,{detail}!$D:$D,\"{fd.WINDOW_H2}\")", 7318.5,
         f"=SUMIFS({detail}!$H:$H,{detail}!$D:$D,\"{fd.WINDOW_H2}\")", 1972,
         "D2!G/H 按窗口 H2", "05 表 A 块同值；不与 1-6 重叠"),
        ("B10", "全年新口径全量", "=C13+C14", 12045.5, "=D13+D14", 3361,
         "共同组全量+H2", "金额/件量双口径"),
        ("B11", "补交闭合后共同组已确认（情景）", "=C10", 4627.0,
         "=D10+D9", 1369, "锚点 18 件池归位", "补交第二类12→第一类推导18；两类费率 4.00"),
    ]
    for i, (bid, label, cf, cval, df, dval, ref, note) in enumerate(rows):
        r = 5 + i
        book.text(ws, r, 1, bid, f["cell_center"])
        is_total = bid in ("B5", "B8", "B10", "B11")
        book.text(ws, r, 2, label, f["total"] if is_total else f["cell"])
        if isinstance(cf, str) and cf.startswith("="):
            book.formula(ws, D1, r, 3, cf, cval,
                          f["total_money"] if is_total else f["cell_money"])
        else:
            book.num(ws, D1, r, 3, cval, f["total_money"] if is_total else f["cell_money"])
        if isinstance(df, str) and df.startswith("="):
            book.formula(ws, D1, r, 4, df, dval,
                          f["total_num"] if is_total else f["cell_num"])
        else:
            book.num(ws, D1, r, 4, dval, f["total_num"] if is_total else f["cell_num"])
        book.text(ws, r, 5, ref, f["cell"])
        book.text(ws, r, 6, note, f["cell"])
        ws.set_row(r - 1, 32)
    check = ('=IF(AND(ROUND(C10-4627,6)=0,ROUND(D10-1351,6)=0,ROUND(C13-4727,6)=0,'
             'ROUND(D13-1389,6)=0,ROUND(C15-12045.5,6)=0,ROUND(D15-3361,6)=0,'
             'ROUND(D16-1369,6)=0),"差额桥全部闭合：金额、有效计费量、分类证据三向可追",'
             '"差额桥异常，见链接索引与核验报告")')
    book.formula(ws, D1, 17, 1, check,
                 "差额桥全部闭合：金额、有效计费量、分类证据三向可追", f["ok"])
    ws.merge_range(16, 1, 17, 5,
                   "校验：C10/D10 现行已确认；C13/D13 共同组全量；C15/D15 全年全量；D16 补交闭合件量。",
                   f["note"])
    ws.freeze_panes(4, 0)


# ---------------------------------------------------------------- 补交确认
def build_supplement_confirm(book: Book, f: dict) -> None:
    ws = book.sheet(D4)
    for c, w in enumerate([26, 14, 14, 14, 52], start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 4,
                   "补交后新版费率确认（锚点 P10 120元/30件；登记凭据 " +
                   fd.ANCHOR_SUPPLEMENT_EVIDENCE + "）", f["title"])
    book.text(ws, 4, 1, "补交第二类实际件数（情景输入，有凭据）", f["label"])
    book.num(ws, D4, 4, 2, fd.ANCHOR_SUPPLEMENT_Q2, f["input"])
    book.text(ws, 4, 3, "第一类分母=30−B4 总量闭合；B4=12 与「≥12 到第一类」相容", f["note"])
    for c, h in enumerate(["新类", "获签金额(元)", "有效分母(件)", "可确认费率", "确认状态"], start=1):
        book.text(ws, 5, c, h, f["header_green"])
    book.text(ws, 6, 1, "XN-2026-B1 分拣一类费", f["cell"])
    book.num(ws, D4, 6, 2, fd.ANCHOR_B1_AMOUNT, f["cell_money"])
    book.formula(ws, D4, 6, 3, "=30-$B$4", 18, f["cell_num"])
    book.formula(ws, D4, 6, 4, "=B6/C6", 4.0, f["cell_rate"])
    book.formula(ws, D4, 6, 5,
                 '=IF(AND(C6>=12,C6+C7=30),"可确认费率 4.00 元/件（72/18）","证据冲突")',
                 "可确认费率 4.00 元/件（72/18）", f["ok"])
    book.text(ws, 7, 1, "XN-2026-B2 分拣二类费", f["cell"])
    book.num(ws, D4, 7, 2, fd.ANCHOR_B2_AMOUNT, f["cell_money"])
    book.formula(ws, D4, 7, 3, "=$B$4", 12, f["cell_num"])
    book.formula(ws, D4, 7, 4, "=B7/C7", 4.0, f["cell_rate"])
    book.formula(ws, D4, 7, 5, '=IF(C7>0,"可确认费率 4.00 元/件（48/12）","待补交")',
                 "可确认费率 4.00 元/件（48/12）", f["ok"])
    book.text(ws, 8, 1, "合计/闭合", f["total"])
    book.formula(ws, D4, 8, 2, "=B6+B7", 120.0, f["total_money"])
    book.formula(ws, D4, 8, 3, "=C6+C7", 30, f["total_num"])
    book.formula(ws, D4, 8, 4, "=B8/C8", 4.0, f["cell_rate"])
    book.formula(ws, D4, 8, 5,
                 '=IF(AND(ROUND(D6,4)=4,ROUND(D7,4)=4,B8=120,C8=30),'
                 '"补交后新版展示可确认费率：两类均 4.00，旧口径 120/30 闭合","未闭合")',
                 "补交后新版展示可确认费率：两类均 4.00，旧口径 120/30 闭合", f["ok"])

    ws.merge_range(9, 0, 9, 4, "错误用法隔离：同一已确认下限 12 不得同时充当两个新类分母", f["warn"])
    book.text(ws, 11, 1, "错误：B1=72/12（把下限当确定分母）", f["cell"])
    book.formula(ws, D4, 11, 2, "=72/12", 6.0, f["cell_rate2"])
    book.text(ws, 11, 3, "错误：B2=48/12（复用同一个12）", f["cell"])
    book.formula(ws, D4, 11, 4, "=48/12", 4.0, f["cell_rate2"])
    book.formula(ws, D4, 11, 5,
                 '=IF(AND(B11=6,D11=4),"已隔离：6.00/4.00 仅为错误演示，未进入任何正式序列","")',
                 "已隔离：6.00/4.00 仅为错误演示，未进入任何正式序列", f["warn"])

    book.text(ws, 13, 1, "现行未补交状态（B14 留空，与主成品 06 表 B15 同规则）", f["label"])
    ws.write_blank(13, 1, None, f["input"])
    book.text(ws, 14, 1, "现行第一类费率", f["cell"])
    book.formula(ws, D4, 14, 2, '=IF($B$14="","待补交第二类件数后确认",72/(30-$B$14))',
                 "待补交第二类件数后确认", f["warn"])
    book.text(ws, 15, 1, "现行第二类费率", f["cell"])
    book.formula(ws, D4, 15, 2, '=IF($B$14="","待补交第二类件数后确认",48/$B$14)',
                 "待补交第二类件数后确认", f["warn"])
    book.link(ws, D4, 17, 1,
              external_url(fd.NEW_BOOK, GATE, "A1"),
              f"回主成品 {fd.NEW_BOOK} · {GATE}", f["link"],
              target_book=fd.NEW_BOOK, target_sheet=GATE, target_cell="A1")
    ws.freeze_panes(4, 0)


# ---------------------------------------------------------------- 累计核对（03 副本）
def build_cumulative_diff(book: Book, f: dict) -> None:
    ws = book.sheet(D5)
    for c, w in enumerate([10, 11, 12, 12, 12, 12, 11, 12, 11, 22, 24], start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 10,
                   "跨月重开费率累计口径核对（NEW-C：8.00→9.50，批文 " +
                   fd.RATE_REOPEN_BATCH + "）", f["title"])
    headers = ["月份", "当月C件", "当月C额", "累计C件", "累计C额", "累计费率",
               "当月增量件", "当月增量额", "当月费率", "适用条款", "核对结论"]
    for c, h in enumerate(headers, start=1):
        book.text(ws, 3, c, h, f["header_amber"])
    monthly = [(30, 240.0, "XN-2026-C1 @8.00", 8.0), (32, 256.0, "XN-2026-C1 @8.00", 8.0),
               (35, 332.5, "XN-2026-C2 @9.50", 9.5), (38, 361.0, "XN-2026-C2 @9.50", 9.5),
               (40, 380.0, "XN-2026-C2 @9.50", 9.5), (42, 399.0, "XN-2026-C2 @9.50", 9.5)]
    cq = ca = 0
    for k, (qty, amt, clause, reg) in enumerate(monthly):
        r = 4 + k
        book.text(ws, r, 1, f"{7 + k}月", f["cell_center"])
        book.num(ws, D5, r, 2, qty, f["cell_num"])
        book.num(ws, D5, r, 3, amt, f["cell_money"])
        cq += qty
        ca = round(ca + amt, 2)
        if k == 0:
            book.formula(ws, D5, r, 4, f"=B{r}", qty, f["cell_num"])
            book.formula(ws, D5, r, 5, f"=C{r}", amt, f["cell_money"])
        else:
            book.formula(ws, D5, r, 4, f"=D{r - 1}+B{r}", cq, f["cell_num"])
            book.formula(ws, D5, r, 5, f"=E{r - 1}+C{r}", ca, f["cell_money"])
        book.formula(ws, D5, r, 6, f"=E{r}/D{r}", round(ca / cq, 10), f["cell_rate"])
        book.formula(ws, D5, r, 7, f"=B{r}", qty, f["cell_num"])
        book.formula(ws, D5, r, 8, f"=C{r}", amt, f["cell_money"])
        book.formula(ws, D5, r, 9, f"=H{r}/G{r}", round(amt / qty, 10), f["cell_rate"])
        book.text(ws, r, 10, clause, f["cell"])
        book.formula(ws, D5, r, 11, f'=IF(ROUND(I{r}-{reg},6)=0,"一致","差异")',
                     "一致", f["ok"])
    for c, h in enumerate(["费率段", "范围", "段件", "段额", "段费率", "登记", "结论"], start=1):
        book.text(ws, 11, c, h, f["header"])
    legs = [
        (12, "前腿", "07-08", "=D5", "=E5", 62, 496.0, "=D12/C12", 8.0,
         '=IF(ROUND(E12-F12,6)=0,"两项累计口径一致：8.00","差异")', "两项累计口径一致：8.00"),
        (13, "后腿", "09-12", "=D9-D5", "=E9-E5", 155, 1472.5, "=D13/C13", 9.5,
         '=IF(ROUND(E13-F13,6)=0,"两项累计口径一致：9.50","差异")', "两项累计口径一致：9.50"),
        (14, "全年混合", "07-12", "=D9", "=E9", 217, 1968.5, "=D14/C14", None,
         '="混合加权 "&TEXT(E14,"0.0000")&"（备忘）"', f"混合加权 {1968.5 / 217:.4f}（备忘）"),
    ]
    for r, name, span, qf, af, qc, ac, rf, reg, cf, ct in legs:
        book.text(ws, r, 1, name, f["cell_center"])
        book.text(ws, r, 2, span, f["cell_center"])
        book.formula(ws, D5, r, 3, qf, qc, f["cell_num"])
        book.formula(ws, D5, r, 4, af, ac, f["cell_money"])
        book.formula(ws, D5, r, 5, rf, round(ac / qc, 10), f["cell_rate"])
        if reg is None:
            book.text(ws, r, 6, "—", f["cell_center"])
        else:
            book.num(ws, D5, r, 6, reg, f["cell_rate2"])
        book.formula(ws, D5, r, 7, cf, ct, f["ok"])
    ws.freeze_panes(3, 0)


# ---------------------------------------------------------------- 核验结论
def build_conclusion(book: Book, f: dict) -> None:
    ws = book.sheet(D6)
    ws.set_column("A:A", 30)
    ws.set_column("B:E", 46)
    ws.merge_range(0, 0, 0, 4, "本版内置核验结论（公式自检；外部独立核验见 audit/核对报告.md）", f["title"])
    for c, h in enumerate(["核验项", "结果（公式缓存值）", "依据"], start=1):
        book.text(ws, 3, c, h, f["header"])
    book.text(ws, 4, 1, "差额桥闭合", f["label"])
    book.formula(ws, D6, 4, 2, f"='{D1}'!A17",
                 "差额桥全部闭合：金额、有效计费量、分类证据三向可追", f["ok"])
    book.text(ws, 4, 3, "01 表 C10/D10/C13/D13/C15/D15/D16 恒等式", f["cell"])
    book.text(ws, 5, 1, "补交后费率", f["label"])
    book.formula(ws, D6, 5, 2, f"='{D4}'!E8",
                 "补交后新版展示可确认费率：两类均 4.00，旧口径 120/30 闭合", f["ok"])
    book.text(ws, 5, 3, "04 表 D6/D7/B8/C8", f["cell"])
    book.text(ws, 6, 1, "跨月重开累计核对", f["label"])
    book.formula(ws, D6, 6, 2,
                 f"='{D5}'!G12&\"；\"&'{D5}'!G13",
                 "两项累计口径一致：8.00；两项累计口径一致：9.50", f["ok"])
    book.text(ws, 6, 3, "05 表腿段累计差", f["cell"])
    book.text(ws, 7, 1, "旧签版自带待核", f["label"])
    book.text(ws, 7, 2,
              "01 文件 `旧版待确认范围` A7 自检：25/200 账面、20 已核、5 待核（冻结）；"
              "verify 脚本跨文件读取该单元格复核。", f["cell"])
    book.text(ws, 8, 1, "链接与引用", f["label"])
    book.text(ws, 8, 2,
              "全部纸面行→印发列链接见 03 索引；verify_deliverables.py 解析 XML/rels "
              "逐条核对链接目标、保存数值与公式引用。", f["cell"])
    ws.freeze_panes(1, 0)


# ---------------------------------------------------------------- 链接索引
def build_link_index(book: Book, f: dict, ws, spec: Spec) -> None:
    snapshot = list(spec.links)
    headers = ["链接ID", "来源文件", "来源工作表", "来源单元格", "关联ID",
               "目标文件", "目标工作表", "目标单元格", "目标保存值", "类型", "点击核验"]
    widths = [10, 34, 18, 12, 12, 34, 18, 14, 14, 10, 30]
    for c, (h, w) in enumerate(zip(headers, widths), start=1):
        ws.set_column(c - 1, c - 1, w)
    ws.merge_range(0, 0, 0, 10,
                   "链接核对索引：每条记录对应一个真实超链接；K 列链接直达目标印发单元格",
                   f["title"])
    ws.merge_range(1, 0, 1, 10,
                   "本索引由生成器从同一份链接规格写出；verify_deliverables.py 独立解析三个 xlsx 的 "
                   "sheet XML 与 rels，确认每个链接存在、目标文件/单元格可读且保存值一致。", f["subtitle"])
    for c, h in enumerate(headers, start=1):
        book.text(ws, 3, c, h, f["header"])
    for i, rec in enumerate(snapshot):
        r = 4 + i
        expected = rec.get("expected")
        row_vals = [rec["link_id"], rec["source_book"], rec["source_sheet"],
                    rec["source_cell"], rec.get("paper_id") or rec.get("alloc_id") or "",
                    rec.get("target_book") or "", rec.get("target_sheet") or "",
                    rec.get("target_cell") or "",
                    expected if expected is not None else "",
                    "internal" if rec["url"].startswith("internal:") else "external"]
        for c, val in enumerate(row_vals, start=1):
            if c == 9 and isinstance(val, (int, float)):
                book.num(ws, D3, r, c, val, f["cell_num"] if float(val).is_integer() else f["cell_money"])
            else:
                book.text(ws, r, c, str(val), f["cell_center"] if c in (1, 4, 10) else f["cell"])
        target_book = rec.get("target_book")
        target_sheet = rec.get("target_sheet")
        target_cell = rec.get("target_cell")
        if target_sheet and target_cell:
            if target_book == fd.DIFF_BOOK:
                url = internal_url(target_sheet, target_cell)
            else:
                url = external_url(target_book, target_sheet, target_cell)
            display = f"打开 → {target_sheet}!{target_cell}"
        else:
            url = f"external:{target_book}"
            display = f"打开 → {target_book}"
        book.link(ws, D3, r, 11, url, display, f["link"],
                  paper_id=rec.get("paper_id"), alloc_id=rec.get("alloc_id"),
                  target_book=target_book, target_sheet=target_sheet,
                  target_cell=target_cell, expected=expected)
    ws.autofilter(2, 0, 3 + len(snapshot), 10)
    ws.freeze_panes(3, 0)
