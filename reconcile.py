"""Convenience top-level entry module for the reconciliation toolkit.

The canonical implementation lives in the :mod:`reconciliation` package; this
module re-exports its public API so callers using ``import reconcile`` or
``from reconcile import Reconciler`` work exactly like the package API.
"""

from __future__ import annotations

from reconciliation import (  # noqa: F401
    CoverageVoucher,
    CountedItem,
    DateWindow,
    ExcludedItem,
    IdempotencyLedger,
    InMemoryMessageStore,
    IncomingItem,
    LegacyAdjustment,
    LineResult,
    OverlapResult,
    OverlapRow,
    PaperEdition,
    PrintedBatch,
    Provenance,
    ReconcileEngine,
    Reconciler,
    Reconciliation,
    ReconciliationReport,
    ReconciliationService,
    ReportStatus,
    ReportVersion,
    SQLiteMessageStore,
    VersionRepository,
    build_canonical_scenario,
    build_daily_world,
    build_monthly_world,
    main,
    parse_date,
    seed_message_library,
)

__all__ = [
    "CoverageVoucher",
    "CountedItem",
    "DateWindow",
    "ExcludedItem",
    "IdempotencyLedger",
    "InMemoryMessageStore",
    "IncomingItem",
    "LegacyAdjustment",
    "LineResult",
    "OverlapResult",
    "OverlapRow",
    "PaperEdition",
    "PrintedBatch",
    "Provenance",
    "ReconcileEngine",
    "Reconciler",
    "Reconciliation",
    "ReconciliationReport",
    "ReconciliationService",
    "ReportStatus",
    "ReportVersion",
    "SQLiteMessageStore",
    "VersionRepository",
    "build_canonical_scenario",
    "build_daily_world",
    "build_monthly_world",
    "main",
    "parse_date",
    "seed_message_library",
]

if __name__ == "__main__":
    raise SystemExit(main())
