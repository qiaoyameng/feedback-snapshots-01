"""Paper-slip / message reconciliation toolkit (GSB1109-PERSONAL-63113).

A spec-faithful implementation of versioned reconciliation between printed
paper slips (纸单版次), incoming messages/confirmations (来件/确收) and
coverage vouchers (覆盖凭证).  It provides:

* a deterministic rule engine with duplicate deduplication, late-revision
  supersession, scope handling and discrepancy conflict detection;
* a window-pushed message store (in-memory and SQLite) that never bulk-reads
  out-of-window history;
* a file-backed version repository with staged saves, atomic commits and
  interruption recovery with idempotent replay;
* a canonical scenario builder and command line interface.

Run the end-to-end acceptance scenario with::

    python -m reconciliation demo --output reconciliation_output
"""

from __future__ import annotations

from .engine import Reconciler, ReconciliationService, adjudicate
from .ledger import IdempotencyLedger
from .model import (
    CoverageVoucher,
    CountedItem,
    ExcludedItem,
    IncomingItem,
    LegacyAdjustment,
    LineResult,
    OverlapResult,
    OverlapRow,
    PaperEdition,
    PrintedBatch,
    Provenance,
    ReportStatus,
    ReportVersion,
    STATUS_ZH,
)
from .repository import RecoveryResult, VersionRepository, VersionSummary
from .scenario import (
    ScenarioResult,
    build_canonical_scenario,
    build_daily_world,
    build_monthly_world,
)
from .stores import InMemoryMessageStore, MessageStore, SQLiteMessageStore, seed_message_library
from .windows import DateWindow, parse_date

# Natural-language aliases used by callers/tests that prefer the report name.
ReconciliationReport = ReportVersion
Reconciliation = ReconciliationService
ReconcileEngine = Reconciler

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
    "MessageStore",
    "OverlapResult",
    "OverlapRow",
    "PaperEdition",
    "PrintedBatch",
    "Provenance",
    "RecoveryResult",
    "ReconcileEngine",
    "Reconciler",
    "Reconciliation",
    "ReconciliationReport",
    "ReconciliationService",
    "ReportStatus",
    "ReportVersion",
    "ScenarioResult",
    "SQLiteMessageStore",
    "STATUS_ZH",
    "VersionRepository",
    "VersionSummary",
    "adjudicate",
    "build_canonical_scenario",
    "build_daily_world",
    "build_monthly_world",
    "main",
    "parse_date",
    "seed_message_library",
]


def main(argv: list[str] | None = None) -> int:
    from .cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
