"""GSB1109-PERSONAL-63136 叙述中的固定签单数据。

所有字符串均与题面一致：

* R1：已发布且两个出口成品均可读的基线版本。
* SHEET-R2-INIT：R2 首次签单，M02 金额 8、备注为 ``北仓\\n已复核``
  （两个汉字段落之间是一个真实换行）。
* SHEET-R2-FIX：一次补签，只把 M02 改为单行备注 ``已复核``。
* SHEET-S3：另一份签单，M03 源修订号改变但显示内容相同，
  M01 的兼容合同版次升到 ``legacy-line-v2``。
"""

from __future__ import annotations

from .contracts import TEXT_CONTRACT_V1, TEXT_CONTRACT_V2
from .model import SignatureSheet, SourceItem

R1_RELEASE = "R1"
R2_RELEASE = "R2"
R3_RELEASE = "R3"

RUN_R1_SEED = "RUN-R1-SEED"
RUN_R2_INIT = "RUN-R2-1"
RUN_R2_FIX = "RUN-R2-2"
RUN_S3 = "RUN-S3-1"

SHEET_R1 = SignatureSheet(
    sheet_id="SHEET-R1",
    items=(
        SourceItem("M01", 10, "北仓", "rev-1"),
        SourceItem("M02", 5, "旧备注", "rev-1"),
        SourceItem("M03", 0, "复核", "rev-1"),
    ),
    text_contract_version=TEXT_CONTRACT_V1,
)

SHEET_R2_INIT = SignatureSheet(
    sheet_id="SHEET-R2-INIT",
    items=(
        SourceItem("M01", 12, "北仓", "rev-2"),
        SourceItem("M02", 8, "北仓\n已复核", "rev-2"),
        SourceItem("M03", 0, "复核", "rev-2"),
    ),
    text_contract_version=TEXT_CONTRACT_V1,
)

SHEET_R2_FIX = SignatureSheet(
    sheet_id="SHEET-R2-FIX",
    items=(
        SourceItem("M02", 8, "已复核", "rev-3"),
    ),
    text_contract_version=TEXT_CONTRACT_V1,
)

SHEET_S3 = SignatureSheet(
    sheet_id="SHEET-S3",
    items=(
        SourceItem("M01", 12, "北仓", "rev-2"),
        SourceItem("M02", 8, "已复核", "rev-3"),
        SourceItem("M03", 0, "复核", "rev-3"),
    ),
    text_contract_version=TEXT_CONTRACT_V2,
)

#: 各正式版本兼容文本的逐字期望（v1 无尾换行；R3 为 v2 带最终换行）。
R1_TEXT_EXPECTED = "M01|10|北仓\nM02|5|旧备注\nM03|0|复核"
R2_TEXT_EXPECTED = "M01|12|北仓\nM02|8|已复核\nM03|0|复核"
R3_TEXT_EXPECTED = "M01|12|北仓\nM02|8|已复核\nM03|0|复核\n"

#: 题面点名的两条正常 R2 兼容行。
R2_M01_LINE = "M01|12|北仓"
R2_M03_LINE = "M03|0|复核"
R2_FIXED_M02_LINE = "M02|8|已复核"

#: 若把带换行备注直接拼进旧格式，会得到的坏物理文本（仅用于演示旧工具失败）。
R2_BROKEN_NAIVE_DOCUMENT = (
    "M01|12|北仓\n"
    "M02|8|北仓\n"
    "已复核\n"
    "M03|0|复核"
)
