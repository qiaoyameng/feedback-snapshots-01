"""Domain model for crash recovery of synced business events.

The model distinguishes four points a record can reach after the sync
connection is interrupted:

* :data:`EventState.DELIVERED` - the driver obtained the record from a
  cursor batch and it reached the process read buffer.
* :data:`EventState.CONSUMED` - application logic consumed the record and
  attempted a write, but no terminal outcome is known.
* :data:`EventState.PERSISTED` - a write receipt confirmed the row is in
  the database.
* :data:`EventState.UNKNOWN` - the write receipt was lost, so the row may
  or may not be persisted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any


class EventState(Enum):
    """How far an event version has progressed through the pipeline."""

    DELIVERED = "delivered"
    CONSUMED = "consumed"
    UNKNOWN = "unknown"
    PERSISTED = "persisted"


# Ordering of the lifecycle. An unknown write sits between consumption and
# a confirmed persistence; only a later receipt can resolve it.
_STATE_ORDER = {
    EventState.DELIVERED: 1,
    EventState.CONSUMED: 2,
    EventState.UNKNOWN: 3,
    EventState.PERSISTED: 4,
}

ACK_LOST_DETAIL = "write receipt lost"


@dataclass(frozen=True)
class EventKey:
    """Identifier of one concrete event version."""

    event_id: str
    version: int

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id:
            raise ValueError("event_id must be a non-empty string")
        if self.version < 1:
            raise ValueError("version must be >= 1")


@dataclass(frozen=True)
class IncomingEvent:
    """One record observed in a cursor batch.

    :param event_id: Stable business identifier of the record.
    :param version: Monotonic version of the record, starting at 1.
    :param payload: Business fields of the record.
    :param cursor_id: Cursor the record arrived on.
    :param batch_index: Position of the cursor batch within the sync run.
    :param observed_state: Furthest lifecycle stage observed for this
        delivery. Only :data:`EventState.DELIVERED` and
        :data:`EventState.CONSUMED` are valid observations.
    """

    event_id: str
    version: int
    payload: Mapping[str, Any]
    cursor_id: int
    batch_index: int
    observed_state: EventState = EventState.DELIVERED

    def __post_init__(self) -> None:
        if self.observed_state not in (EventState.DELIVERED, EventState.CONSUMED):
            raise ValueError("observed_state must be DELIVERED or CONSUMED")
        if self.batch_index < 0 or self.cursor_id < 0:
            raise ValueError("cursor_id and batch_index must be >= 0")

    @property
    def key(self) -> EventKey:
        return EventKey(self.event_id, self.version)


@dataclass(frozen=True)
class JournalEntry:
    """One immutable lifecycle transition recorded by the journal."""

    key: EventKey
    state: EventState
    cursor_id: int
    batch_index: int
    recorded_at: datetime
    detail: str = ""


@dataclass(frozen=True)
class PersistedVersion:
    """A version the application cache knows to be durably stored."""

    event_id: str
    version: int
    payload: Mapping[str, Any]
    confirmed_at: datetime


@dataclass(frozen=True)
class RecoveryAction:
    """A proposed database operation for one event version."""

    event: IncomingEvent
    kind: str
    reason: str
    expected_version: int | None = None


@dataclass(frozen=True)
class RecoveryBranch:
    """One of the two outcomes that remain possible without a receipt."""

    key: EventKey
    name: str
    description: str
    evidence: tuple[str, ...]
    actions: tuple[RecoveryAction, ...]


@dataclass
class EventStatus:
    """Diagnostic classification of one event version."""

    event: IncomingEvent
    state: EventState
    evidence: list[str] = field(default_factory=list)
    branches: list[RecoveryBranch] = field(default_factory=list)
    stored: PersistedVersion | None = None
    verified_in_store: bool = False
    confirmed_by_cache: bool = False


class RecoveryError(Exception):
    """Base class for recovery failures."""


class DuplicateEventConflict(RecoveryError):
    """Raised when the same event version is re-sent with another payload."""

    def __init__(self, key: EventKey) -> None:
        super().__init__(f"conflicting payloads re-sent for {key.event_id} v{key.version}")
        self.key = key


class AmbiguousRecoveryError(RecoveryError):
    """Raised when recovery would write a row whose persistence is unknown."""

    def __init__(
        self, unresolved: Mapping[EventKey, tuple[RecoveryBranch, RecoveryBranch]]
    ) -> None:
        labels = ", ".join(f"{key.event_id} v{key.version}" for key in unresolved)
        super().__init__(
            f"missing write receipt for: {labels}. Choose a recovery branch before writing."
        )
        self.unresolved = dict(unresolved)


class ConflictingVersionError(RecoveryError):
    """Raised when a stored row blocks an equal-version write with new data."""


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def validate_transition(previous: EventState | None, new: EventState) -> None:
    """Reject lifecycle transitions that move an event backwards."""
    if previous is not None and _STATE_ORDER[new] < _STATE_ORDER[previous]:
        raise ValueError(f"cannot transition event from {previous.value} back to {new.value}")
