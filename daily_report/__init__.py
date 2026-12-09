"""daily_report -- DST-safe, versioned device measurement daily reports.

Public API::

    from daily_report import (
        DailyReportService,
        MemoryStore,
        MongoStore,
        DeviceConfig,
        SegmentRecord,
        DowntimeRecord,
        CorrectionDocument,
        CorrectionOperation,
        DayAccount,
        ReportVersion,
        ShiftSchedule,
        Interval,
        grids_cell_equal,
    )

The package computes, per device and local shift day:

- ``covered_ms``            -- time with valid observation coverage (union)
- ``explicit_downtime_ms``  -- authoritatively declared downtime (exclusive)
- ``unobserved_ms``         -- neither observed nor explicitly stopped

It supports signed immutable report versions with atomic cross-day
publication, independent reopening of any signed version, authority-ordered
correction precedence (late older supplements never override newer signed
records), and query-accounted incremental recomputation whose grid is
cell-for-cell identical to a full recompute of the same state.
"""

from __future__ import annotations

from .intervals import Interval, merge_intervals, partition_window
from .model import (
    CorrectionDocument,
    CorrectionOperation,
    DayAccount,
    DeviceConfig,
    DowntimeRecord,
    RecomputeStats,
    ReportDraft,
    ReportVersion,
    SegmentRecord,
    grids_cell_equal,
)
from .service import ComputedGrid, DailyReportService, IncrementalResult
from .store import MemoryStore, Store
from .timegrid import ShiftSchedule, TimeWindow, as_utc, parse_instant

# Conventional aliases for callers that prefer the shorter class name.
DailyReport = DailyReportService
ReportService = DailyReportService

__version__ = "1.0.0"

__all__ = [
    "ComputedGrid",
    "CorrectionDocument",
    "CorrectionOperation",
    "DailyReport",
    "DailyReportService",
    "DayAccount",
    "DeviceConfig",
    "DowntimeRecord",
    "IncrementalResult",
    "Interval",
    "MemoryStore",
    "MongoStore",
    "ReportService",
    "RecomputeStats",
    "ReportDraft",
    "ReportVersion",
    "SegmentRecord",
    "ShiftSchedule",
    "Store",
    "TimeWindow",
    "__version__",
    "as_utc",
    "grids_cell_equal",
    "merge_intervals",
    "parse_instant",
    "partition_window",
]


def __getattr__(name: str):
    # MongoStore imports pymongo; keep the heavy import out of the core path.
    if name == "MongoStore":
        from .mongo_store import MongoStore

        return MongoStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
