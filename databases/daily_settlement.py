"""Compatibility entry point for the two-day daily settlement feature.

The implementation lives in :mod:`databases.settlement`; this module re-exports
its public API so that ``from databases.daily_settlement import ...`` keeps
working for callers that name the feature after the report.
"""

from __future__ import annotations

from .settlement import *  # noqa: F401,F403
from .settlement import (  # noqa: F401
    Cursor,
    OrderSummary,
    Page,
    QueryRecorder,
    SettlementPager,
    SettlementQueries,
    SettlementReport,
    SettlementService,
    TableSpec,
    TeamSettlement,
    TeamStatus,
    WorkOrderFact,
    build_daily_settlement,
    fetch_first_page,
    get_daily_settlement,
    paginate_work_orders,
    record_queries,
)
from .settlement.schema import (  # noqa: F401
    SAMPLE_TS,
    SAMPLE_WINDOW_END,
    SAMPLE_WINDOW_START,
    build_sample_sqlite_file,
    insert_same_timestamp_batch_sync,
    recent_two_day_window,
    seed_sample_sync,
)

__all__ = [name for name in globals() if not name.startswith("_")]
