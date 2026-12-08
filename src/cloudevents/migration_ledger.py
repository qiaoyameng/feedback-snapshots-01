"""
Flat-module compatibility entry point for the migration ledger.

Canonical implementation: :mod:`cloudevents.migration`.
"""

from __future__ import annotations

from cloudevents.migration import *  # noqa: F401,F403
from cloudevents.migration import (  # noqa: F401
    CrashHook,
    EntryMode,
    HistoricalReview,
    IssuerKey,
    IssuerRegistry,
    LegacyEntryLedger,
    MigrationGateway,
    MigrationService,
    TimeFact,
    TimeSupplement,
    WireMessage,
    compare_gateway_to_replay,
    independent_replay,
    issue_supplement,
)
