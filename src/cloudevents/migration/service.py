"""
Service-style entry point for the migration ledger.

Thin compatibility facade over :class:`cloudevents.migration.gateway.MigrationGateway`
for callers that prefer a ``MigrationService`` name.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from cloudevents.migration.gateway import (
    CrashHook,
    EntryMode,
    EventIdentity,
    IngestResult,
    MigrationGateway,
    RecoveryReport,
    SupplementResult,
)
from cloudevents.migration.gateway import (
    MigrationGateway as MigrationService,
)
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.review import HistoricalReview
from cloudevents.migration.wire import WireMessage


def migrate_wires(
    wires: Iterable[WireMessage],
    *,
    store_path: str = ":memory:",
    legacy_path: str = ":memory:",
    **kwargs: Any,
) -> tuple[MigrationGateway, list[IngestResult]]:
    """
    One-shot convenience: open a gateway, ingest a wire iterable and return
    ``(gateway, results)``.  The caller owns the gateway lifecycle.
    """
    gateway = MigrationGateway(
        store_path,
        legacy=LegacyEntryLedger(legacy_path),
        **kwargs,
    )
    results = gateway.receive_many(wires)
    return gateway, results


__all__ = [
    "MigrationService",
    "MigrationGateway",
    "EntryMode",
    "EventIdentity",
    "IngestResult",
    "SupplementResult",
    "RecoveryReport",
    "CrashHook",
    "LegacyEntryLedger",
    "HistoricalReview",
    "migrate_wires",
]
