"""Core immutable domain models for measurement batches."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Optional

from .signing import SigningInfo, SourceProvenance
from .units import ConversionBinding, canonical_json, normalize_unit


class EntryStatus(str, Enum):
    """Lifecycle state of a ledger entry."""

    PUBLISHED = "published"
    WAREHOUSED = "warehoused"
    PENDING_REVIEW = "pending_review"
    REOPENED = "reopened"

    @classmethod
    def normalize(cls, value: str | EntryStatus) -> EntryStatus:
        if isinstance(value, EntryStatus):
            return value
        text = str(value).strip()
        mapping = {
            "published": cls.PUBLISHED,
            "已发布": cls.PUBLISHED,
            "旧条目": cls.PUBLISHED,
            "warehoused": cls.WAREHOUSED,
            "accepted": cls.WAREHOUSED,
            "stored": cls.WAREHOUSED,
            "入仓": cls.WAREHOUSED,
            "已入仓": cls.WAREHOUSED,
            "current": cls.WAREHOUSED,
            "pending_review": cls.PENDING_REVIEW,
            "pending": cls.PENDING_REVIEW,
            "quarantine": cls.PENDING_REVIEW,
            "待核": cls.PENDING_REVIEW,
            "待核验": cls.PENDING_REVIEW,
            "待验证": cls.PENDING_REVIEW,
            "reopened": cls.REOPENED,
            "重开": cls.REOPENED,
            "已重开": cls.REOPENED,
            "归档重开": cls.REOPENED,
        }
        key = text.lower().replace(" ", "_")
        if key in mapping:
            return mapping[key]
        if text in mapping:
            return mapping[text]
        raise ValueError(f"Unknown entry status: {value!r}")


STATUS_LABELS_ZH: dict[EntryStatus, str] = {
    EntryStatus.PUBLISHED: "已发布",
    EntryStatus.WAREHOUSED: "已入仓",
    EntryStatus.PENDING_REVIEW: "待核",
    EntryStatus.REOPENED: "归档重开",
}


PENDING_MISSING_SOURCE = "missing_source"
PENDING_UNKNOWN_INCOMING = "unknown_incoming_type"
PENDING_INVALID_SOURCE = "unverified_source"


@dataclass(frozen=True)
class MeasurementDocument:
    """An original incoming document (原件).

    The raw fields are the authoritative original declaration and are never
    mutated after ingestion.  ``document_id`` is the stable identity used for
    idempotent redelivery; when absent a content fingerprint is used.
    """

    device_id: str
    shape: str
    value: int | float
    unit: Optional[str] = None
    report: Any = None
    document_id: Optional[str] = None
    batch_id: Optional[str] = None
    version: str = "original"
    received_at: Optional[str] = None
    source: Optional[SourceProvenance] = None
    kind: str = "measurement"

    def identity_key(self) -> str:
        if self.document_id:
            return f"doc-id:{self.document_id}"
        return f"doc-hash:{self.content_fingerprint()}"

    def content_fingerprint(self) -> str:
        payload = {
            "kind": self.kind,
            "device_id": self.device_id,
            "shape": self.shape,
            "value": self.value,
            "unit": normalize_unit(self.unit) if self.unit is not None else None,
            "report": self.report,
            "version": self.version,
            "source": self.source.to_dict() if self.source is not None else None,
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def raw_triple(self) -> tuple[str, int | float, Optional[str]]:
        return (self.device_id, self.value, self.unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "shape": self.shape,
            "value": self.value,
            "unit": self.unit,
            "report": self.report,
            "document_id": self.document_id,
            "batch_id": self.batch_id,
            "version": self.version,
            "received_at": self.received_at,
            "source": self.source.to_dict() if self.source is not None else None,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: MappingLike) -> MeasurementDocument:
        source = data.get("source")
        return cls(
            device_id=data["device_id"],
            shape=data["shape"],
            value=data["value"],
            unit=data.get("unit"),
            report=data.get("report"),
            document_id=data.get("document_id"),
            batch_id=data.get("batch_id"),
            version=data.get("version", "original"),
            received_at=data.get("received_at"),
            source=SourceProvenance.from_dict(source) if source else None,
            kind=data.get("kind", "measurement"),
        )


# Type alias kept loose so from_dict accepts mappings without importing typing.Mapping at runtime pain.
MappingLike = Any


@dataclass(frozen=True)
class BatchEntry:
    """A ledger row derived from an original document.

    Raw fields (``device_id``, ``raw_value``, ``raw_unit``, ``report``) are
    preserved for the whole lifetime.  Workflow transitions produce a new
    instance via :meth:`evolve`; the ledger owns the current revision.
    """

    entry_id: str
    document_key: str
    device_id: str
    shape: str
    raw_value: int | float
    report: Any
    status: EntryStatus
    created_at: str
    updated_at: str
    document_id: Optional[str] = None
    batch_id: Optional[str] = None
    raw_unit: Optional[str] = None
    declared_unit: Optional[str] = None
    document_version: str = "original"
    source: Optional[SourceProvenance] = None
    conversion: Optional[ConversionBinding] = None
    finished_value: Optional[int | float] = None
    finished_unit: Optional[str] = None
    reason: Optional[str] = None
    reason_detail: Optional[str] = None
    archive_source: Optional[str] = None
    revision: int = 1

    @property
    def is_pending(self) -> bool:
        return self.status is EntryStatus.PENDING_REVIEW

    @property
    def is_warehoused(self) -> bool:
        return self.status in (
            EntryStatus.WAREHOUSED,
            EntryStatus.PUBLISHED,
            EntryStatus.REOPENED,
        )

    @property
    def status_zh(self) -> str:
        return STATUS_LABELS_ZH[self.status]

    # Read-friendly aliases for the original declaration fields.
    @property
    def value(self) -> int | float:
        return self.raw_value

    @property
    def quantity(self) -> int | float:
        return self.raw_value

    @property
    def unit(self) -> Optional[str]:
        return self.raw_unit

    @property
    def original_value(self) -> int | float:
        return self.raw_value

    @property
    def original_unit(self) -> Optional[str]:
        return self.raw_unit

    @property
    def original_report(self) -> Any:
        return self.report

    def evolve(self, **changes: Any) -> BatchEntry:
        changes.setdefault("revision", self.revision + 1)
        return replace(self, **changes)

    def raw_triple(self) -> tuple[str, int | float, Optional[str]]:
        return (self.device_id, self.raw_value, self.raw_unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "document_key": self.document_key,
            "document_id": self.document_id,
            "batch_id": self.batch_id,
            "device_id": self.device_id,
            "shape": self.shape,
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "declared_unit": self.declared_unit,
            "report": self.report,
            "document_version": self.document_version,
            "status": self.status.value,
            "status_zh": self.status_zh,
            "source": self.source.to_dict() if self.source is not None else None,
            "conversion": self.conversion.to_dict()
            if self.conversion is not None
            else None,
            "finished_value": self.finished_value,
            "finished_unit": self.finished_unit,
            "reason": self.reason,
            "reason_detail": self.reason_detail,
            "archive_source": self.archive_source,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: MappingLike) -> BatchEntry:
        source = data.get("source")
        conversion = data.get("conversion")
        return cls(
            entry_id=data["entry_id"],
            document_key=data["document_key"],
            document_id=data.get("document_id"),
            batch_id=data.get("batch_id"),
            device_id=data["device_id"],
            shape=data["shape"],
            raw_value=data["raw_value"],
            raw_unit=data.get("raw_unit"),
            declared_unit=data.get("declared_unit"),
            report=data.get("report"),
            document_version=data.get("document_version", "original"),
            status=EntryStatus.normalize(data["status"]),
            source=SourceProvenance.from_dict(source) if source else None,
            conversion=ConversionBinding.from_dict(conversion) if conversion else None,
            finished_value=data.get("finished_value"),
            finished_unit=data.get("finished_unit"),
            reason=data.get("reason"),
            reason_detail=data.get("reason_detail"),
            archive_source=data.get("archive_source"),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            revision=int(data.get("revision", 1)),
        )


@dataclass(frozen=True)
class FinishedOutput:
    """A finished piece produced from an entry, with full conversion lineage."""

    output_id: str
    entry_id: str
    document_key: str
    device_id: str
    shape: str
    raw_value: int | float
    raw_unit: Optional[str]
    finished_value: int | float
    finished_unit: str
    original_version: str
    issued_at: str
    conversion: Optional[ConversionBinding] = None
    signing: Optional[SigningInfo] = None
    batch_id: Optional[str] = None
    document_id: Optional[str] = None

    @property
    def conversion_description(self) -> Optional[str]:
        return self.conversion.description if self.conversion is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_id": self.output_id,
            "entry_id": self.entry_id,
            "document_key": self.document_key,
            "document_id": self.document_id,
            "batch_id": self.batch_id,
            "device_id": self.device_id,
            "shape": self.shape,
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "finished_value": self.finished_value,
            "finished_unit": self.finished_unit,
            "original_version": self.original_version,
            "issued_at": self.issued_at,
            "conversion": self.conversion.to_dict() if self.conversion else None,
            "signing": self.signing.to_dict() if self.signing else None,
            "conversion_description": self.conversion_description,
        }

    @classmethod
    def from_dict(cls, data: MappingLike) -> FinishedOutput:
        conversion = data.get("conversion")
        signing = data.get("signing")
        return cls(
            output_id=data["output_id"],
            entry_id=data["entry_id"],
            document_key=data["document_key"],
            document_id=data.get("document_id"),
            batch_id=data.get("batch_id"),
            device_id=data["device_id"],
            shape=data["shape"],
            raw_value=data["raw_value"],
            raw_unit=data.get("raw_unit"),
            finished_value=data["finished_value"],
            finished_unit=data["finished_unit"],
            original_version=data.get("original_version", "original"),
            issued_at=data["issued_at"],
            conversion=ConversionBinding.from_dict(conversion) if conversion else None,
            signing=SigningInfo.from_dict(signing) if signing else None,
        )


@dataclass(frozen=True)
class AuditEvent:
    """One append-only audit trail entry."""

    sequence: int
    kind: str
    at: str
    entity_type: str
    entity_id: str
    batch_id: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "kind": self.kind,
            "at": self.at,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "batch_id": self.batch_id,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: MappingLike) -> AuditEvent:
        return cls(
            sequence=int(data["sequence"]),
            kind=data["kind"],
            at=data["at"],
            entity_type=data["entity_type"],
            entity_id=data["entity_id"],
            batch_id=data.get("batch_id"),
            detail=data.get("detail", {}),
        )


@dataclass(frozen=True)
class ReplayOutcome:
    document_key: str
    entry_id: str
    status: EntryStatus
    action: str
    duplicate: bool
    device_id: str
    raw_value: int | float
    raw_unit: Optional[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_key": self.document_key,
            "entry_id": self.entry_id,
            "status": self.status.value,
            "status_zh": self.status_zh,
            "action": self.action,
            "duplicate": self.duplicate,
            "device_id": self.device_id,
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
        }

    @property
    def status_zh(self) -> str:
        return STATUS_LABELS_ZH[self.status]


@dataclass(frozen=True)
class ReplayReport:
    batch_id: Optional[str]
    started_at: str
    finished_at: str
    outcomes: tuple[ReplayOutcome, ...]

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def duplicates(self) -> tuple[ReplayOutcome, ...]:
        return tuple(item for item in self.outcomes if item.duplicate)

    @property
    def pending(self) -> tuple[ReplayOutcome, ...]:
        return tuple(
            item for item in self.outcomes if item.status is EntryStatus.PENDING_REVIEW
        )

    @property
    def warehoused(self) -> tuple[ReplayOutcome, ...]:
        return tuple(
            item
            for item in self.outcomes
            if item.status
            in (EntryStatus.WAREHOUSED, EntryStatus.PUBLISHED, EntryStatus.REOPENED)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total": self.total,
            "outcomes": [item.to_dict() for item in self.outcomes],
        }


@dataclass(frozen=True)
class LineageReport:
    """Full queryable lineage for one entry."""

    entry: BatchEntry
    document: Optional[MeasurementDocument]
    outputs: tuple[FinishedOutput, ...]
    events: tuple[AuditEvent, ...]
    definition: Optional[Any] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry.to_dict(),
            "document": self.document.to_dict() if self.document else None,
            "outputs": [output.to_dict() for output in self.outputs],
            "events": [event.to_dict() for event in self.events],
            "definition": self.definition.to_dict()
            if self.definition is not None
            else None,
        }
