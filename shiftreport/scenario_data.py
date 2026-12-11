"""题面两幕场景的固定数据与期望值（确定性，可复算）。

第一幕（A/B 工位，无夏令时，+08:00）：
- 周一夜班原窗口 2026-12-07 22:00 -> 2026-12-08 06:00；
- A1=3 在周二 00:15；A2=4 在周二 05:45；
- B1=5 与 A1 同一 UTC 时刻，但属于 B 自己的独立工班；
- 更正单 CR-A 把当周 A 夜班有效结束提前到 05:30（半开截止，
  恰好 05:30 的来件归后班）。

第二幕（C/D 工位，跨美洲夏令时回拨，2026-11-01）：
- 墙钟同为 01:30 的 C1（偏移 -04，UTC 05:30）与
  C2（偏移 -05，UTC 06:30）分属先后两个实际班；
- C3 墙钟 01:30 缺偏移，留待核；补签明确为 -05 后归入后班；
- 更正 CR-C 把 C 早班新截止定在 05:45Z（两个 01:30 UTC 之间）；
- D1 同墙钟 01:30（-04）在 D 自己班表，不受 C 更正影响。
"""

from __future__ import annotations

from dataclasses import dataclass

from .timeutil import parse_offset_timestamp, wall_with_offset_to_epoch

BUILD_TS = "2026-12-12T08:30:00+08:00"

# ---------------------------------------------------------------- A/B 幕

AB_BUSINESS_DAY = "2026-12-08"
AB_OLD_REPORT_ID = "R-AB-OLD"
AB_NEW_A_REPORT_ID = "R-A-NEW-CRA1"
AB_BUNDLE = "AB-20261208"

A_NIGHT_SHIFT_NO = "周一夜班(A-YE20261207)"
A_DAY_SHIFT_NO = "周二白班(A-DAY20261208)"
B_SHIFT_NO = "B独立工班(B-YE20261207)"

A_NIGHT_START = "2026-12-07T22:00:00+08:00"
A_NIGHT_END_ORIG = "2026-12-08T06:00:00+08:00"
A_NIGHT_END_CORRECTED = "2026-12-08T05:30:00+08:00"
A_DAY_END = "2026-12-08T14:00:00+08:00"
B_WINDOW_START = "2026-12-07T22:00:00+08:00"
B_WINDOW_END = "2026-12-08T06:00:00+08:00"

A1_WALL = "2026-12-08 00:15"
A2_WALL = "2026-12-08 05:45"
B1_WALL = "2026-12-08 00:15"
TZ_CN_OFFSET = 480

A1_EPOCH = wall_with_offset_to_epoch(A1_WALL, TZ_CN_OFFSET)
A2_EPOCH = wall_with_offset_to_epoch(A2_WALL, TZ_CN_OFFSET)
B1_EPOCH = wall_with_offset_to_epoch(B1_WALL, TZ_CN_OFFSET)
A_NIGHT_END_ORIG_EPOCH = parse_offset_timestamp(A_NIGHT_END_ORIG)
A_NIGHT_END_CR_EPOCH = parse_offset_timestamp(A_NIGHT_END_CORRECTED)
A_NIGHT_START_EPOCH = parse_offset_timestamp(A_NIGHT_START)
A_DAY_END_EPOCH = parse_offset_timestamp(A_DAY_END)

CR_A_ID = "CR-A-20261208-END0530"
CR_A_ORDER_REF = "ZG-A-20261208-01"
CR_A_ISSUED_AT = "2026-12-08T11:00:00+08:00"
RUN_CR_A = "RUN-CR-A-20261208"

CAL_AB_ORIG = "CAL-AB-ORIG"
CAL_AB_CRA1 = "CAL-AB-CRA1"

W_A_NIGHT_ORIG = "W-A-NIGHT-ORIG"
W_A_DAY_ORIG = "W-A-DAY-ORIG"
W_A_NIGHT_CR1 = "W-A-NIGHT-CR1"
W_A_DAY_CR1 = "W-A-DAY-CR1"
W_B_NIGHT = "W-B-NIGHT"

# 旧四列 CSV 的权威期望内容（与 data/legacy_shift_report.csv 一致）
LEGACY_EXPECTED_ROWS: list[tuple[str, str, str, int]] = [
    ("A", A_NIGHT_SHIFT_NO, "A1", 3),
    ("A", A_NIGHT_SHIFT_NO, "A2", 4),
    ("B", B_SHIFT_NO, "B1", 5),
]

# ---------------------------------------------------------------- DST 幕

DST_BUSINESS_DAY = "2026-11-01"
DST_OLD_REPORT_ID = "R-DST-OLD"
DST_C_REVISED_REPORT_ID = "R-C-NEW-CRC1"
DST_C_FINAL_REPORT_ID = "R-C-NEW-FINAL"
DST_BUNDLE = "DST-20261101"

C_EARLY_SHIFT_NO = "C跨回拨早班(C-DST-E1)"
C_LATE_SHIFT_NO = "C跨回拨后班(C-DST-L1)"
D_SHIFT_NO = "D同墙钟班(D-YE20261031)"

# 回拨夜两个“第一次/第二次” 01:30
C1_WALL = "2026-11-01 01:30"
C1_OFFSET = -240  # EDT UTC-4
C1_INSTANT = "2026-11-01T01:30:00-04:00"
C1_EPOCH = parse_offset_timestamp(C1_INSTANT)  # 05:30Z

C2_WALL = "2026-11-01 01:30"
C2_OFFSET = -300  # EST UTC-5
C2_INSTANT = "2026-11-01T01:30:00-05:00"
C2_EPOCH = parse_offset_timestamp(C2_INSTANT)  # 06:30Z

C3_WALL = "2026-11-01 01:30"
C3_DECLARED_OFFSET = -300
C3_RESOLVED_EPOCH = wall_with_offset_to_epoch(C3_WALL, C3_DECLARED_OFFSET)

D1_WALL = "2026-11-01 01:30"
D1_OFFSET = -240
D1_EPOCH = C1_EPOCH

# C 早班原窗口：周六 22:00 -04（02:00Z）至回拨点 01:00 -05（06:00Z）
C_EARLY_START_INSTANT = "2026-10-31T22:00:00-04:00"
C_EARLY_END_ORIG_INSTANT = "2026-11-01T01:00:00-05:00"
C_EARLY_START_EPOCH = parse_offset_timestamp(C_EARLY_START_INSTANT)
C_EARLY_END_ORIG_EPOCH = parse_offset_timestamp(C_EARLY_END_ORIG_INSTANT)  # 06:00Z

# 更正后早班截止：01:45 -04 = 05:45Z，严格位于两个 01:30 UTC 之间
C_EARLY_END_CR_INSTANT = "2026-11-01T01:45:00-04:00"
C_EARLY_END_CR_EPOCH = parse_offset_timestamp(C_EARLY_END_CR_INSTANT)  # 05:45Z

# C 后班窗口：回拨点 01:00 -05（06:00Z）至 07:00 -05（12:00Z）
C_LATE_START_INSTANT = "2026-11-01T01:00:00-05:00"
C_LATE_END_INSTANT = "2026-11-01T07:00:00-05:00"
C_LATE_START_EPOCH = parse_offset_timestamp(C_LATE_START_INSTANT)
C_LATE_END_EPOCH = parse_offset_timestamp(C_LATE_END_INSTANT)

# D 工位自有班表（同墙钟 01:30 不受 C 更正影响）
D_START_INSTANT = "2026-10-31T22:00:00-04:00"
D_END_INSTANT = "2026-11-01T08:00:00-05:00"
D_START_EPOCH = parse_offset_timestamp(D_START_INSTANT)
D_END_EPOCH = parse_offset_timestamp(D_END_INSTANT)

CR_C_ID = "CR-C-20261101-EARLYCUT"
CR_C_ORDER_REF = "ZG-C-20261101-02"
CR_C_ISSUED_AT = "2026-11-01T09:30:00-05:00"
RUN_CR_C = "RUN-CR-C-20261101"

SIG_C3_ID = "SO-C3-20261101-01"
SIG_C3_AT = "2026-11-01T10:15:00-05:00"
SIG_C3_SIGNER = "C工位值班长（补签）"
RUN_SIG_C3 = "RUN-SIG-C3-20261101"

RUN_READER = "RUN-READER-OLDREOPEN"
READER_ACTOR = "值班员-林屿（旧报翻阅）"

CAL_DST_ORIG = "CAL-DST-ORIG"
CAL_DST_CRC1 = "CAL-DST-CRC1"

W_C_EARLY_ORIG = "W-C-EARLY-ORIG"
W_C_LATE_ORIG = "W-C-LATE-ORIG"
W_C_EARLY_CR1 = "W-C-EARLY-CR1"
W_D_NIGHT = "W-D-NIGHT"


@dataclass(frozen=True)
class EventSeed:
    event_id: str
    station_code: str
    event_no: str
    qty: int
    wall_time: str
    offset_minutes: int | None
    utc_epoch: int | None
    status: str
    note: str


EVENT_SEEDS: list[EventSeed] = [
    EventSeed("A1", "A", "A1", 3, A1_WALL, TZ_CN_OFFSET, A1_EPOCH, "CONFIRMED",
              "周二 00:15 录入/发生，带 +08:00 偏移"),
    EventSeed("A2", "A", "A2", 4, A2_WALL, TZ_CN_OFFSET, A2_EPOCH, "CONFIRMED",
              "周二 05:45 录入/发生，原口径在周一夜班内"),
    EventSeed("B1", "B", "B1", 5, B1_WALL, TZ_CN_OFFSET, B1_EPOCH, "CONFIRMED",
              "与 A1 同一 UTC 时刻，归属 B 独立工班"),
    EventSeed("C1", "C", "C1", 1, C1_WALL, C1_OFFSET, C1_EPOCH, "CONFIRMED",
              "墙钟 01:30 第一次出现，工单自带明确偏移 -04:00"),
    EventSeed("C2", "C", "C2", 1, C2_WALL, C2_OFFSET, C2_EPOCH, "CONFIRMED",
              "墙钟 01:30 第二次出现（回拨后），工单自带明确偏移 -05:00"),
    EventSeed("C3", "C", "C3", 1, C3_WALL, None, None, "PENDING",
              "来件只写墙钟 01:30，缺偏移；两个实际班都可能接到，留待核"),
    EventSeed("D1", "D", "D1", 1, D1_WALL, D1_OFFSET, D1_EPOCH, "CONFIRMED",
              "D 工位同墙钟 01:30（-04），走 D 自有班表"),
]

STATION_SEEDS: list[tuple[str, str, str]] = [
    ("A", "A 装配工位", "Asia/Shanghai"),
    ("B", "B 装配工位（独立工班）", "Asia/Shanghai"),
    ("C", "C 跨夏令时回拨工位", "America/New_York"),
    ("D", "D 同墙钟对照工位", "America/New_York"),
]
