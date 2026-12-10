"""Business-time registration entry point.

The full daily-report and reconciliation implementation lives in
:mod:`gcsfs.daily_report`; this module offers the concept-oriented names for
workflows centered on the supplier-declared ``business_time`` metadata.
"""

from .daily_report import (
    CONFIRMED,
    PENDING,
    REVOKED,
    DailyReport,
    DailyReportRegistry,
    HandoverWindow,
    Receipt,
    ReconciliationNotice,
    business_date_of,
    parse_timestamp,
)

BusinessTimeReport = DailyReport
BusinessTimeRegistry = DailyReport
BusinessTimeLedger = DailyReport
BusinessTimeManager = DailyReport
BusinessTimeReceipt = Receipt
BusinessTimeNotice = ReconciliationNotice

__all__ = [
    "CONFIRMED",
    "PENDING",
    "REVOKED",
    "BusinessTimeLedger",
    "BusinessTimeManager",
    "BusinessTimeNotice",
    "BusinessTimeReceipt",
    "BusinessTimeRegistry",
    "BusinessTimeReport",
    "DailyReport",
    "DailyReportRegistry",
    "HandoverWindow",
    "Receipt",
    "ReconciliationNotice",
    "business_date_of",
    "parse_timestamp",
]
