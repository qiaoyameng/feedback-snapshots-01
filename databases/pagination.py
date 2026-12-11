"""Stable keyset pagination primitives used by the settlement report.

The historical bug was pagination by the non-unique work-order number with a
``> last_number`` cursor: teams A and B both have order number ``17`` with the
same timestamp, so the second ``17`` was skipped.  The fix is a composite
cursor ending in the unique row identifier
``(order_no, occurred_at, rowid)`` plus a fixed snapshot watermark for an
already-opened report.

This module re-exports the tested settlement pager and cursor types so that
``from databases.pagination import KeysetPager, Cursor`` also works.
"""

from __future__ import annotations

from .settlement.model import Cursor, Page, WorkOrderFact  # noqa: F401
from .settlement.service import SettlementPager, SettlementService  # noqa: F401
from .settlement import (  # noqa: F401
    KeysetPager,
    WorkOrderPager,
    paginate_work_orders,
)

__all__ = [
    "Cursor",
    "Page",
    "WorkOrderFact",
    "SettlementPager",
    "SettlementService",
    "KeysetPager",
    "WorkOrderPager",
    "paginate_work_orders",
]
