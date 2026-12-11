"""Versioned daily report merging for meter counts, quality conclusions and dictionaries."""

from __future__ import annotations

from .service import (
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
]

__version__ = "1.0.0"
