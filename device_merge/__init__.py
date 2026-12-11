"""Device-number consolidation tool for the local SQLite exercise."""

from .core import (
    apply_request,
    historical_report,
    initialize,
    live_read,
    preflight,
    reference_history,
    request_merge,
    verify,
)

__all__ = [
    "apply_request",
    "historical_report",
    "initialize",
    "live_read",
    "preflight",
    "reference_history",
    "request_merge",
    "verify",
]
