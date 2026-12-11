"""Report-focused compatibility entry point.

Re-exports the settlement report and pager API from
:mod:`databases.settlement`.
"""

from __future__ import annotations

from .settlement import *  # noqa: F401,F403
from .settlement import (  # noqa: F401
    Page,
    SettlementReport,
    SettlementPager,
    SettlementService,
    TeamSettlement,
    TeamStatus,
    WorkOrderFact,
    build_daily_settlement,
    fetch_first_page,
    get_daily_settlement,
    paginate_work_orders,
)

__all__ = [name for name in globals() if not name.startswith("_")]
