"""Persistent ledger of issue states, warehouse receipts and conflict records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

STATUS_CONFIRMED = "confirmed"
STATUS_CONFLICT_PENDING = "conflict_pending"
STATUS_RESOLVED = "resolved"

REASON_DECLARATION_MISMATCH = "declaration_mismatch"
REASON_SAME_ISSUE_POSITION_MISMATCH = "same_issue_position_mismatch"


@dataclass
class ArrivalRecord:
    """One actual inbound occurrence for an issue number."""

    message_id: str
    envelope: dict
    declarations: list[dict]
    outcome: str
    seq: int
    duplicate_of_receipt: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "message_id": self.message_id,
            "envelope": self.envelope,
            "declarations": self.declarations,
            "outcome": self.outcome,
            "seq": self.seq,
            "duplicate_of_receipt": self.duplicate_of_receipt,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ArrivalRecord":
        return cls(
            message_id=data["message_id"],
            envelope=dict(data.get("envelope") or {}),
            declarations=list(data.get("declarations") or []),
            outcome=data["outcome"],
            seq=int(data.get("seq", 0)),
            duplicate_of_receipt=data.get("duplicate_of_receipt"),
        )


@dataclass
class WarehouseReceipt:
    """The single inbound warehouse receipt (入仓回单) for one issue number."""

    receipt_id: str
    receipt_no: str
    issue_no: str
    message_id: str
    allocation: dict
    envelope: dict
    seq: int
    duplicate_message_ids: list[str] = field(default_factory=list)
    subscription_deliveries: dict[str, str] = field(default_factory=dict)
    acknowledgements: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "receipt_no": self.receipt_no,
            "issue_no": self.issue_no,
            "message_id": self.message_id,
            "allocation": self.allocation,
            "envelope": self.envelope,
            "seq": self.seq,
            "duplicate_message_ids": list(self.duplicate_message_ids),
            "subscription_deliveries": dict(self.subscription_deliveries),
            "acknowledgements": dict(self.acknowledgements),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WarehouseReceipt":
        return cls(
            receipt_id=data["receipt_id"],
            receipt_no=data["receipt_no"],
            issue_no=data["issue_no"],
            message_id=data["message_id"],
            allocation=dict(data["allocation"]),
            envelope=dict(data.get("envelope") or {}),
            seq=int(data.get("seq", 0)),
            duplicate_message_ids=list(data.get("duplicate_message_ids") or []),
            subscription_deliveries=dict(data.get("subscription_deliveries") or {}),
            acknowledgements=dict(data.get("acknowledgements") or {}),
        )


@dataclass
class ConflictRecord:
    """A pending same-number conflict with both actual declarations preserved."""

    conflict_id: str
    issue_no: str
    reason: str
    declarations: list[dict]
    seq: int
    message_id: Optional[str] = None
    status: str = STATUS_CONFLICT_PENDING
    kept_allocation: Optional[dict] = None
    kept_message_id: Optional[str] = None
    later_message_id: Optional[str] = None
    resolution: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "conflict_id": self.conflict_id,
            "issue_no": self.issue_no,
            "reason": self.reason,
            "declarations": list(self.declarations),
            "seq": self.seq,
            "message_id": self.message_id,
            "status": self.status,
            "kept_allocation": self.kept_allocation,
            "kept_message_id": self.kept_message_id,
            "later_message_id": self.later_message_id,
            "resolution": self.resolution,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ConflictRecord":
        return cls(
            conflict_id=data["conflict_id"],
            issue_no=data["issue_no"],
            reason=data["reason"],
            declarations=list(data.get("declarations") or []),
            seq=int(data.get("seq", 0)),
            message_id=data.get("message_id"),
            status=data.get("status", STATUS_CONFLICT_PENDING),
            kept_allocation=data.get("kept_allocation"),
            kept_message_id=data.get("kept_message_id"),
            later_message_id=data.get("later_message_id"),
            resolution=data.get("resolution"),
        )

    def resolve(self, resolution: dict) -> None:
        self.status = STATUS_RESOLVED
        self.resolution = resolution


@dataclass
class IssueState:
    """Everything the ledger knows about one signing issue number."""

    issue_no: str
    status: str = STATUS_CONFLICT_PENDING
    receipt_id: Optional[str] = None
    confirmed_allocation: Optional[dict] = None
    confirmed_message_id: Optional[str] = None
    arrivals: list[ArrivalRecord] = field(default_factory=list)
    conflict_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "issue_no": self.issue_no,
            "status": self.status,
            "receipt_id": self.receipt_id,
            "confirmed_allocation": self.confirmed_allocation,
            "confirmed_message_id": self.confirmed_message_id,
            "arrivals": [arrival.to_dict() for arrival in self.arrivals],
            "conflict_ids": list(self.conflict_ids),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "IssueState":
        return cls(
            issue_no=data["issue_no"],
            status=data.get("status", STATUS_CONFLICT_PENDING),
            receipt_id=data.get("receipt_id"),
            confirmed_allocation=data.get("confirmed_allocation"),
            confirmed_message_id=data.get("confirmed_message_id"),
            arrivals=[ArrivalRecord.from_dict(item) for item in data.get("arrivals", [])],
            conflict_ids=list(data.get("conflict_ids") or []),
        )


class AllocationLedger:
    """In-memory ledger with JSON-serializable state and restart reconstruction."""

    def __init__(self) -> None:
        self.seq = 0
        self.receipt_counter = 0
        self.conflict_counter = 0
        self.issues: dict[str, IssueState] = {}
        self.receipts: dict[str, WarehouseReceipt] = {}
        self.conflicts: dict[str, ConflictRecord] = {}

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def get_or_create_issue(self, issue_no: str) -> IssueState:
        if issue_no not in self.issues:
            self.issues[issue_no] = IssueState(issue_no=issue_no)
        return self.issues[issue_no]

    def receipt_for_issue(self, issue_no: str) -> Optional[WarehouseReceipt]:
        state = self.issues.get(issue_no)
        if state is None or state.receipt_id is None:
            return None
        return self.receipts.get(state.receipt_id)

    def add_receipt(
        self,
        *,
        issue_no: str,
        message_id: str,
        allocation: Any,
        envelope: dict,
    ) -> WarehouseReceipt:
        self.receipt_counter += 1
        receipt_no = f"WR-{self.receipt_counter:04d}"
        receipt_id = f"RCPT-{issue_no}"
        if receipt_id in self.receipts:
            receipt_id = f"{receipt_id}-{self.receipt_counter:04d}"
        receipt = WarehouseReceipt(
            receipt_id=receipt_id,
            receipt_no=receipt_no,
            issue_no=issue_no,
            message_id=message_id,
            allocation=allocation.to_dict() if hasattr(allocation, "to_dict") else dict(allocation),
            envelope=envelope,
            seq=self.next_seq(),
        )
        self.receipts[receipt.receipt_id] = receipt
        state = self.get_or_create_issue(issue_no)
        state.status = STATUS_CONFIRMED
        state.receipt_id = receipt.receipt_id
        state.confirmed_allocation = receipt.allocation
        state.confirmed_message_id = message_id
        return receipt

    def add_conflict(
        self,
        *,
        issue_no: str,
        reason: str,
        declarations: list[dict],
        message_id: Optional[str] = None,
        kept_allocation: Optional[Any] = None,
        kept_message_id: Optional[str] = None,
        later_message_id: Optional[str] = None,
    ) -> ConflictRecord:
        self.conflict_counter += 1
        conflict = ConflictRecord(
            conflict_id=f"CF-{self.conflict_counter:04d}",
            issue_no=issue_no,
            reason=reason,
            declarations=declarations,
            seq=self.next_seq(),
            message_id=message_id,
            kept_allocation=(
                kept_allocation.to_dict()
                if hasattr(kept_allocation, "to_dict")
                else (dict(kept_allocation) if kept_allocation is not None else None)
            ),
            kept_message_id=kept_message_id,
            later_message_id=later_message_id,
        )
        self.conflicts[conflict.conflict_id] = conflict
        state = self.get_or_create_issue(issue_no)
        state.conflict_ids.append(conflict.conflict_id)
        if state.status != STATUS_CONFIRMED:
            state.status = STATUS_CONFLICT_PENDING
        return conflict

    def conflicts_for_issue(self, issue_no: str) -> list[ConflictRecord]:
        return [conflict for conflict in self.conflicts.values() if conflict.issue_no == issue_no]

    def pending_conflicts(self) -> list[ConflictRecord]:
        return [
            conflict
            for conflict in self.conflicts.values()
            if conflict.status == STATUS_CONFLICT_PENDING
        ]

    def confirmed_allocations(self) -> dict[str, dict]:
        return {
            issue_no: state.confirmed_allocation
            for issue_no, state in self.issues.items()
            if state.status == STATUS_CONFIRMED and state.confirmed_allocation is not None
        }

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "receipt_counter": self.receipt_counter,
            "conflict_counter": self.conflict_counter,
            "issues": {key: state.to_dict() for key, state in self.issues.items()},
            "receipts": {key: receipt.to_dict() for key, receipt in self.receipts.items()},
            "conflicts": {key: conflict.to_dict() for key, conflict in self.conflicts.items()},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AllocationLedger":
        ledger = cls()
        ledger.seq = int(data.get("seq", 0))
        ledger.receipt_counter = int(data.get("receipt_counter", 0))
        ledger.conflict_counter = int(data.get("conflict_counter", 0))
        ledger.issues = {
            key: IssueState.from_dict(item) for key, item in (data.get("issues") or {}).items()
        }
        ledger.receipts = {
            key: WarehouseReceipt.from_dict(item)
            for key, item in (data.get("receipts") or {}).items()
        }
        ledger.conflicts = {
            key: ConflictRecord.from_dict(item)
            for key, item in (data.get("conflicts") or {}).items()
        }
        return ledger

    def resolve_conflict(self, conflict_id: str, resolution: dict) -> ConflictRecord:
        conflict = self.conflicts[conflict_id]
        conflict.resolve(resolution)
        state = self.issues.get(conflict.issue_no)
        if state is not None and not state.receipt_id:
            state.status = STATUS_RESOLVED
        return conflict


ConflictReceipt = ConflictRecord
ConflictPending = ConflictRecord
WarehouseInboundReceipt = WarehouseReceipt
