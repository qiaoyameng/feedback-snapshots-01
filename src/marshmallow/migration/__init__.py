"""Compatibility migration layer for the v1 grams / v2 quantity metering APIs.

Public entry points:

* :class:`Quantity` and unit helpers -- exact Decimal unit normalization;
* :class:`CompatibilityGateway` -- handles both wire generations, old reports,
  new ledgers, reconciliation and rollback export;
* :class:`ReconciliationLedger` -- event-sourced, journal-persisted store with
  equivalence merging, conflict records and explicit revocation tombstones;
* :class:`BackfillRunner` / :class:`SqliteOldSource` -- streaming migration with
  memory-bounded cursor retries;
* :func:`run_acceptance` -- executable end-to-end verification of every clause.

The design is documented in ``docs/migration_compat.rst`` and verified by
``tests/test_migration_compat.py`` and ``examples/migration_acceptance.py``.
"""

from __future__ import annotations

from .acceptance import AcceptanceReport, Check, run_acceptance
from .backfill import (
    BackfillRunner,
    Batch,
    BatchCursor,
    LedgerBackfillSink,
    ListOldSource,
    MigrationReport,
    OldRecord,
    SqliteOldSource,
    TransientBatchError,
)
from .gateway import (
    CompatibilityGateway,
    LegacyOldEndpoint,
    MigrationCohort,
    ReconciliationReport,
)
from .ledger import ReconciliationLedger
from .model import (
    ApplyOutcome,
    CommandKind,
    ConflictRecord,
    EntityId,
    EntityState,
    EntityStatus,
    HistoryEvent,
    IntakeCommand,
    Outcome,
    Source,
)
from .perf import (
    LatencyReport,
    MemoryReport,
    measure_old_request_overhead,
    measure_retry_memory,
)
from .quantity import (
    MIB,
    OLD_REQUEST_P95_OVERHEAD_LIMIT,
    RETRY_EXTRA_PEAK_LIMIT_BYTES,
    Quantity,
    QuantityError,
    Unit,
    clean_decimal,
    coerce_decimal,
    grams_as_native,
    grams_quantity,
    parse_unit,
    plain_str,
    quantity_from_wire,
)
from .wire import (
    ConflictOutSchema,
    NewLedgerRowSchema,
    NewRequestSchema,
    OldReportRowSchema,
    OldRequestSchema,
    QuantityOutSchema,
    QuantityWireSchema,
    detect_version,
)

__all__ = [
    "MIB",
    "OLD_REQUEST_P95_OVERHEAD_LIMIT",
    "RETRY_EXTRA_PEAK_LIMIT_BYTES",
    "AcceptanceReport",
    "ApplyOutcome",
    "BackfillRunner",
    "Batch",
    "BatchCursor",
    "Check",
    "CommandKind",
    "CompatibilityGateway",
    "ConflictOutSchema",
    "ConflictRecord",
    "EntityId",
    "EntityState",
    "EntityStatus",
    "HistoryEvent",
    "IntakeCommand",
    "LatencyReport",
    "LedgerBackfillSink",
    "LegacyOldEndpoint",
    "ListOldSource",
    "MemoryReport",
    "MigrationCohort",
    "MigrationReport",
    "NewLedgerRowSchema",
    "NewRequestSchema",
    "OldRecord",
    "OldReportRowSchema",
    "OldRequestSchema",
    "Outcome",
    "Quantity",
    "QuantityError",
    "QuantityOutSchema",
    "QuantityWireSchema",
    "ReconciliationLedger",
    "ReconciliationReport",
    "Source",
    "SqliteOldSource",
    "TransientBatchError",
    "Unit",
    "clean_decimal",
    "coerce_decimal",
    "detect_version",
    "grams_as_native",
    "grams_quantity",
    "measure_old_request_overhead",
    "measure_retry_memory",
    "parse_unit",
    "plain_str",
    "quantity_from_wire",
    "run_acceptance",
]
