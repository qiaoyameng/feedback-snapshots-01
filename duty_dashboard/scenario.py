"""Scenario fixtures for GSB1109-PERSONAL-62978.

The canonical story encoded here matches the duty-board brief exactly:

* V1 (旧版, 上午首次签发): A 周二报 0 (``TKT-A-TUE-001``),
  B 周三报 5 (``TKT-B-WED-001``).
* V2 (新版, 收班更正签发): A's reported item is corrected/moved from
  Tuesday 0 to Wednesday 8 as ticket version ``TKT-A-WED-002`` (same
  ``report_id``, ``correction_of`` the V1 ticket); B gains a second,
  genuinely independent pump source reporting 3
  (``TKT-B-WED-002``, pump PUMP-B2).  A duplicate re-submission of that
  second source is kept in the raw ingest ledger but collapsed by
  ``dedupe_key``.
  Expected V2 board: A 周二 has no point; B 周三 = 5 + 3 = 8 with two
  original tickets drillable.
* V3-ROBUST adds an extra comparison date (周一), two stations that share
  the display name ``A`` (distinct ``station_id`` in different regions),
  and a replaced source batch while ticket primary keys stay stable.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from .model import (
    MON,
    TUE,
    WED,
    Issuance,
    LayoutProfile,
    Region,
    Station,
    Ticket,
)
from .store import DashboardStore

ISSUANCE_V1 = "V1"
ISSUANCE_V2 = "V2"
ISSUANCE_V3 = "V3-ROBUST"

BATCH_AM = "BATCH-AM-20261209"
BATCH_END = "BATCH-END-20261209"
BATCH_CMP = "BATCH-CMP-20261207"
BATCH_END_REPL = "BATCH-END-20261210-REPL"

ST_A = "ST-A"
ST_B = "ST-B"
ST_A_EAST = "ST-A-EAST"
ST_A_WEST = "ST-A-WEST"

REGION_NORTH = "RG-N"
REGION_SOUTH = "RG-S"
REGION_EAST = "RG-E"
REGION_WEST = "RG-W"

# ---- stable ticket primary keys ---------------------------------------

TKT_A_TUE_001 = "TKT-A-TUE-001"
TKT_B_WED_001 = "TKT-B-WED-001"
TKT_A_WED_002 = "TKT-A-WED-002"
TKT_B_WED_002 = "TKT-B-WED-002"
TKT_A_MON_CMP = "TKT-A-MON-CMP"
TKT_B_MON_CMP = "TKT-B-MON-CMP"
TKT_XE_MON = "TKT-XE-MON-001"
TKT_XE_WED = "TKT-XE-WED-007"
TKT_XW_MON = "TKT-XW-MON-002"
TKT_XW_WED = "TKT-XW-WED-009"

REPORT_A = "RPT-A-20261208-01"
REPORT_B_AM = "RPT-B-20261209-AM-01"
REPORT_B_END = "RPT-B-20261209-END-02"

V1_SCOPE = [TKT_A_TUE_001, TKT_B_WED_001]
V2_SCOPE = [TKT_A_WED_002, TKT_B_WED_001, TKT_B_WED_002]
V3_SCOPE = V2_SCOPE + [
    TKT_A_MON_CMP,
    TKT_B_MON_CMP,
    TKT_XE_MON,
    TKT_XE_WED,
    TKT_XW_MON,
    TKT_XW_WED,
]

# View registry used by the incremental-correction planner.
ALL_VIEW_IDS = [
    "grid:值班看板:main",
    "grid:值班看板:morning",
    "grid:值班看板:end",
    "chart:站图",
    "chart:区域图",
    "map:区域图:markers",
    "evidence:证据回查:blocks",
    "metadata:封面",
]


def payload_sha(*parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def core_regions() -> list[Region]:
    return [
        Region(REGION_NORTH, "北区", 2, 1, 7, 9, "#DCE6F1", "#1F3864"),
        Region(REGION_SOUTH, "南区", 8, 10, 14, 19, "#E2EFDA", "#375623"),
    ]


def robust_regions() -> list[Region]:
    return core_regions() + [
        Region(REGION_EAST, "东区", 2, 10, 7, 19, "#FCE4D6", "#833C00"),
        Region(REGION_WEST, "西区", 8, 1, 14, 9, "#FFF2CC", "#7F6000"),
    ]


def core_stations() -> list[Station]:
    return [
        Station(ST_A, "A", REGION_NORTH, map_row=4, map_col=4),
        Station(ST_B, "B", REGION_SOUTH, map_row=10, map_col=14),
    ]


def robust_stations() -> list[Station]:
    return core_stations() + [
        Station(ST_A_EAST, "A", REGION_EAST, map_row=4, map_col=15),
        Station(ST_A_WEST, "A", REGION_WEST, map_row=10, map_col=4),
    ]


def standard_profile() -> LayoutProfile:
    return LayoutProfile(
        layout_id="standard-tue-wed",
        date_axis=[TUE, WED],
        compare_dates=frozenset(),
    )


def robust_profile() -> LayoutProfile:
    # Extra comparison date inserted as the first axis column.  Layout is
    # key-driven, so insertion cannot shift key resolution.
    return LayoutProfile(
        layout_id="robust-mon-compare",
        date_axis=[MON, TUE, WED],
        compare_dates=frozenset({MON}),
    )


def alt_layout_profile() -> LayoutProfile:
    # A changed layout: comparison column moved to the end and station
    # order reversed.  Links and chart ranges must still resolve by key.
    return LayoutProfile(
        layout_id="alt-reordered",
        date_axis=[TUE, WED, MON],
        compare_dates=frozenset({MON}),
        station_order=[ST_B, ST_A, ST_A_WEST, ST_A_EAST],
    )


def seed_store(db_path: str | Path) -> DashboardStore:
    """Create and populate the canonical keyed store (fresh file)."""
    store = DashboardStore(db_path)

    # All regions exist in the canonical store; each frozen workbook only
    # renders regions of its own issuance's covered stations.
    for region in robust_regions():
        store.add_region(region)
    for station in core_stations():
        store.add_station(station)

    store.add_issuance(Issuance(
        ISSUANCE_V1, "旧版 · 上午首次签发", "2026-12-09T08:30:00",
        "上午批次实际签发范围：A 周二报 0；B 周三报 5。",
    ))
    store.add_issuance(Issuance(
        ISSUANCE_V2, "新版 · 收班更正签发", "2026-12-09T20:30:00",
        "收班更正：A 的报量项由周二 0 更正移至周三 8；"
        "B 并入第二个独立泵源报 3（同份重投已按 dedupe_key 合并）。",
    ))
    store.add_issuance(Issuance(
        ISSUANCE_V3, "演进版 · 对照日期与同名站", "2026-12-10T09:00:00",
        "插入周一对照日期；加入两个显示名同为 A 的站点；"
        "收班来源批次更换为替换批次，ticket 主键不变。",
    ))

    # ---- batches --------------------------------------------------------
    store.add_batch(BATCH_AM, "上午报量批次（2026-12-09 上午）",
                    "2026-12-09T08:20:00")
    store.add_batch(BATCH_END, "收班报量批次（2026-12-09 收班）",
                    "2026-12-09T20:15:00", replaced_by=BATCH_END_REPL)
    store.add_batch(BATCH_CMP, "周一对照日期批次（2026-12-07）",
                    "2026-12-07T20:00:00")
    store.add_batch(BATCH_END_REPL, "收班报量批次替换导出（2026-12-10）",
                    "2026-12-10T08:00:00")

    # ---- raw ingest ledger (all physical rows, duplicates kept) ---------
    store.record_ingest(
        "ING-AM-A-TUE-001", BATCH_AM, "PUMP-A1-20261208-0001",
        "DUP-SRC-A-TUE-AM-0001", ST_A, TUE, 0,
        payload_sha("PUMP-A1", TUE, "0"), "2026-12-09T07:50:00")
    store.record_ingest(
        "ING-AM-B-WED-001", BATCH_AM, "PUMP-B1-20261209-0005",
        "DUP-SRC-B-WED-AM-0005", ST_B, WED, 5,
        payload_sha("PUMP-B1", WED, "5"), "2026-12-09T08:05:00")
    store.record_ingest(
        "ING-END-A-WED-002", BATCH_END, "PUMP-A1-20261209-0008-R2",
        "DUP-SRC-A-WED-END-008", ST_A, WED, 8,
        payload_sha("PUMP-A1", WED, "8", "R2"), "2026-12-09T20:05:00")
    store.record_ingest(
        "ING-END-B-WED-002", BATCH_END, "PUMP-B2-20261209-0003",
        "DUP-SRC-B-WED-END-003", ST_B, WED, 3,
        payload_sha("PUMP-B2", WED, "3"), "2026-12-09T20:10:00")
    # Same physical B2 submission re-uploaded: 同份重投.
    store.record_ingest(
        "ING-END-B-WED-002-DUP", BATCH_END, "PUMP-B2-20261209-0003",
        "DUP-SRC-B-WED-END-003", ST_B, WED, 3,
        payload_sha("PUMP-B2", WED, "3"), "2026-12-09T20:40:00",
        duplicate_of_ingest="ING-END-B-WED-002")
    store.record_ingest(
        "ING-CMP-A-MON", BATCH_CMP, "PUMP-A1-20261207-0002",
        "DUP-SRC-A-MON-CMP-002", ST_A, MON, 2,
        payload_sha("PUMP-A1", MON, "2"), "2026-12-07T19:30:00")
    store.record_ingest(
        "ING-CMP-B-MON", BATCH_CMP, "PUMP-B1-20261207-0004",
        "DUP-SRC-B-MON-CMP-004", ST_B, MON, 4,
        payload_sha("PUMP-B1", MON, "4"), "2026-12-07T19:35:00")

    # ---- canonical tickets ---------------------------------------------
    tickets = [
        Ticket(TKT_A_TUE_001, REPORT_A, 1, None, "superseded",
               ST_A, BATCH_AM, "PUMP-A1", "A站1号泵", "morning",
               TUE, 0, "DUP-SRC-A-TUE-AM-0001",
               "2026-12-09T07:50:00", ISSUANCE_V1),
        Ticket(TKT_B_WED_001, REPORT_B_AM, 1, None, "issued",
               ST_B, BATCH_AM, "PUMP-B1", "B站1号泵", "morning",
               WED, 5, "DUP-SRC-B-WED-AM-0005",
               "2026-12-09T08:05:00", ISSUANCE_V1),
        Ticket(TKT_A_WED_002, REPORT_A, 2, TKT_A_TUE_001, "issued",
               ST_A, BATCH_END, "PUMP-A1", "A站1号泵（更正来件）",
               "shift_end", WED, 8, "DUP-SRC-A-WED-END-008",
               "2026-12-09T20:05:00", ISSUANCE_V2),
        Ticket(TKT_B_WED_002, REPORT_B_END, 1, None, "issued",
               ST_B, BATCH_END, "PUMP-B2", "B站2号泵（独立第二来源）",
               "shift_end", WED, 3, "DUP-SRC-B-WED-END-003",
               "2026-12-09T20:10:00", ISSUANCE_V2),
        Ticket(TKT_A_MON_CMP, "RPT-A-20261207-CMP", 1, None, "issued",
               ST_A, BATCH_CMP, "PUMP-A1", "A站1号泵", "morning",
               MON, 2, "DUP-SRC-A-MON-CMP-002",
               "2026-12-07T19:30:00", ISSUANCE_V3),
        Ticket(TKT_B_MON_CMP, "RPT-B-20261207-CMP", 1, None, "issued",
               ST_B, BATCH_CMP, "PUMP-B1", "B站1号泵", "morning",
               MON, 4, "DUP-SRC-B-MON-CMP-004",
               "2026-12-07T19:35:00", ISSUANCE_V3),
    ]
    for ticket in tickets:
        store.register_ticket(ticket)

    # Same-name stations in different regions with their own tickets.
    store.add_station(Station(ST_A_EAST, "A", REGION_EAST, map_row=4, map_col=15))
    store.add_station(Station(ST_A_WEST, "A", REGION_WEST, map_row=10, map_col=4))
    for ingest in [
        ("ING-XE-MON", BATCH_CMP, "PUMP-XE-1-20261207-0001",
         "DUP-SRC-XE-MON-001", ST_A_EAST, MON, 1,
         payload_sha("PUMP-XE-1", MON, "1"), "2026-12-07T19:40:00", None),
        ("ING-XE-WED", BATCH_END, "PUMP-XE-1-20261209-0007",
         "DUP-SRC-XE-WED-007", ST_A_EAST, WED, 7,
         payload_sha("PUMP-XE-1", WED, "7"), "2026-12-09T20:12:00", None),
        ("ING-XW-MON", BATCH_CMP, "PUMP-XW-1-20261207-0002",
         "DUP-SRC-XW-MON-002", ST_A_WEST, MON, 2,
         payload_sha("PUMP-XW-1", MON, "2"), "2026-12-07T19:45:00", None),
        ("ING-XW-WED", BATCH_END, "PUMP-XW-1-20261209-0009",
         "DUP-SRC-XW-WED-009", ST_A_WEST, WED, 9,
         payload_sha("PUMP-XW-1", WED, "9"), "2026-12-09T20:18:00", None),
    ]:
        store.record_ingest(*ingest)

    robust_tickets = [
        Ticket(TKT_XE_MON, "RPT-XE-20261207", 1, None, "issued",
               ST_A_EAST, BATCH_CMP, "PUMP-XE-1", "东区A站1号泵",
               "morning", MON, 1, "DUP-SRC-XE-MON-001",
               "2026-12-07T19:40:00", ISSUANCE_V3),
        Ticket(TKT_XE_WED, "RPT-XE-20261209", 1, None, "issued",
               ST_A_EAST, BATCH_END, "PUMP-XE-1", "东区A站1号泵",
               "shift_end", WED, 7, "DUP-SRC-XE-WED-007",
               "2026-12-09T20:12:00", ISSUANCE_V3),
        Ticket(TKT_XW_MON, "RPT-XW-20261207", 1, None, "issued",
               ST_A_WEST, BATCH_CMP, "PUMP-XW-1", "西区A站1号泵",
               "morning", MON, 2, "DUP-SRC-XW-MON-002",
               "2026-12-07T19:45:00", ISSUANCE_V3),
        Ticket(TKT_XW_WED, "RPT-XW-20261209", 1, None, "issued",
               ST_A_WEST, BATCH_END, "PUMP-XW-1", "西区A站1号泵",
               "shift_end", WED, 9, "DUP-SRC-XW-WED-009",
               "2026-12-09T20:18:00", ISSUANCE_V3),
    ]
    for ticket in robust_tickets:
        store.register_ticket(ticket)

    # Replacement batch carries the same canonical tickets (batch swap only).
    for ticket_id in [TKT_A_WED_002, TKT_B_WED_002, TKT_XE_WED, TKT_XW_WED]:
        store.link_ticket_batch(BATCH_END_REPL, ticket_id, role="replacement")

    store.record_correction_event(
        "CORR-A-20261209-01", REPORT_A, TKT_A_TUE_001, TKT_A_WED_002,
        "2026-12-09T20:20:00",
        "收班核对：A 报量项日期误记周二且数量为占位 0，"
        "实际来件 8 属周三，按真实主键更正移日。",
    )

    store.add_scope(ISSUANCE_V1, V1_SCOPE)
    store.add_scope(ISSUANCE_V2, V2_SCOPE)
    store.add_scope(ISSUANCE_V3, V3_SCOPE)
    store.commit()
    return store


def build_incremental_demo_store(canonical_db: str | Path,
                                  demo_db: str | Path) -> DashboardStore:
    """Copy the canonical store and apply one isolated A-station correction.

    The copy keeps the full history on disk, but the correction transaction
    only touches the A report chain; the trace audit proves that no
    unrelated chart data or all historical tickets are revisited.
    """
    Path(demo_db).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(canonical_db, demo_db)
    store = DashboardStore(demo_db, trace=True, reset=False)
    store.apply_single_station_correction(
        event_id="CORR-A-LATE-20261210-01",
        report_id=REPORT_A,
        new_ticket_id="TKT-A-WED-003-LATE",
        new_version=3,
        new_date=WED,
        new_quantity=10,
        new_dedupe_key="DUP-SRC-A-WED-END-010-LATE",
        new_batch_id=BATCH_END_REPL,
        applied_at="2026-12-10T10:15:00",
        reason="单站晚更正：A 周三收班来件复秤 8 -> 10，仅影响 A 站。",
    )
    store.commit()
    return store
