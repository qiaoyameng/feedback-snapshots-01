"""Two-day crew daily settlement with windowed, stable keyset pagination.

Public entry points::

    from databases.settlement import (
        SettlementService,
        build_daily_settlement,
        paginate_work_orders,
        TableSpec,
        SettlementReport,
        SettlementPager,
    )

The module is intentionally self-contained: it only depends on the
``databases`` package and the SQLite driver used by the local checks.
"""

from __future__ import annotations

from .model import (
    TOTAL_MARKER,
    Cursor,
    OrderSummary,
    Page,
    SettlementReport,
    TeamSettlement,
    TeamStatus,
    WorkOrderFact,
)
from .schema import (
    DEFAULT_SPEC,
    SAMPLE_ANCHOR_DATE,
    SAMPLE_DAY_END,
    SAMPLE_DAY_START,
    SAMPLE_TS,
    SAMPLE_WINDOW_END,
    SAMPLE_WINDOW_START,
    SEED_ATTENDANCE,
    SEED_COVERAGE,
    SEED_TEAMS,
    SEED_WORK_ORDERS,
    TableSpec,
    apply_schema_sync,
    build_sample_sqlite_file,
    insert_same_timestamp_batch_sync,
    recent_two_day_window,
    seed_sample_sync,
)
from .service import (
    QueryRecorder,
    SettlementPager,
    SettlementQueries,
    SettlementService,
    build_daily_settlement,
    fetch_first_page,
    get_daily_settlement,
    paginate_work_orders,
    record_queries,
)

__all__ = [
    # core service / pager
    "SettlementService",
    "SettlementPager",
    "SettlementQueries",
    "QueryRecorder",
    "record_queries",
    "build_daily_settlement",
    "get_daily_settlement",
    "paginate_work_orders",
    "fetch_first_page",
    # result types
    "SettlementReport",
    "TeamSettlement",
    "TeamStatus",
    "WorkOrderFact",
    "Page",
    "Cursor",
    "OrderSummary",
    "TOTAL_MARKER",
    # schema / configuration / fixtures
    "TableSpec",
    "DEFAULT_SPEC",
    "recent_two_day_window",
    "apply_schema_sync",
    "seed_sample_sync",
    "build_sample_sqlite_file",
    "insert_same_timestamp_batch_sync",
    "SAMPLE_TS",
    "SAMPLE_WINDOW_START",
    "SAMPLE_WINDOW_END",
    "SAMPLE_DAY_START",
    "SAMPLE_DAY_END",
    "SAMPLE_ANCHOR_DATE",
    "SEED_TEAMS",
    "SEED_WORK_ORDERS",
    "SEED_ATTENDANCE",
    "SEED_COVERAGE",
    # conventional aliases
    "DailySettlementService",
    "DailySettlement",
    "DailySettlementReport",
    "DailySettlementPager",
    "WorkOrderPager",
    "KeysetPager",
    "load_daily_settlement",
    "render_daily_settlement",
    "paginate_settlement",
    "query_daily_settlement",
]


# ---------------------------------------------------------------------------
# Conventional aliases for callers/tests that name the feature after the
# domain concept ("daily settlement") rather than the implementation module.
# ---------------------------------------------------------------------------

DailySettlementService = SettlementService
DailySettlementPager = SettlementPager
WorkOrderPager = SettlementPager
KeysetPager = SettlementPager
DailySettlementReport = SettlementReport
DailySettlement = SettlementReport


async def load_daily_settlement(
    database,
    window_start: str = SAMPLE_WINDOW_START,
    window_end: str = SAMPLE_WINDOW_END,
    spec: "TableSpec | None" = None,
) -> SettlementReport:
    return await build_daily_settlement(database, window_start, window_end, spec)


async def render_daily_settlement(
    database,
    window_start: str,
    window_end: str,
    spec: "TableSpec | None" = None,
) -> dict:
    report = await build_daily_settlement(database, window_start, window_end, spec)
    return report.to_dict()


async def paginate_settlement(
    database,
    window_start: str,
    window_end: str,
    page_size: int = 1,
    spec: "TableSpec | None" = None,
) -> list[WorkOrderFact]:
    return await paginate_work_orders(
        database, window_start, window_end, page_size, spec
    )


async def query_daily_settlement(
    database,
    window_start: str,
    window_end: str,
    page_size: int = 1,
    spec: "TableSpec | None" = None,
) -> "Page":
    return await fetch_first_page(database, window_start, window_end, page_size, spec)
