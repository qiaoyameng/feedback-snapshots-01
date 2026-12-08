"""stepledger: an event-sourced, step-level monthly ledger on marshmallow.

The package deliberately keeps three layers separate:

* :mod:`stepledger.schemas` - real marshmallow schemas for the legacy
  activity-level file and the new step-level envelope;
* :mod:`stepledger.ledger` - the pure, deterministic fold over events;
* :mod:`stepledger.store` / :mod:`stepledger.service` - append-only
  persistence with an activity offset index and idempotent delivery.
"""

from __future__ import annotations

from .decimals import CENT, ZERO, quantize
from .ledger import LedgerError, LedgerState, fold_events
from .models import (
    LEGACY_STEP,
    ApprovalIssueEvent,
    CorrectionEvent,
    Event,
    LegacyIssueEvent,
    MoveMonthEvent,
    PublishedSnapshot,
    RefundEvent,
    ReissueEvent,
    ResignEvent,
    StepShare,
)
from .schemas import (
    ApprovalIssueSchema,
    LegacyIssueSchema,
    SnapshotSchema,
    StepShareSchema,
    dump_event,
    dump_events,
    load_event,
    load_events,
    load_legacy_record,
    load_legacy_records,
)
from .service import IngestResult, LedgerService
from .store import EventStore, StoreMetrics

__all__ = [
    "CENT",
    "LEGACY_STEP",
    "ZERO",
    "ApprovalIssueEvent",
    "ApprovalIssueSchema",
    "CorrectionEvent",
    "Event",
    "EventStore",
    "IngestResult",
    "LedgerError",
    "LedgerService",
    "LedgerState",
    "LegacyIssueEvent",
    "LegacyIssueSchema",
    "MoveMonthEvent",
    "PublishedSnapshot",
    "RefundEvent",
    "ReissueEvent",
    "ResignEvent",
    "SnapshotSchema",
    "StepShare",
    "StepShareSchema",
    "StoreMetrics",
    "dump_event",
    "dump_events",
    "fold_events",
    "load_event",
    "load_events",
    "load_legacy_record",
    "load_legacy_records",
    "quantize",
]
