"""Domain model for paper slips, incoming messages, coverage vouchers and reports.

The vocabulary mirrors the reconciliation scenario:

* :class:`PaperEdition` -- an immutable edition (版次) of a printed paper slip.
* :class:`IncomingItem` -- a received message / confirmation (来件 / 确收).
* :class:`CoverageVoucher` -- coverage evidence (覆盖凭证) scoped to one slip.
* :class:`LineResult` -- the adjudicated result for one scope (a day or a slip).
* :class:`ReportVersion` -- an independently openable, versioned report (版次).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

from .windows import DateWindow, parse_date


class ReportStatus(str, Enum):
    """Adjudication state of a reconciliation line."""

    CONFIRMED = "confirmed"
    PENDING_SUPPLEMENT = "pending_supplement"
    SCOPE_PENDING = "scope_pending"
    DISCREPANCY_CONFLICT = "discrepancy_conflict"

    @property
    def zh(self) -> str:
        return STATUS_ZH[self]


STATUS_ZH: dict[ReportStatus, str] = {
    ReportStatus.CONFIRMED: "对账确认",
    ReportStatus.PENDING_SUPPLEMENT: "待补",
    ReportStatus.SCOPE_PENDING: "范围待核",
    ReportStatus.DISCREPANCY_CONFLICT: "差额冲突",
}


def _date_to_iso(value: date | str | None) -> str | None:
    if value is None:
        return None
    return parse_date(value).isoformat()


@dataclass(frozen=True)
class PrintedBatch:
    """A batch of tickets printed on a paper slip (e.g. the 18th shared batch)."""

    batch_key: str
    day: date
    quantity: int
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_key": self.batch_key,
            "day": self.day.isoformat(),
            "quantity": self.quantity,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrintedBatch:
        return cls(
            batch_key=data["batch_key"],
            day=parse_date(data["day"]),
            quantity=int(data["quantity"]),
            label=data.get("label", ""),
        )


@dataclass(frozen=True)
class PaperEdition:
    """One immutable edition of a paper slip, including its coverage window."""

    slip_id: str
    slip_name: str
    edition_id: str
    window: DateWindow
    printed_total: int
    official: bool = True
    replaces: str | None = None
    note: str = ""
    batches: tuple[PrintedBatch, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "slip_id": self.slip_id,
            "slip_name": self.slip_name,
            "edition_id": self.edition_id,
            "window": self.window.to_dict(),
            "printed_total": self.printed_total,
            "official": self.official,
            "replaces": self.replaces,
            "note": self.note,
            "batches": [batch.to_dict() for batch in self.batches],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PaperEdition:
        return cls(
            slip_id=data["slip_id"],
            slip_name=data.get("slip_name", data["slip_id"]),
            edition_id=data["edition_id"],
            window=DateWindow.from_dict(data["window"]),
            printed_total=int(data["printed_total"]),
            official=bool(data.get("official", True)),
            replaces=data.get("replaces"),
            note=data.get("note", ""),
            batches=tuple(PrintedBatch.from_dict(item) for item in data.get("batches", ())),
        )


@dataclass(frozen=True)
class IncomingItem:
    """A raw incoming message or a valid receipt confirmation."""

    item_id: str
    business_key: str
    day: date
    quantity: int
    confirmation_id: str | None = None
    event_seq: int = 0
    revision: int = 0
    record_key: str | None = None
    valid: bool = True
    kind: str = "message"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "business_key": self.business_key,
            "day": self.day.isoformat(),
            "quantity": self.quantity,
            "confirmation_id": self.confirmation_id,
            "event_seq": self.event_seq,
            "revision": self.revision,
            "record_key": self.record_key,
            "valid": self.valid,
            "kind": self.kind,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IncomingItem:
        return cls(
            item_id=data["item_id"],
            business_key=data["business_key"],
            day=parse_date(data["day"]),
            quantity=int(data["quantity"]),
            confirmation_id=data.get("confirmation_id"),
            event_seq=int(data.get("event_seq", 0)),
            revision=int(data.get("revision", 0)),
            record_key=data.get("record_key"),
            valid=bool(data.get("valid", True)),
            kind=data.get("kind", "message"),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class CoverageVoucher:
    """Coverage evidence attached to exactly one paper slip edition scope."""

    voucher_id: str
    slip_id: str
    day: date
    record_key: str
    quantity: int
    revision: int = 0
    revision_of: str | None = None
    event_seq: int = 0
    covers_batch: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "slip_id": self.slip_id,
            "day": self.day.isoformat(),
            "record_key": self.record_key,
            "quantity": self.quantity,
            "revision": self.revision,
            "revision_of": self.revision_of,
            "event_seq": self.event_seq,
            "covers_batch": self.covers_batch,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageVoucher:
        return cls(
            voucher_id=data["voucher_id"],
            slip_id=data["slip_id"],
            day=parse_date(data["day"]),
            record_key=data["record_key"],
            quantity=int(data["quantity"]),
            revision=int(data.get("revision", 0)),
            revision_of=data.get("revision_of"),
            event_seq=int(data.get("event_seq", 0)),
            covers_batch=data.get("covers_batch"),
            note=data.get("note", ""),
        )


@dataclass(frozen=True)
class CountedItem:
    """A canonical evidence item that contributes to an actual total."""

    key: str
    quantity: int
    source_ids: tuple[str, ...]
    day: date | None = None
    revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "quantity": self.quantity,
            "source_ids": list(self.source_ids),
            "day": _date_to_iso(self.day),
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CountedItem:
        return cls(
            key=data["key"],
            quantity=int(data["quantity"]),
            source_ids=tuple(data.get("source_ids", ())),
            day=parse_date(data["day"]) if data.get("day") else None,
            revision=int(data.get("revision", 0)),
        )


@dataclass(frozen=True)
class ExcludedItem:
    """An input that was deliberately not counted (duplicate / superseded / out of scope)."""

    key: str
    source_id: str
    quantity: int
    reason: str
    kept_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source_id": self.source_id,
            "quantity": self.quantity,
            "reason": self.reason,
            "kept_id": self.kept_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExcludedItem:
        return cls(
            key=data["key"],
            source_id=data["source_id"],
            quantity=int(data["quantity"]),
            reason=data["reason"],
            kept_id=data.get("kept_id"),
        )


@dataclass(frozen=True)
class LineResult:
    """Adjudicated totals and status for one reconciliation scope."""

    scope: str
    scope_label: str
    status: ReportStatus
    actual: int
    scope_confirmed: bool
    coverage_complete: bool
    paper_edition_id: str | None = None
    paper_total: int | None = None
    pending: int | None = None
    arithmetic_gap: int | None = None
    conflict_delta: int | None = None
    counted: tuple[CountedItem, ...] = ()
    excluded: tuple[ExcludedItem, ...] = ()
    uncovered_keys: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def status_zh(self) -> str:
        return self.status.zh

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "scope_label": self.scope_label,
            "status": self.status.value,
            "status_zh": self.status.zh,
            "paper_edition_id": self.paper_edition_id,
            "paper_total": self.paper_total,
            "actual": self.actual,
            "pending": self.pending,
            "arithmetic_gap": self.arithmetic_gap,
            "conflict_delta": self.conflict_delta,
            "scope_confirmed": self.scope_confirmed,
            "coverage_complete": self.coverage_complete,
            "counted": [item.to_dict() for item in self.counted],
            "excluded": [item.to_dict() for item in self.excluded],
            "uncovered_keys": list(self.uncovered_keys),
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LineResult:
        return cls(
            scope=data["scope"],
            scope_label=data.get("scope_label", data["scope"]),
            status=ReportStatus(data["status"]),
            actual=int(data["actual"]),
            scope_confirmed=bool(data.get("scope_confirmed", True)),
            coverage_complete=bool(data.get("coverage_complete", True)),
            paper_edition_id=data.get("paper_edition_id"),
            paper_total=data.get("paper_total"),
            pending=data.get("pending"),
            arithmetic_gap=data.get("arithmetic_gap"),
            conflict_delta=data.get("conflict_delta"),
            counted=tuple(CountedItem.from_dict(item) for item in data.get("counted", ())),
            excluded=tuple(ExcludedItem.from_dict(item) for item in data.get("excluded", ())),
            uncovered_keys=tuple(data.get("uncovered_keys", ())),
            reasons=tuple(data.get("reasons", ())),
        )


@dataclass(frozen=True)
class Provenance:
    """Audit trail recording exactly which edition and evidence a report used."""

    paper_edition_ids: tuple[str, ...] = ()
    incoming_ids: tuple[str, ...] = ()
    confirmation_ids: tuple[str, ...] = ()
    voucher_ids: tuple[str, ...] = ()
    record_keys: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()
    window_start: str | None = None
    window_end: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_edition_ids": list(self.paper_edition_ids),
            "incoming_ids": list(self.incoming_ids),
            "confirmation_ids": list(self.confirmation_ids),
            "voucher_ids": list(self.voucher_ids),
            "record_keys": list(self.record_keys),
            "event_ids": list(self.event_ids),
            "window_start": self.window_start,
            "window_end": self.window_end,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Provenance:
        return cls(
            paper_edition_ids=tuple(data.get("paper_edition_ids", ())),
            incoming_ids=tuple(data.get("incoming_ids", ())),
            confirmation_ids=tuple(data.get("confirmation_ids", ())),
            voucher_ids=tuple(data.get("voucher_ids", ())),
            record_keys=tuple(data.get("record_keys", ())),
            event_ids=tuple(data.get("event_ids", ())),
            window_start=data.get("window_start"),
            window_end=data.get("window_end"),
        )


@dataclass(frozen=True)
class LegacyAdjustment:
    """A historical adjustment line, such as the old reconciliation's fake order."""

    adjustment_id: str
    description: str
    quantity: int
    fabricated: bool
    target_scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "adjustment_id": self.adjustment_id,
            "description": self.description,
            "quantity": self.quantity,
            "fabricated": self.fabricated,
            "target_scope": self.target_scope,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LegacyAdjustment:
        return cls(
            adjustment_id=data["adjustment_id"],
            description=data["description"],
            quantity=int(data["quantity"]),
            fabricated=bool(data.get("fabricated", False)),
            target_scope=data.get("target_scope", ""),
        )


@dataclass(frozen=True)
class OverlapRow:
    """Coverage status of one shared batch inside the two-slip intersection."""

    batch_key: str
    day: date
    quantity: int
    coverage: dict[str, str]
    confirmed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_key": self.batch_key,
            "day": self.day.isoformat(),
            "quantity": self.quantity,
            "coverage": dict(self.coverage),
            "confirmed": self.confirmed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OverlapRow:
        return cls(
            batch_key=data["batch_key"],
            day=parse_date(data["day"]),
            quantity=int(data["quantity"]),
            coverage=dict(data.get("coverage", {})),
            confirmed=bool(data.get("confirmed", False)),
        )


@dataclass(frozen=True)
class OverlapResult:
    """Result of comparing the overlapping windows of two paper slips."""

    slip_ids: tuple[str, str]
    window: DateWindow
    rows: tuple[OverlapRow, ...]
    confirmed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "slip_ids": list(self.slip_ids),
            "window": self.window.to_dict(),
            "rows": [row.to_dict() for row in self.rows],
            "confirmed": self.confirmed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OverlapResult:
        return cls(
            slip_ids=tuple(data["slip_ids"]),
            window=DateWindow.from_dict(data["window"]),
            rows=tuple(OverlapRow.from_dict(row) for row in data.get("rows", ())),
            confirmed=bool(data.get("confirmed", False)),
        )


@dataclass(frozen=True)
class ReportVersion:
    """A complete, immutable, independently openable reconciliation report edition."""

    version_id: str
    title: str
    kind: str
    created_at: str
    lines: tuple[LineResult, ...] = ()
    paper_editions: tuple[PaperEdition, ...] = ()
    provenance: Provenance | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    adjustments: tuple[LegacyAdjustment, ...] = ()
    overlap: OverlapResult | None = None
    tags: tuple[str, ...] = ()
    parent_version_id: str | None = None

    def canonical_json(self) -> str:
        return json.dumps(self.content_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def content_payload(self) -> dict[str, Any]:
        """Serialised report without the derived ``content_hash`` field."""
        return {
            "version_id": self.version_id,
            "title": self.title,
            "kind": self.kind,
            "created_at": self.created_at,
            "lines": [line.to_dict() for line in self.lines],
            "paper_editions": [edition.to_dict() for edition in self.paper_editions],
            "provenance": self.provenance.to_dict() if self.provenance else None,
            "summary": dict(self.summary),
            "adjustments": [item.to_dict() for item in self.adjustments],
            "overlap": self.overlap.to_dict() if self.overlap else None,
            "tags": list(self.tags),
            "parent_version_id": self.parent_version_id,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.content_payload()
        payload["content_hash"] = self.content_hash()
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReportVersion:
        return cls(
            version_id=data["version_id"],
            title=data.get("title", data["version_id"]),
            kind=data.get("kind", "report"),
            created_at=data.get("created_at", ""),
            lines=tuple(LineResult.from_dict(item) for item in data.get("lines", ())),
            paper_editions=tuple(
                PaperEdition.from_dict(item) for item in data.get("paper_editions", ())
            ),
            provenance=Provenance.from_dict(data["provenance"]) if data.get("provenance") else None,
            summary=dict(data.get("summary", {})),
            adjustments=tuple(
                LegacyAdjustment.from_dict(item) for item in data.get("adjustments", ())
            ),
            overlap=OverlapResult.from_dict(data["overlap"]) if data.get("overlap") else None,
            tags=tuple(data.get("tags", ())),
            parent_version_id=data.get("parent_version_id"),
        )
