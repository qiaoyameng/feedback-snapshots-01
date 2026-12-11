"""Compatibility entry point for code importing ``daily_report_merge``."""

from __future__ import annotations

from daily_report.scenario import run_demo
from daily_report.service import (
    DailyReportError,
    DailyReportService,
    ReportDependencyNotReady,
    ReportNotFound,
    canonical_amount,
    fingerprint,
)

__all__ = [
    "DailyReportError",
    "DailyReportService",
    "ReportDependencyNotReady",
    "ReportNotFound",
    "canonical_amount",
    "fingerprint",
    "run_demo",
]
