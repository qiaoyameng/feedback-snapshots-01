"""Shift-stratified packaging reports.

This package is intentionally separate from the metrics client. It takes
captured job/timeout counts and produces an auditable comparison report; it
does not collect or scrape data itself.
"""

from .compare import assert_report_consistent, build_daily_report
from .model import (
    Capture,
    ReportError,
    ReportPolicy,
    ShiftSchedule,
    coalesce_partial_captures,
    normalize_captures,
)
from .release import (
    export_release,
    list_releases,
    open_release,
    save_release,
    verify_release,
)

__all__ = [
    "Capture",
    "ReportError",
    "ReportPolicy",
    "ShiftSchedule",
    "assert_report_consistent",
    "build_daily_report",
    "coalesce_partial_captures",
    "export_release",
    "list_releases",
    "normalize_captures",
    "open_release",
    "save_release",
    "verify_release",
]
