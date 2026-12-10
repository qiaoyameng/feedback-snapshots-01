"""Domain objects for the claims migration and ledger workflow.

Every booked detail carries its full provenance chain: the incoming file,
the source worksheet, the original amount cell and the detail row/cells it
was read from.  Those references survive sorting, re-collection and report
rendering so the rounding remainder can always be traced back to the source
position that received it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional


STATUS_CONFIRMED = "confirmed"
STATUS_PUBLISHED = "published"
STATUS_SUSPENDED = "suspended"
STATUS_PENDING = "pending_confirmation"

POSTING_ACTIVE = "active"
POSTING_SUSPENDED = "suspended"
POSTING_SUPERSEDED = "superseded"


@dataclass(frozen=True)
class CellRef:
    """Coordinates of a cell inside a source workbook."""

    file_name: str
    sheet: str
    coordinate: str
    row: int
    column: int

    @property
    def source_ref(self) -> str:
        return f"{self.file_name}!{self.sheet}!{self.coordinate}"

    @property
    def sheet_ref(self) -> str:
        return f"{self.sheet}!{self.coordinate}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file_name,
            "sheet": self.sheet,
            "cell": self.coordinate,
            "row": self.row,
            "column": self.column,
            "reference": self.source_ref,
        }


@dataclass(frozen=True)
class DetailSpec:
    """One weighted detail line in a source group."""

    group_id: str
    line_no: str
    item: str
    weight: Decimal
    source_seq: int
    row: int
    line_no_cell: Optional[CellRef] = None
    item_cell: Optional[CellRef] = None
    weight_cell: Optional[CellRef] = None
    amount_cell: Optional[CellRef] = None

    @property
    def position_ref(self) -> str:
        if self.item_cell is not None:
            return self.item_cell.sheet_ref
        return f"row {self.row}"


@dataclass
class GroupSource:
    """A source amount (the original amount cell) plus its weighted details."""

    group_id: str
    period: str
    file_name: str
    sheet: str
    anchor: CellRef
    amount_cents: Optional[int]
    details: list[DetailSpec] = field(default_factory=list)
    source_seq: int = 0
    note: str = ""

    @property
    def weights(self) -> list[Decimal]:
        return [detail.weight for detail in self.details]

    @property
    def is_missing_amount(self) -> bool:
        return self.amount_cents is None


@dataclass(frozen=True)
class PendingAmount:
    """An original amount cell that is empty and must stay pending."""

    period: str
    file_name: str
    sheet: str
    cell: str
    row: int
    line_no: str
    item: str
    reason: str
    source_ref: str

    def to_row(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "source_file": self.file_name,
            "source_sheet": self.sheet,
            "cell": self.cell,
            "row": self.row,
            "line_no": self.line_no,
            "item": self.item,
            "original_amount_yuan": "",
            "status": "待确认",
            "reason": self.reason,
            "source_reference": self.source_ref,
        }


@dataclass(frozen=True)
class Posting:
    """One booked detail amount with complete source provenance."""

    group_id: str
    period: str
    line_no: str
    item: str
    amount_cents: int
    weight: str
    source_seq: int
    is_tail_cent: bool
    extra_cents: int
    source_file: str
    source_sheet: str
    original_amount_cell: str
    original_amount_ref: str
    detail_position: str
    detail_cell: Optional[CellRef]
    line_no_cell: Optional[CellRef]
    weight_cell: Optional[CellRef]
    status: str = POSTING_ACTIVE
    ledger_version: int = 1

    @property
    def amount_yuan(self) -> str:
        from .money import format_yuan

        return format_yuan(self.amount_cents)

    def to_export_row(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "group_id": self.group_id,
            "line_no": self.line_no,
            "item": self.item,
            "amount_yuan": self.amount_yuan,
            "amount_cents": self.amount_cents,
            "weight": self.weight,
            "tail_cent_owner": "是" if self.is_tail_cent else "",
            "extra_cents": self.extra_cents,
            "source_file": self.source_file,
            "source_sheet": self.source_sheet,
            "original_amount_cell": self.original_amount_cell,
            "original_amount_ref": self.original_amount_ref,
            "detail_position": self.detail_position,
            "detail_cell": self.detail_cell.coordinate if self.detail_cell else "",
            "excel_row": self.detail_cell.row if self.detail_cell else "",
            "status": self.status,
            "ledger_version": self.ledger_version,
        }


@dataclass
class LedgerEvent:
    at: str
    kind: str
    message: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class GroupState:
    """Mutable latest state of one allocation group."""

    group_id: str
    period: str
    source: GroupSource
    status: str = STATUS_CONFIRMED
    weights: list[Decimal] = field(default_factory=list)
    postings: list[Posting] = field(default_factory=list)
    last_postings: list[Posting] = field(default_factory=list)
    events: list[LedgerEvent] = field(default_factory=list)
    published_version: Optional[int] = None
    suspension_reason: Optional[str] = None

    @property
    def active_total_cents(self) -> int:
        return sum(posting.amount_cents for posting in self.postings)


@dataclass(frozen=True)
class LedgerSnapshot:
    """Immutable published ledger version; historical allocation never changes."""

    version: int
    created_at: str
    period: str
    note: str
    postings: tuple[Posting, ...]
    group_statuses: dict[str, str]

    def group_postings(self, group_id: str) -> list[Posting]:
        return [posting for posting in self.postings if posting.group_id == group_id]

    def total_cents(self) -> int:
        return sum(posting.amount_cents for posting in self.postings)


@dataclass(frozen=True)
class Correction:
    """A cross-month correction booked to the period it explicitly names."""

    correction_id: str
    received_at: str
    target_period: str
    group_id: str
    line_no: str
    item: str
    amount_cents: int
    reason: str

    @property
    def amount_yuan(self) -> str:
        from .money import format_yuan

        return format_yuan(self.amount_cents)

    def to_row(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "received_at": self.received_at,
            "target_period": self.target_period,
            "group_id": self.group_id,
            "line_no": self.line_no,
            "item": self.item,
            "correction_yuan": self.amount_yuan,
            "correction_cents": self.amount_cents,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Receipt:
    """One incoming file registration in the deduplication inbox."""

    receipt_id: str
    file_name: str
    sha256: str
    period: str
    received_at: str
    byte_count: int
    duplicate_of: Optional[str] = None

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_of is not None

    def to_row(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "file_name": self.file_name,
            "sha256": self.sha256,
            "period": self.period,
            "received_at": self.received_at,
            "byte_count": self.byte_count,
            "duplicate_of": self.duplicate_of or "",
            "counted_once": "否(重复)" if self.is_duplicate else "是(首次)",
        }


@dataclass(frozen=True)
class ZeroWeightApproval:
    approval_id: str
    received_at: str
    period: str
    group_id: str
    new_weights: tuple[float, ...]
    signer: str
    reason: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ZeroWeightApproval":
        return cls(
            approval_id=data["approval_id"],
            received_at=data["received_at"],
            period=data["period"],
            group_id=data["group_id"],
            new_weights=tuple(float(value) for value in data["new_weights"]),
            signer=data.get("signer", ""),
            reason=data.get("reason", ""),
        )
