"""Versioned daily region/expense-type pivot reports.

The package implements the workflow described in the request:

* one issued pivot per report date;
* confirmed-version precedence for transactions, so a late copy of an older
  revision never overwrites a correction;
* a delta report that traces the contribution that left a cell, the
  contribution that entered a cell, and the subtotal changes on both sides;
* a Joblib-backed per-cell/per-subtotal cache;
* a recomputation scope limited to metrics whose inputs actually changed,
  plus metrics whose local cache is missing (the latter are marked as cache
  repairs rather than business deltas);
* atomic version publishing: a failed recomputation never replaces the last
  issued version.

The public entry point is :class:`daily_pivot.engine.ReportEngine`.
"""

from .engine import PublishFailure, ReportEngine
from .ledger import Ledger
from .model import CellKey, Metric, Transaction
from .store import VersionStore

__all__ = [
    "CellKey",
    "Ledger",
    "Metric",
    "PublishFailure",
    "ReportEngine",
    "Transaction",
    "VersionStore",
]
