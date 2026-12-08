"""Domain model for the dual-generation metering migration.

Identity is scoped by ``(warehouse, device, item, metric)``.  The device scope
is essential: a same-named quantity (for example ``weight`` of ``rice``) on two
different scales is two different physical records and must never be merged or
compared as one.

There are three distinct ways a quantity field can appear in a request, and the
migration treats them differently on purpose:

* **present with a value** (including ``0``) -- a real measurement that writes
  the canonical mass;
* **explicit revocation** (``revoke: true`` / ``action: "revoke"`` or an
  explicit JSON ``null`` quantity) -- the current turn deliberately empties the
  real quantity, leaving a durable cleared tombstone;
* **absent field / absent sub-object** -- the request carries no measurement
  opinion (a rollback envelope that dropped the field, a metadata refresh, a
  retry of another field); the existing state is preserved and history is never
  used to fill the gap.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .quantity import plain_str

if TYPE_CHECKING:
    from decimal import Decimal


class Source(StrEnum):
    """Which API generation produced a claim."""

    V1 = "v1"  # old flat grams interface
    V2 = "v2"  # new amount + unit sub-object interface

    @property
    def interface_label(self) -> str:
        return {
            Source.V1: "old-grams-api",
            Source.V2: "new-quantity-api",
        }[self]


class CommandKind(StrEnum):
    MEASURE = "measure"
    REVOKE = "revoke"
    NOOP = "noop"
    RESOLVE = "resolve"


class EntityStatus(StrEnum):
    ABSENT = "absent"
    VALUED = "valued"
    CLEARED = "cleared"


class Outcome(StrEnum):
    CREATED = "created"
    RECONCILED = "reconciled"
    REPOPULATED = "repopulated"
    REVOKED = "revoked"
    PRESERVED = "preserved"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    RESOLVED = "resolved"


@dataclass(frozen=True)
class EntityId:
    """Stable identity of one metered record within one warehouse/device."""

    warehouse: str
    device: str
    item: str
    metric: str = "weight"

    def key(self) -> tuple[str, str, str, str]:
        return (self.warehouse, self.device, self.item, self.metric)

    def wire(self) -> dict[str, str]:
        return {
            "warehouse_id": self.warehouse,
            "device_id": self.device,
            "item_id": self.item,
            "metric": self.metric,
        }


@dataclass(frozen=True)
class IntakeCommand:
    """One normalized inbound request ready for ledger reconciliation."""

    request_id: str
    source: Source
    entity: EntityId
    kind: CommandKind
    at: str
    payload: dict[str, Any]
    quantity: dict[str, str] | None = None
    grams: str | None = None
    conflict_id: str | None = None
    choice_source: Source | None = None

    def to_journal(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "source": self.source.value,
            "kind": self.kind.value,
            "at": self.at,
            "entity": dataclasses.asdict(self.entity),
            "quantity": self.quantity,
            "grams": self.grams,
            "payload": self.payload,
            "conflict_id": self.conflict_id,
            "choice_source": self.choice_source.value if self.choice_source else None,
        }

    @classmethod
    def from_journal(cls, raw: MappingLike) -> IntakeCommand:
        entity_raw = raw["entity"]
        return cls(
            request_id=raw["request_id"],
            source=Source(raw["source"]),
            entity=EntityId(**entity_raw),
            kind=CommandKind(raw["kind"]),
            at=raw["at"],
            payload=raw.get("payload") or {},
            quantity=raw.get("quantity"),
            grams=raw.get("grams"),
            conflict_id=raw.get("conflict_id"),
            choice_source=Source(raw["choice_source"])
            if raw.get("choice_source")
            else None,
        )


#: Structural typing alias for journal rows.
MappingLike = dict[str, Any]


@dataclass
class SourceClaim:
    """The latest claim made by one interface generation for an entity."""

    source: Source
    request_id: str
    grams: Decimal
    quantity_wire: dict[str, str]
    payload: dict[str, Any]
    at: str
    seq: int
    claim_count: int = 1

    def entry(self) -> dict[str, Any]:
        return {
            "source": self.source.value,
            "interface": self.source.interface_label,
            "request_id": self.request_id,
            "grams": plain_str(self.grams),
            "quantity": self.quantity_wire,
            "at": self.at,
            "payload": self.payload,
        }


@dataclass
class ConflictRecord:
    """A non-equivalent disagreement between two sources.

    ``entries`` always names the two sources and carries both normalized gram
    values plus the original wire fragments, so a conflict can be audited
    without replaying traffic.
    """

    id: str
    entity: EntityId
    at: str
    entries: list[dict[str, Any]]
    status: str = "open"  # open | resolved
    resolution: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            **self.entity.wire(),
            "at": self.at,
            "status": self.status,
            "entries": self.entries,
            "resolution": self.resolution,
        }


@dataclass
class HistoryEvent:
    """Append-only audit event for one entity (never shared across entities)."""

    seq: int
    at: str
    entity: EntityId
    kind: str
    request_id: str
    source: Source | None
    grams: str | None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            **self.entity.wire(),
            "kind": self.kind,
            "request_id": self.request_id,
            "source": self.source.value if self.source else None,
            "grams": self.grams,
            "detail": self.detail,
        }


@dataclass
class EntityState:
    """Current projected state of one entity plus per-source provenance."""

    entity: EntityId
    status: EntityStatus = EntityStatus.ABSENT
    canonical_grams: Decimal | None = None
    canonical_source: Source | None = None
    canonical_request_id: str | None = None
    claims: dict[Source, SourceClaim] = field(default_factory=dict)
    conflict_ids: list[str] = field(default_factory=list)
    history_seqs: list[int] = field(default_factory=list)
    version: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    revoked_at: str | None = None

    def current_row(self) -> dict[str, Any]:
        return {
            **self.entity.wire(),
            "status": self.status.value,
            "canonical_grams": str(self.canonical_grams)
            if self.canonical_grams is not None
            else None,
            "canonical_source": self.canonical_source.value
            if self.canonical_source
            else None,
            "version": self.version,
            "updated_at": self.updated_at,
            "revoked_at": self.revoked_at,
            "sources": [source.value for source in self.claims],
            "conflict_ids": list(self.conflict_ids),
        }


@dataclass
class ApplyOutcome:
    """Result of applying one command to the ledger."""

    outcome: Outcome
    request_id: str
    entity: EntityId
    at: str
    canonical_grams: Decimal | None
    previous_grams: Decimal | None = None
    equivalent: bool = False
    conflict: ConflictRecord | None = None
    duplicate: bool = False
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "request_id": self.request_id,
            **self.entity.wire(),
            "at": self.at,
            "canonical_grams": plain_str(self.canonical_grams)
            if self.canonical_grams is not None
            else None,
            "previous_grams": plain_str(self.previous_grams)
            if self.previous_grams is not None
            else None,
            "equivalent": self.equivalent,
            "duplicate": self.duplicate,
            "message": self.message,
            "conflict": self.conflict.to_dict() if self.conflict else None,
        }


def json_dumps(value: Any) -> str:
    """Deterministic JSON helper used by the journal and CLI output."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
