"""Tools for diagnosing and recovering interrupted PyMongo sync runs.

The package separates four lifecycle states that an interrupted sync can
leave a record in:

* :data:`EventState.DELIVERED` - the driver obtained the record from a
  cursor batch and it reached the process read buffer.
* :data:`EventState.CONSUMED` - application logic consumed the record and
  attempted a write.
* :data:`EventState.UNKNOWN` - the write receipt was lost, so persistence
  cannot be confirmed without more evidence.
* :data:`EventState.PERSISTED` - a receipt or the business store proves
  the row is durably written.

Diagnostics never guess: an unknown write yields two evidence-backed
:class:`RecoveryBranch` outcomes until a receipt backfill confirms which
one happened. Recovery writes are always idempotent and version-aware.
"""

from __future__ import annotations

from pymongo.recovery.coordinator import Archive, RecoveryCoordinator, RecoveryResult
from pymongo.recovery.diagnostics import (
    BRANCH_WRITE_COMPLETED,
    BRANCH_WRITE_NOT_COMPLETED,
    RecoveryDiagnostics,
    RecoveryPlan,
    RecoveryPlanner,
    RecoveryReport,
    apply_branch,
)
from pymongo.recovery.journal import RecoveryJournal
from pymongo.recovery.model import (
    AmbiguousRecoveryError,
    ConflictingVersionError,
    DuplicateEventConflict,
    EventKey,
    EventState,
    EventStatus,
    IncomingEvent,
    JournalEntry,
    PersistedVersion,
    RecoveryAction,
    RecoveryBranch,
    RecoveryError,
)
from pymongo.recovery.store import (
    BusinessStore,
    InMemoryBusinessStore,
    MongoBusinessStore,
    PersistenceCache,
    WriteOutcome,
)

__all__ = [
    "BRANCH_WRITE_COMPLETED",
    "BRANCH_WRITE_NOT_COMPLETED",
    "AmbiguousRecoveryError",
    "Archive",
    "BusinessStore",
    "ConflictingVersionError",
    "DuplicateEventConflict",
    "EventKey",
    "EventState",
    "EventStatus",
    "InMemoryBusinessStore",
    "IncomingEvent",
    "JournalEntry",
    "MongoBusinessStore",
    "PersistedVersion",
    "PersistenceCache",
    "RecoveryAction",
    "RecoveryBranch",
    "RecoveryCoordinator",
    "RecoveryDiagnostics",
    "RecoveryError",
    "RecoveryJournal",
    "RecoveryPlan",
    "RecoveryPlanner",
    "RecoveryReport",
    "RecoveryResult",
    "WriteOutcome",
    "apply_branch",
]
