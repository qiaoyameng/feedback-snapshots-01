"""Root-level compatibility shim for ``daily_settlement``.

The canonical implementation lives in :mod:`databases.settlement`; this file
lets scenarios and tests import the feature as a top-level module when the
repository root is on ``sys.path`` (for example under ``python -m pytest``).
"""

from databases.settlement import *  # noqa: F401,F403
from databases.settlement import (  # noqa: F401
    Cursor,
    Page,
    SettlementReport,
    SettlementPager,
    SettlementService,
    TableSpec,
    TeamSettlement,
    TeamStatus,
    WorkOrderFact,
    build_daily_settlement,
    fetch_first_page,
    get_daily_settlement,
    paginate_work_orders,
)

__all__ = [name for name in globals() if not name.startswith("_")]
