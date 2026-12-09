"""GSB1109-PERSONAL-62975 收费新旧口径核对 —— 唯一事实源。

本模块只保存纸面行、证据、条款、分配与桥接数据，不依赖 xlsxwriter。
生成脚本 build_deliverables.py 与独立校验脚本 verify_deliverables.py 都从这里取数；
校验脚本会用自己的聚合逻辑重算所有印发单元格，而不是复用本模块的汇总函数。

口径约定
--------
* 旧签版 v1：批文 QF-H1-2026-0630，2026-07-02 签发，覆盖 2026-01..06，旧分类 HJ-* 条款。
* 新成品 v2：批文 QF-FY-2026-1208，2026-12-10 编制，覆盖 2026-01..12，新分类 XN-* 条款。
* 共同比较月份组：2026-01..06；下半年 2026-07..12 属于月份范围扩展，单列。
* 锚点行 P10：旧科目 HJ-2026-B，120 元 / 30 件；两类独立金额凭据 72/48 已获签；
  件数凭据只把至少 12 件确认到第一类；第二类实际件数补交值 12 为登记情景
  （凭据 JL-2026-1208-SUP），闭合后第一类推导为 30-12=18，两类费率均为 4.00。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

TASK_ID = "GSB1109-PERSONAL-62975"
BUILD_DATE = "2026-12-10"

OLD_BOOK = "GSB62975-01_上半年旧分类签版.xlsx"
NEW_BOOK = "GSB62975-02_全年新旧口径对照成品.xlsx"
DIFF_BOOK = "GSB62975-03_差额核对版.xlsx"
LEDGER_CSV = "GSB62975-04_纸面行台账.csv"

OLD_SIGN_BATCH = "QF-H1-2026-0630"
OLD_SIGN_DATE = "2026-07-02"
NEW_SIGN_BATCH = "QF-FY-2026-1208"
NEW_EDITION_DATE = "2026-12-10"
RATE_REOPEN_BATCH = "JG-FY-09"
RATE_REOPEN_DATE = "2026-08-28"
RATE_REOPEN_EFFECTIVE = "2026-09-01"
RULE_SPLIT_60_40 = "GF-FY-03"
RULE_ANCHOR_DRAFT = "GF-FY-04-DRAFT"
RULE_O4_DRAFT = "GF-FY-05-DRAFT"

# 锚点行证据与补交情景（题面给定 120/30、≥12 到第一类；补交第二类 12 为与总量闭合的登记值）
ANCHOR_PAPER_ID = "P10"
ANCHOR_OLD_AMOUNT = 120.0
ANCHOR_OLD_QTY = 30
ANCHOR_B1_AMOUNT = 72.0
ANCHOR_B2_AMOUNT = 48.0
ANCHOR_QTY_FLOOR_B1 = 12
ANCHOR_SUPPLEMENT_Q2 = 12
ANCHOR_SUPPLEMENT_EVIDENCE = "JL-2026-1208-SUP"
ANCHOR_AMT_EVIDENCE_B1 = "PZ-2026-0418-11"
ANCHOR_AMT_EVIDENCE_B2 = "PZ-2026-0418-12"
ANCHOR_QTY_EVIDENCE_B1 = "JL-2026-0418-07"

# 分配变动分类（桥接互斥桶）
BUCKET_CLASS_MAP = "CLASS_MAP"          # 同额 1:1 映射 / 凭据直分（净额 0）
BUCKET_CLASS_RATE = "CLASS_RATE"        # 一拆多 + 新条款费率结构差（件量守恒）
BUCKET_BACKFILL = "BACKFILL"            # 月底补录归入旧月（新有旧无）
BUCKET_PENDING = "PENDING_PARK"         # 补分规则未签，全量留待核
BUCKET_H2_RANGE = "H2_RANGE"            # 下半年月份范围扩展
BUCKET_ANCHOR_QTY = "ANCHOR_QTY_GAP"    # 锚点件数未闭合池（现行状态）

WINDOW_OVERLAP = "M1-6共同组"
WINDOW_H2 = "M7-12下半年"


@dataclass(frozen=True)
class PaperRow:
    paper_id: str
    paper_no: str          # 纸面行号（原始单据编号）
    biz_date: str
    month: int
    kind: str              # H1_OLD / BACKFILL / H2_NEW
    old_clause: str        # 旧条款 ID，无旧口径为 "—"
    old_name: str
    old_qty: int
    old_amount: float
    evidence: str
    status_note: str


@dataclass(frozen=True)
class Alloc:
    alloc_id: str
    paper_id: str
    month: int
    window: str
    target_clause: str     # 新条款 ID；待核池用 PEND-* 代码
    target_name: str
    amount: float          # 新口径分配金额（待核停车也保留金额，状态见 qty_state）
    qty: int                # 新口径分配计费量
    qty_state: str         # CONFIRMED / RULE_ALLOC / FLOOR / QTY_MISSING / QTY_POOL /
                           # CARRY_OLD_PENDING / PENDING_RULE
    amount_source: str      # PAPER_CARRY / CREDENTIAL / RULE_RATE / PENDING_PARK
    evidence_rule: str
    sign_scope: str
    bucket: str
    old_compare_amount: float  # 同口径旧额对照（桥接用）
    old_compare_qty: int       # 同口径旧件对照


# ---------------------------------------------------------------------------
# 纸面行（44 条）
# ---------------------------------------------------------------------------

PAPERS: list[PaperRow] = [
    # ---- 旧分类 H1 签发纸面行（21 条）----
    PaperRow("P01", "ZM-2026-0112-A1", "2026-01-12", 1, "H1_OLD", "HJ-2026-A", "单据登记费",
             100, 200.0, "PZ-2026-0112-A1", "旧签已核"),
    PaperRow("P02", "ZM-2026-0210-A1", "2026-02-10", 2, "H1_OLD", "HJ-2026-A", "单据登记费",
             120, 240.0, "PZ-2026-0210-A1", "旧签已核"),
    PaperRow("P03", "ZM-2026-0311-A1", "2026-03-11", 3, "H1_OLD", "HJ-2026-A", "单据登记费",
             110, 220.0, "PZ-2026-0311-A1", "旧签已核"),
    PaperRow("P04", "ZM-2026-0410-A1", "2026-04-10", 4, "H1_OLD", "HJ-2026-A", "单据登记费",
             130, 260.0, "PZ-2026-0410-A1", "旧签已核"),
    PaperRow("P05", "ZM-2026-0512-A1", "2026-05-12", 5, "H1_OLD", "HJ-2026-A", "单据登记费",
             125, 250.0, "PZ-2026-0512-A1", "旧签已核"),
    PaperRow("P06", "ZM-2026-0611-A1", "2026-06-11", 6, "H1_OLD", "HJ-2026-A", "单据登记费",
             140, 280.0, "PZ-2026-0611-A1", "旧签已核"),

    PaperRow("P07", "ZM-2026-0115-B1", "2026-01-15", 1, "H1_OLD", "HJ-2026-B", "分拣作业费",
             60, 240.0, "PZ-2026-0115-B1", "旧签已核；新版按 GF-FY-03 拆分"),
    PaperRow("P08", "ZM-2026-0212-B1", "2026-02-12", 2, "H1_OLD", "HJ-2026-B", "分拣作业费",
             70, 280.0, "PZ-2026-0212-B1", "旧签已核；新版按 GF-FY-03 拆分"),
    PaperRow("P09", "ZM-2026-0313-B1", "2026-03-13", 3, "H1_OLD", "HJ-2026-B", "分拣作业费",
             65, 260.0, "PZ-2026-0313-B1", "旧签已核；新版按 GF-FY-03 拆分"),
    PaperRow("P10", "ZM-2026-0418-B7", "2026-04-18", 4, "H1_OLD", "HJ-2026-B", "分拣作业费",
             30, 120.0, "PZ-2026-0418-B7",
             "锚点小账：两类独立金额凭据 72/48 已获签；件数仅确认≥12 到第一类"),
    PaperRow("P11", "ZM-2026-0422-B8", "2026-04-22", 4, "H1_OLD", "HJ-2026-B", "分拣作业费",
             50, 200.0, "PZ-2026-0422-B8", "旧签已核；新版按 GF-FY-03 拆分"),
    PaperRow("P12", "ZM-2026-0515-B1", "2026-05-15", 5, "H1_OLD", "HJ-2026-B", "分拣作业费",
             75, 300.0, "PZ-2026-0515-B1", "旧签已核；新版按 GF-FY-03 拆分"),
    PaperRow("P13", "ZM-2026-0616-B1", "2026-06-16", 6, "H1_OLD", "HJ-2026-B", "分拣作业费",
             85, 340.0, "PZ-2026-0616-B1", "旧签已核；新版按 GF-FY-03 拆分"),

    PaperRow("P14", "ZM-2026-0118-C1", "2026-01-18", 1, "H1_OLD", "HJ-2026-C", "专项处理费",
             20, 160.0, "PZ-2026-0118-C1", "旧签已核"),
    PaperRow("P15", "ZM-2026-0218-C1", "2026-02-18", 2, "H1_OLD", "HJ-2026-C", "专项处理费",
             25, 200.0, "PZ-2026-0218-C1", "旧签已核"),
    PaperRow("P16", "ZM-2026-0318-C1", "2026-03-18", 3, "H1_OLD", "HJ-2026-C", "专项处理费",
             22, 176.0, "PZ-2026-0318-C1", "旧签已核"),
    PaperRow("P17", "ZM-2026-0418-C1", "2026-04-18", 4, "H1_OLD", "HJ-2026-C", "专项处理费",
             24, 192.0, "PZ-2026-0418-C1", "旧签已核"),
    PaperRow("P18", "ZM-2026-0520-C2", "2026-05-20", 5, "H1_OLD", "HJ-2026-C", "专项处理费",
             25, 200.0, "JL-2026-0520-C2",
             "旧签版自带待核：账面25件/200元，计量凭据仅确认20件，5件待核（随01签版冻结）"),
    PaperRow("P19", "ZM-2026-0525-C1", "2026-05-25", 5, "H1_OLD", "HJ-2026-C", "专项处理费",
             5, 40.0, "PZ-2026-0525-C1", "旧签已核"),
    PaperRow("P20", "ZM-2026-0618-C1", "2026-06-18", 6, "H1_OLD", "HJ-2026-C", "专项处理费",
             28, 224.0, "PZ-2026-0618-C1", "旧签已核"),

    PaperRow("P21", "ZM-2026-0620-D9", "2026-06-20", 6, "H1_OLD", "HJ-2026-D", "杂项处理费",
             20, 100.0, "PZ-2026-0620-D9",
             "新版拟一拆二（杂项复核费/杂项归档费），补分规则 GF-FY-05 未获签、无分项凭据，100/20 全量待核"),

    # ---- 月底补录（归属旧月，2 条）----
    PaperRow("P22", "ZM-2026-0228-A2", "2026-02-28", 2, "BACKFILL", "—", "单据登记费",
             40, 80.0, "PZ-2026-1208-BF01",
             "H1签发后到票，2026-12 补录批次 BL-2026-12 归入2月；新版 XN-2026-A @2.00"),
    PaperRow("P23", "ZM-2026-0531-B2", "2026-05-31", 5, "BACKFILL", "—", "分拣作业费",
             20, 84.0, "PZ-2026-1208-BF02",
             "2026-12 补录批次归入5月；按已签 GF-FY-03 60/40 拆 B1/B2，新费率 5/3"),

    # ---- 下半年新增（M7..M12，21 条）----
    PaperRow("P24", "ZM-2026-0731-AH", "2026-07-31", 7, "H2_NEW", "—", "单据登记费",
             150, 300.0, "PZ-2026-0731-AH", "H2新增 XN-2026-A @2.00"),
    PaperRow("P25", "ZM-2026-0831-AH", "2026-08-31", 8, "H2_NEW", "—", "单据登记费",
             160, 320.0, "PZ-2026-0831-AH", "H2新增 XN-2026-A @2.00"),
    PaperRow("P26", "ZM-2026-0930-AH", "2026-09-30", 9, "H2_NEW", "—", "单据登记费",
             155, 310.0, "PZ-2026-0930-AH", "H2新增 XN-2026-A @2.00"),
    PaperRow("P27", "ZM-2026-1031-AH", "2026-10-31", 10, "H2_NEW", "—", "单据登记费",
             170, 340.0, "PZ-2026-1031-AH", "H2新增 XN-2026-A @2.00"),
    PaperRow("P28", "ZM-2026-1130-AH", "2026-11-30", 11, "H2_NEW", "—", "单据登记费",
             165, 330.0, "PZ-2026-1130-AH", "H2新增 XN-2026-A @2.00"),
    PaperRow("P29", "ZM-2026-1231-AH", "2026-12-31", 12, "H2_NEW", "—", "单据登记费",
             180, 360.0, "PZ-2026-1231-AH", "H2新增 XN-2026-A @2.00"),

    PaperRow("P30", "ZM-2026-0731-BH", "2026-07-31", 7, "H2_NEW", "—", "分拣作业费",
             100, 420.0, "PZ-2026-0731-BH", "H2新增批量行；GF-FY-03 拆 B1 60/B2 40"),
    PaperRow("P31", "ZM-2026-0831-BH", "2026-08-31", 8, "H2_NEW", "—", "分拣作业费",
             110, 462.0, "PZ-2026-0831-BH", "H2新增批量行；GF-FY-03 拆 66/44"),
    PaperRow("P32", "ZM-2026-0930-BH", "2026-09-30", 9, "H2_NEW", "—", "分拣作业费",
             120, 504.0, "PZ-2026-0930-BH", "H2新增批量行；GF-FY-03 拆 72/48"),
    PaperRow("P33", "ZM-2026-1031-BH", "2026-10-31", 10, "H2_NEW", "—", "分拣作业费",
             115, 483.0, "PZ-2026-1031-BH", "H2新增批量行；GF-FY-03 拆 69/46"),
    PaperRow("P34", "ZM-2026-1130-BH", "2026-11-30", 11, "H2_NEW", "—", "分拣作业费",
             125, 525.0, "PZ-2026-1130-BH", "H2新增批量行；GF-FY-03 拆 75/50"),
    PaperRow("P35", "ZM-2026-1231-BH", "2026-12-31", 12, "H2_NEW", "—", "分拣作业费",
             130, 546.0, "PZ-2026-1231-BH", "H2新增批量行；GF-FY-03 拆 78/52"),

    PaperRow("P36", "ZM-2026-0731-CH", "2026-07-31", 7, "H2_NEW", "—", "专项处理费",
             30, 240.0, "PZ-2026-0731-CH", "H2新增；XN-2026-C1 @8.00（重开前腿）"),
    PaperRow("P37", "ZM-2026-0831-CH", "2026-08-31", 8, "H2_NEW", "—", "专项处理费",
             32, 256.0, "PZ-2026-0831-CH", "H2新增；XN-2026-C1 @8.00（重开前腿）"),
    PaperRow("P38", "ZM-2026-0930-CH", "2026-09-30", 9, "H2_NEW", "—", "专项处理费",
             35, 332.5, "PZ-2026-0930-CH", "H2新增；JG-FY-09 重开费率 XN-2026-C2 @9.50 生效"),
    PaperRow("P39", "ZM-2026-1031-CH", "2026-10-31", 10, "H2_NEW", "—", "专项处理费",
             38, 361.0, "PZ-2026-1031-CH", "H2新增；XN-2026-C2 @9.50"),
    PaperRow("P40", "ZM-2026-1130-CH", "2026-11-30", 11, "H2_NEW", "—", "专项处理费",
             40, 380.0, "PZ-2026-1130-CH", "H2新增；XN-2026-C2 @9.50"),
    PaperRow("P41", "ZM-2026-1231-CH", "2026-12-31", 12, "H2_NEW", "—", "专项处理费",
             42, 399.0, "PZ-2026-1231-CH", "H2新增；XN-2026-C2 @9.50"),

    PaperRow("P42", "ZM-2026-1031-EH", "2026-10-31", 10, "H2_NEW", "—", "数据复核费",
             20, 120.0, "PZ-2026-1031-EH", "H2新增费类 XN-2026-E @6.00（旧分类无对应）"),
    PaperRow("P43", "ZM-2026-1130-EH", "2026-11-30", 11, "H2_NEW", "—", "数据复核费",
             25, 150.0, "PZ-2026-1130-EH", "H2新增费类 XN-2026-E @6.00"),
    PaperRow("P44", "ZM-2026-1231-EH", "2026-12-31", 12, "H2_NEW", "—", "数据复核费",
             30, 180.0, "PZ-2026-1231-EH", "H2新增费类 XN-2026-E @6.00"),
]

PAPER_BY_ID: dict[str, PaperRow] = {p.paper_id: p for p in PAPERS}

# 旧条款 -> (印发件列, 印发额列) 在 01 文件 H1旧签印发表 的列字母（表头占两行，数据自第5行）
OLD_GRID_CLAUSE_COLS = {
    "HJ-2026-A": ("B", "C"),
    "HJ-2026-B": ("D", "E"),
    "HJ-2026-C": ("F", "G"),
    "HJ-2026-D": ("H", "I"),
}
OLD_GRID_FIRST_DATA_ROW = 5  # Excel 1-based，月份 m -> 行 4 + m


def old_grid_cell(clause: str, measure: str, month: int) -> str:
    qcol, acol = OLD_GRID_CLAUSE_COLS[clause]
    col = qcol if measure == "qty" else acol
    return f"H1旧签印发表!{col}{OLD_GRID_FIRST_DATA_ROW + month - 1}"


# ---------------------------------------------------------------------------
# 条款登记
# ---------------------------------------------------------------------------

CLAUSES = [
    ("HJ-2026-A", "旧签版v1", "OLD-A", "单据登记费", "件", 2.00, "2026-01..06",
     OLD_SIGN_BATCH, "H1旧分类全部签发行", "旧表印列", "已签发-冻结",
     "与 XN-2026-A 显示同名但条款/批文/范围不同，禁止按名合并"),
    ("HJ-2026-B", "旧签版v1", "OLD-B", "分拣作业费", "件", 4.00, "2026-01..06",
     OLD_SIGN_BATCH, "H1旧分类全部签发行（含锚点 P10 120/30）", "旧表印列", "已签发-冻结",
     "新版一拆为 XN-2026-B1/B2；锚点行走独立金额凭据"),
    ("HJ-2026-C", "旧签版v1", "OLD-C", "专项处理费", "件", 8.00, "2026-01..06",
     OLD_SIGN_BATCH, "H1旧分类（含旧版自带待核 P18 25/200）", "旧表印列", "已签发-冻结",
     "与 XN-2026-C1/C2 同名，是第三个/第四个条款身份"),
    ("HJ-2026-D", "旧签版v1", "OLD-D", "杂项处理费", "件", 5.00, "2026-06（P21）",
     OLD_SIGN_BATCH, "P21 100/20", "旧表印列", "已签发-冻结",
     "新版拟一拆二，补分规则未获签，100/20 留在待核"),
    ("XN-2026-A", "新成品v2", "NEW-A", "单据登记费", "件", 2.00, "2026-01..12",
     NEW_SIGN_BATCH, "全年：H1 1:1 重述 + 补录 P22 + H2 P24..P29", "1:1 映射/直接计费",
     "已签发", "与 HJ-2026-A 同名不同条款，按条款ID分列"),
    ("XN-2026-B1", "新成品v2", "NEW-B1", "分拣一类费", "件", 5.00, "2026-01..12（常规规则行）",
     f"{NEW_SIGN_BATCH} 附件3 {RULE_SPLIT_60_40}", "GF-FY-03 分摊的常规 B 行（60% 件量）",
     "已签分摊规则×新费率", "已签发", "锚点 P10 不套用该比例，走获签金额凭据"),
    ("XN-2026-B2", "新成品v2", "NEW-B2", "分拣二类费", "件", 3.00, "2026-01..12（常规规则行）",
     f"{NEW_SIGN_BATCH} 附件3 {RULE_SPLIT_60_40}", "GF-FY-03 分摊的常规 B 行（40% 件量）",
     "已签分摊规则×新费率", "已签发", "锚点 P10 第二类件数曾缺失，补交后才确认费率"),
    ("XN-2026-C1", "新成品v2", "NEW-C", "专项处理费", "件", 8.00, "2026-01..08",
     NEW_SIGN_BATCH, "H1 重述 P14..P20 + H2 前腿 P36/P37", "1:1 映射", "已签发",
     "费率重开前腿；与 HJ-2026-C 同名不同条款"),
    ("XN-2026-C2", "新成品v2", "NEW-C", "专项处理费", "件", 9.50, "2026-09..12",
     f"{RATE_REOPEN_BATCH}（{RATE_REOPEN_DATE}签发，{RATE_REOPEN_EFFECTIVE}生效）",
     "H2 重开后腿 P38..P41", "费率重开新腿", "已签发",
     "跨月重开：用累计金额/累计件量两项口径分段核对 8.00→9.50"),
    ("XN-2026-E", "新成品v2", "NEW-E", "数据复核费", "件", 6.00, "2026-10..12",
     NEW_SIGN_BATCH, "H2 新增 P42..P44", "直接计费", "已签发", "旧分类无对应费类，属范围扩展"),
    ("XN-2026-D1(拟)", "新拟拆", "NEW-D1", "杂项复核费(拟)", "件", None, "未定",
     f"{RULE_O4_DRAFT} 草案未获签", "仅 P21 拟去向", "无有效分配规则", "待核",
     "P21 的 100 元/20 件整体留待核，不进入已确认列"),
    ("XN-2026-D2(拟)", "新拟拆", "NEW-D2", "杂项归档费(拟)", "件", None, "未定",
     f"{RULE_O4_DRAFT} 草案未获签", "仅 P21 拟去向", "无有效分配规则", "待核",
     "同上；不得凭科目名与其他 D/A 类合并"),
    (RULE_ANCHOR_DRAFT, "规则草案", "—", "锚点件量补分规则(草案)", "—", None, "未生效",
     "未获签", "仅 P10 专用", "不得作为分母依据", "未签-待核",
     "金额已由两项独立凭据固定；件量须以补交凭据闭合"),
]


# ---------------------------------------------------------------------------
# 分配明细构造
# ---------------------------------------------------------------------------

def _rule_split(paper: PaperRow, b1_ratio: float = 0.6) -> tuple[int, int]:
    q1 = round(paper.old_qty * b1_ratio)
    q2 = paper.old_qty - q1
    return q1, q2


def build_allocs() -> list[Alloc]:
    allocs: list[Alloc] = []
    seq = 0

    def add(**kw) -> None:
        nonlocal seq
        seq += 1
        kw.setdefault("alloc_id", f"AL{seq:03d}")
        allocs.append(Alloc(**kw))

    fy_scope = f"{NEW_SIGN_BATCH} 签发范围 2026-01..12"
    h1_scope = f"{OLD_SIGN_BATCH} 旧签范围 2026-01..06；新版 {NEW_SIGN_BATCH} 重述"

    for paper in PAPERS:
        if paper.kind == "H1_OLD" and paper.old_clause == "HJ-2026-A":
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-A", target_name="单据登记费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=h1_scope, bucket=BUCKET_CLASS_MAP,
                old_compare_amount=paper.old_amount, old_compare_qty=paper.old_qty)

        elif paper.paper_id == "P10":
            # 锚点：两类独立获签金额凭据；件数仅第一类下限 12，第二类 0 确认；
            # 剩余 18 件进入未分组基数池（金额不重复挂账）。
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B1", target_name="分拣一类费",
                amount=ANCHOR_B1_AMOUNT, qty=ANCHOR_QTY_FLOOR_B1,
                qty_state="FLOOR", amount_source="CREDENTIAL",
                evidence_rule=ANCHOR_AMT_EVIDENCE_B1 + "；件数凭据 " + ANCHOR_QTY_EVIDENCE_B1 + "（至少12件）",
                sign_scope=f"获签分项凭据，签发范围随 {NEW_SIGN_BATCH}；专用补分规则 {RULE_ANCHOR_DRAFT} 未签",
                bucket=BUCKET_CLASS_MAP,
                old_compare_amount=ANCHOR_B1_AMOUNT, old_compare_qty=ANCHOR_QTY_FLOOR_B1)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B2", target_name="分拣二类费",
                amount=ANCHOR_B2_AMOUNT, qty=0, qty_state="QTY_MISSING",
                amount_source="CREDENTIAL",
                evidence_rule=ANCHOR_AMT_EVIDENCE_B2 + "；第二类件数凭据暂缺",
                sign_scope=f"获签金额凭据随 {NEW_SIGN_BATCH}；件数待补交 {ANCHOR_SUPPLEMENT_EVIDENCE}",
                bucket=BUCKET_CLASS_MAP,
                old_compare_amount=ANCHOR_B2_AMOUNT, old_compare_qty=0)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="PEND-ANCHOR-QTY", target_name="未分组基数池（锚点件量缺口）",
                amount=0.0, qty=ANCHOR_OLD_QTY - ANCHOR_QTY_FLOOR_B1,
                qty_state="QTY_POOL", amount_source="—",
                evidence_rule=f"旧总量{ANCHOR_OLD_QTY}−已确认下限{ANCHOR_QTY_FLOOR_B1}",
                sign_scope="待核：补分规则未获签；补交第二类实际件数后按总量闭合",
                bucket=BUCKET_ANCHOR_QTY,
                old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H1_OLD" and paper.old_clause == "HJ-2026-B":
            q1, q2 = _rule_split(paper)
            a1 = round(q1 * 5.0, 2)
            a2 = round(q2 * 3.0, 2)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B1", target_name="分拣一类费",
                amount=a1, qty=q1, qty_state="RULE_ALLOC", amount_source="RULE_RATE",
                evidence_rule=f"{RULE_SPLIT_60_40}（60%）× XN-2026-B1 费率5.00；纸面 {paper.paper_no}",
                sign_scope=f"{NEW_SIGN_BATCH} 附件3；适用 2026-01..12 重述与新录",
                bucket=BUCKET_CLASS_RATE,
                old_compare_amount=round(4.0 * q1, 2), old_compare_qty=q1)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B2", target_name="分拣二类费",
                amount=a2, qty=q2, qty_state="RULE_ALLOC", amount_source="RULE_RATE",
                evidence_rule=f"{RULE_SPLIT_60_40}（40%）× XN-2026-B2 费率3.00；纸面 {paper.paper_no}",
                sign_scope=f"{NEW_SIGN_BATCH} 附件3；适用 2026-01..12 重述与新录",
                bucket=BUCKET_CLASS_RATE,
                old_compare_amount=round(4.0 * q2, 2), old_compare_qty=q2)

        elif paper.paper_id == "P18":
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-C1", target_name="专项处理费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CARRY_OLD_PENDING",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"沿用旧签账面；旧版自带待核范围见 01 文件`旧版待确认范围`，不在新版重复解释",
                bucket=BUCKET_CLASS_MAP,
                old_compare_amount=paper.old_amount, old_compare_qty=paper.old_qty)

        elif paper.kind == "H1_OLD" and paper.old_clause == "HJ-2026-C":
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-C1", target_name="专项处理费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=h1_scope, bucket=BUCKET_CLASS_MAP,
                old_compare_amount=paper.old_amount, old_compare_qty=paper.old_qty)

        elif paper.paper_id == "P21":
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="PEND-OLD-D", target_name="待核·杂项处理费一拆二（规则未签）",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="PENDING_RULE",
                amount_source="PENDING_PARK",
                evidence_rule=f"{RULE_O4_DRAFT} 未获签；无分项金额/件数凭据",
                sign_scope=f"旧签 {OLD_SIGN_BATCH} 含 P21；新版 {NEW_SIGN_BATCH} 不分配，金额与基数留待核",
                bucket=BUCKET_PENDING,
                old_compare_amount=paper.old_amount, old_compare_qty=paper.old_qty)

        elif paper.kind == "BACKFILL" and paper.paper_id == "P22":
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-A", target_name="单据登记费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"补录批次 BL-2026-12；{NEW_SIGN_BATCH} 签发范围承认归入 {paper.month} 月",
                bucket=BUCKET_BACKFILL,
                old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "BACKFILL" and paper.paper_id == "P23":
            q1, q2 = _rule_split(paper)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B1", target_name="分拣一类费",
                amount=round(q1 * 5.0, 2), qty=q1, qty_state="RULE_ALLOC",
                amount_source="RULE_RATE", evidence_rule=f"{RULE_SPLIT_60_40}；{paper.evidence}",
                sign_scope=f"补录批次 BL-2026-12；{NEW_SIGN_BATCH} 附件3",
                bucket=BUCKET_BACKFILL, old_compare_amount=0.0, old_compare_qty=0)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_OVERLAP,
                target_clause="XN-2026-B2", target_name="分拣二类费",
                amount=round(q2 * 3.0, 2), qty=q2, qty_state="RULE_ALLOC",
                amount_source="RULE_RATE", evidence_rule=f"{RULE_SPLIT_60_40}；{paper.evidence}",
                sign_scope=f"补录批次 BL-2026-12；{NEW_SIGN_BATCH} 附件3",
                bucket=BUCKET_BACKFILL, old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H2_NEW" and paper.old_clause == "—" and paper.paper_id in {
                "P24", "P25", "P26", "P27", "P28", "P29"}:
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-A", target_name="单据登记费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"{NEW_SIGN_BATCH} H2 新增范围", bucket=BUCKET_H2_RANGE,
                old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H2_NEW" and paper.paper_id in {"P30", "P31", "P32", "P33", "P34", "P35"}:
            q1, q2 = _rule_split(paper)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-B1", target_name="分拣一类费",
                amount=round(q1 * 5.0, 2), qty=q1, qty_state="RULE_ALLOC",
                amount_source="RULE_RATE", evidence_rule=f"{RULE_SPLIT_60_40}；{paper.evidence}",
                sign_scope=f"{NEW_SIGN_BATCH} 附件3 H2 新录", bucket=BUCKET_H2_RANGE,
                old_compare_amount=0.0, old_compare_qty=0)
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-B2", target_name="分拣二类费",
                amount=round(q2 * 3.0, 2), qty=q2, qty_state="RULE_ALLOC",
                amount_source="RULE_RATE", evidence_rule=f"{RULE_SPLIT_60_40}；{paper.evidence}",
                sign_scope=f"{NEW_SIGN_BATCH} 附件3 H2 新录", bucket=BUCKET_H2_RANGE,
                old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H2_NEW" and paper.paper_id in {"P36", "P37"}:
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-C1", target_name="专项处理费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"{NEW_SIGN_BATCH}；{RATE_REOPEN_BATCH} 前腿 8.00",
                bucket=BUCKET_H2_RANGE, old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H2_NEW" and paper.paper_id in {"P38", "P39", "P40", "P41"}:
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-C2", target_name="专项处理费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"{RATE_REOPEN_BATCH} 重开后腿 9.50（{RATE_REOPEN_EFFECTIVE} 生效）",
                bucket=BUCKET_H2_RANGE, old_compare_amount=0.0, old_compare_qty=0)

        elif paper.kind == "H2_NEW" and paper.paper_id in {"P42", "P43", "P44"}:
            add(paper_id=paper.paper_id, month=paper.month, window=WINDOW_H2,
                target_clause="XN-2026-E", target_name="数据复核费",
                amount=paper.old_amount, qty=paper.old_qty, qty_state="CONFIRMED",
                amount_source="PAPER_CARRY", evidence_rule=paper.evidence,
                sign_scope=f"{NEW_SIGN_BATCH} H2 新增费类", bucket=BUCKET_H2_RANGE,
                old_compare_amount=0.0, old_compare_qty=0)

        else:  # pragma: no cover - 数据完整性兜底
            raise AssertionError(f"未覆盖的纸面行分配: {paper.paper_id} {paper.kind} {paper.old_clause}")

    return allocs


ALLOCS: list[Alloc] = build_allocs()


# ---------------------------------------------------------------------------
# 独立聚合（供生成器写缓存值；校验脚本另写重算逻辑）
# ---------------------------------------------------------------------------

def sum_old_grid() -> dict:
    """01 文件 H1 旧签印发表 的月度×条款值（直接来自 H1_OLD 纸面行）。"""
    grid: dict[tuple[int, str], tuple[int, float]] = {}
    for paper in PAPERS:
        if paper.kind != "H1_OLD":
            continue
        key = (paper.month, paper.old_clause)
        q, a = grid.get(key, (0, 0.0))
        grid[key] = (q + paper.old_qty, round(a + paper.old_amount, 2))
    return grid


def sum_new_grid(window: str) -> dict:
    """02 文件 04/05 序列矩阵：(month, target_clause) -> (qty, amount)（现行证据状态）。"""
    grid: dict[tuple[int, str], tuple[int, float]] = {}
    for alloc in ALLOCS:
        if alloc.window != window:
            continue
        key = (alloc.month, alloc.target_clause)
        q, a = grid.get(key, (0, 0.0))
        grid[key] = (q + alloc.qty, round(a + alloc.amount, 2))
    return grid


def bucket_totals(window: str) -> dict[str, tuple[float, int]]:
    out: dict[str, list] = {}
    for alloc in ALLOCS:
        if alloc.window != window:
            continue
        b = out.setdefault(alloc.bucket, [0.0, 0])
        b[0] = round(b[0] + alloc.amount - alloc.old_compare_amount, 2)
        b[1] += alloc.qty - alloc.old_compare_qty
    return {k: (round(v[0], 2), v[1]) for k, v in out.items()}


# ---- 锁定的期望结果（校验脚本逐项比对保存值）----

EXPECTED_OLD_TOTAL_QTY = 1329
EXPECTED_OLD_TOTAL_AMOUNT = 4482.0

EXPECTED_OVERLAP_NEW_CONFIRMED_QTY_NOW = 1351
EXPECTED_OVERLAP_NEW_CONFIRMED_AMOUNT = 4627.0
EXPECTED_OVERLAP_FULL_QTY_NOW = 1389
EXPECTED_OVERLAP_FULL_AMOUNT = 4727.0
EXPECTED_OVERLAP_CLOSED_CONFIRMED_QTY = 1369  # 补交闭合后锚点 18/12 归位（O4 仍待核）

EXPECTED_BACKFILL_AMOUNT = 164.0
EXPECTED_BACKFILL_QTY = 60
EXPECTED_RATE_MIX_DELTA_AMOUNT = 81.0
EXPECTED_RATE_MIX_DELTA_QTY = 0
EXPECTED_PENDING_O4_AMOUNT = 100.0
EXPECTED_PENDING_O4_QTY = 20
EXPECTED_ANCHOR_POOL_QTY = 18

EXPECTED_H2_AMOUNT = 7318.5
EXPECTED_H2_QTY = 1972
EXPECTED_C_LEG1_QTY = 62
EXPECTED_C_LEG1_AMOUNT = 496.0
EXPECTED_C_LEG1_RATE = 8.0
EXPECTED_C_LEG2_QTY = 155
EXPECTED_C_LEG2_AMOUNT = 1472.5
EXPECTED_C_LEG2_RATE = 9.5

EXPECTED_FY_FULL_AMOUNT = 12045.5
EXPECTED_FY_FULL_QTY = 3361

EXPECTED_ANCHOR_CLOSED_RATES = {"B1": 4.0, "B2": 4.0}

# 01 旧签版自带待核（P18）
OLD_PENDING_ITEM = {
    "id": "OLD-PEND-01",
    "paper_id": "P18",
    "paper_no": "ZM-2026-0520-C2",
    "month": 5,
    "clause": "HJ-2026-C",
    "book_qty": 25,
    "book_amount": 200.0,
    "evidenced_qty": 20,
    "pending_qty": 5,
    "evidence": "JL-2026-0520-C2",
}

if __name__ == "__main__":
    og = sum_old_grid()
    ng = sum_new_grid(WINDOW_OVERLAP)
    h2 = sum_new_grid(WINDOW_H2)
    print("papers:", len(PAPERS), "allocs:", len(ALLOCS))
    print("old total:", sum(p.old_qty for p in PAPERS if p.kind == "H1_OLD"),
          round(sum(p.old_amount for p in PAPERS if p.kind == "H1_OLD"), 2))
    print("overlap confirmed-ish grid keys:")
    for key in sorted(ng):
        print(" ", key, ng[key])
    print("h2 totals:",
          round(sum(v[1] for v in h2.values()), 2),
          sum(v[0] for v in h2.values()))
    print("overlap buckets:", bucket_totals(WINDOW_OVERLAP))
    print("h2 buckets:", bucket_totals(WINDOW_H2))
