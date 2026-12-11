"""Migration gateway: the single facade for dual-format position migration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .ledger import (
    REASON_DECLARATION_MISMATCH,
    REASON_SAME_ISSUE_POSITION_MISMATCH,
    AllocationLedger,
    ConflictRecord,
    WarehouseReceipt,
)
from .messages import (
    SOURCE_BODY,
    SOURCE_HEADERS,
    Envelope,
    extract_declarations,
    project_legacy_compat_message,
    project_modern_message,
    build_undeliverable_receipt,
)
from .model import (
    ExtendedAllocation,
    Position,
    allocations_equivalent,
    parse_allocation,
)
from .store import JsonFileStore, MemoryStore, StateStore
from .subscriptions import (
    CHANNEL_LEGACY_BODY,
    CHANNEL_MODERN_HEADER,
    KIND_ALLOCATION,
    KIND_COMPATIBILITY,
    KIND_UNDELIVERABLE_RECEIPT,
    SUBSCRIPTION_NEW,
    SUBSCRIPTION_OLD,
    Delivery,
    Subscription,
)

OUTCOME_CONFIRMED = "confirmed"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_CONFLICT = "conflict"
OUTCOME_PENDING = "pending"

SUBSCRIPTION_ALIASES = {
    "old": SUBSCRIPTION_OLD,
    "legacy": SUBSCRIPTION_OLD,
    "old_subscription": SUBSCRIPTION_OLD,
    "legacy_subscription": SUBSCRIPTION_OLD,
    "old_client": SUBSCRIPTION_OLD,
    "legacy_client": SUBSCRIPTION_OLD,
    "v1": SUBSCRIPTION_OLD,
    "first": SUBSCRIPTION_OLD,
    "new": SUBSCRIPTION_NEW,
    "modern": SUBSCRIPTION_NEW,
    "new_subscription": SUBSCRIPTION_NEW,
    "modern_subscription": SUBSCRIPTION_NEW,
    "new_client": SUBSCRIPTION_NEW,
    "modern_client": SUBSCRIPTION_NEW,
    "v2": SUBSCRIPTION_NEW,
    "second": SUBSCRIPTION_NEW,
}


@dataclass
class ProcessingResult:
    """Outcome of ingesting one inbound message."""

    issue_no: str
    outcome: str
    envelope: Envelope
    canonical: Optional[Any] = None
    receipt: Optional[WarehouseReceipt] = None
    conflict: Optional[ConflictRecord] = None
    deliveries: list[Delivery] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "issue_no": self.issue_no,
            "outcome": self.outcome,
            "detail": self.detail,
            "canonical": self.canonical.to_dict() if hasattr(self.canonical, "to_dict") else self.canonical,
            "receipt": self.receipt.to_dict() if self.receipt else None,
            "conflict": self.conflict.to_dict() if self.conflict else None,
            "deliveries": [delivery.to_dict() for delivery in self.deliveries],
            "envelope": self.envelope.to_dict(),
        }


class MigrationGateway:
    """Coordinates producers, the two subscription exits and the durable ledger.

    Parameters
    ----------
    state_path:
        Optional JSON file used for restart-safe persistence.  When omitted an
        in-memory store is used.
    store:
        Explicit :class:`~position_migration.store.StateStore` (overrides
        ``state_path``).
    auto_persist:
        When true (default), every state change is written to the store.
    """

    def __init__(
        self,
        state_path: Optional[str] = None,
        *,
        store: Optional[StateStore] = None,
        auto_persist: bool = True,
    ) -> None:
        if store is not None:
            self.store: StateStore = store
        elif state_path is not None:
            self.store = JsonFileStore(state_path)
        else:
            self.store = MemoryStore()
        self.auto_persist = auto_persist
        self.ledger = AllocationLedger()
        self.old = Subscription(name=SUBSCRIPTION_OLD, channel=CHANNEL_LEGACY_BODY, connected=True)
        self.new = Subscription(name=SUBSCRIPTION_NEW, channel=CHANNEL_MODERN_HEADER, connected=True)
        self._load_state()

    # ------------------------------------------------------------------ setup

    @classmethod
    def reopen(cls, state_path: str) -> "MigrationGateway":
        """Reopen a persisted gateway after a process restart."""
        return cls(state_path)

    def restart(self) -> "MigrationGateway":
        """Persist current state and reopen a file-backed gateway."""
        self.save()
        if isinstance(self.store, JsonFileStore):
            return MigrationGateway.reopen(self.store.path_text())
        clone = MigrationGateway(store=MemoryStore(self.store.read() or {}), auto_persist=self.auto_persist)
        return clone

    def save(self) -> None:
        self.store.write(self._state_dict())

    def _persist(self) -> None:
        if self.auto_persist:
            self.save()

    def _state_dict(self) -> dict:
        return {
            "format": "position-migration-state",
            "version": 1,
            "ledger": self.ledger.to_dict(),
            "subscriptions": {
                SUBSCRIPTION_OLD: self.old.to_dict(),
                SUBSCRIPTION_NEW: self.new.to_dict(),
            },
        }

    def _load_state(self) -> None:
        data = self.store.read()
        if not data:
            return
        if "ledger" in data:
            self.ledger = AllocationLedger.from_dict(data["ledger"])
        subscriptions = data.get("subscriptions") or {}
        if SUBSCRIPTION_OLD in subscriptions:
            self.old = Subscription.from_dict(subscriptions[SUBSCRIPTION_OLD])
        if SUBSCRIPTION_NEW in subscriptions:
            self.new = Subscription.from_dict(subscriptions[SUBSCRIPTION_NEW])

    @property
    def subscriptions(self) -> dict[str, Subscription]:
        return {SUBSCRIPTION_OLD: self.old, SUBSCRIPTION_NEW: self.new}

    @property
    def legacy(self) -> Subscription:
        return self.old

    @property
    def modern(self) -> Subscription:
        return self.new

    def subscription(self, name: str) -> Subscription:
        canonical = SUBSCRIPTION_ALIASES.get(str(name).strip().lower(), name)
        if canonical == SUBSCRIPTION_OLD:
            return self.old
        if canonical == SUBSCRIPTION_NEW:
            return self.new
        raise KeyError(f"unknown subscription {name!r}; expected 'old'/'legacy' or 'new'/'modern'")

    # ------------------------------------------------------------- ingestion

    def receive(self, message: Any = None, **fields: Any) -> ProcessingResult:
        """Ingest one raw message (mapping, :class:`Envelope`, JSON or kwargs)."""
        envelope = Envelope.from_any(message, **fields)
        envelope.seq = self.ledger.next_seq()
        declarations = extract_declarations(envelope)
        declaration_dicts = [declaration.to_dict() for declaration in declarations]

        body_positions = [
            declaration.allocation
            for declaration in declarations
            if declaration.source == SOURCE_BODY and isinstance(declaration.allocation, Position)
        ]
        header_positions = [
            declaration.allocation
            for declaration in declarations
            if declaration.source == SOURCE_HEADERS and isinstance(declaration.allocation, Position)
        ]
        extended_claims = [
            declaration.allocation
            for declaration in declarations
            if isinstance(declaration.allocation, ExtendedAllocation)
        ]

        distinct: list[Any] = []
        for declaration in declarations:
            allocation = declaration.allocation
            if not any(allocations_equivalent(allocation, existing) for existing in distinct):
                distinct.append(allocation)
        envelope_has_mismatch = len(distinct) > 1
        candidate = distinct[0] if len(distinct) == 1 else None

        state = self.ledger.get_or_create_issue(envelope.issue_no)

        # A confirmed original always wins; a later different declaration is
        # retained as a pending conflict without replacing the original.
        already_confirmed = state.status == "confirmed" and state.confirmed_allocation is not None
        if already_confirmed and candidate is not None:
            confirmed_allocation = parse_allocation(state.confirmed_allocation)
            if allocations_equivalent(candidate, confirmed_allocation):
                return self._record_duplicate(envelope, state, declaration_dicts, confirmed_allocation)
            return self._record_cross_arrival_conflict(
                envelope, state, declaration_dicts, confirmed_allocation
            )

        # The inbound envelope itself carries incompatible actual declarations
        # (e.g. body A/3 against signed header B/4).
        if envelope_has_mismatch:
            conflict = self.ledger.add_conflict(
                issue_no=envelope.issue_no,
                reason=REASON_DECLARATION_MISMATCH,
                declarations=declaration_dicts,
                message_id=envelope.message_id,
            )
            state.arrivals.append(
                _arrival(envelope, declaration_dicts, OUTCOME_CONFLICT)
            )
            self._persist()
            return ProcessingResult(
                issue_no=envelope.issue_no,
                outcome=OUTCOME_CONFLICT,
                envelope=envelope,
                conflict=conflict,
                detail="body and header declarations disagree; no formal position assigned",
            )

        if candidate is None:
            state.arrivals.append(_arrival(envelope, declaration_dicts, OUTCOME_PENDING))
            self._persist()
            return ProcessingResult(
                issue_no=envelope.issue_no,
                outcome=OUTCOME_PENDING,
                envelope=envelope,
                detail="no warehouse/bin or extended allocation declaration found",
            )

        if state.conflict_ids and state.receipt_id is None:
            state.arrivals.append(_arrival(envelope, declaration_dicts, OUTCOME_PENDING))
            self._persist()
            return ProcessingResult(
                issue_no=envelope.issue_no,
                outcome=OUTCOME_PENDING,
                envelope=envelope,
                canonical=candidate,
                detail="issue already has a pending conflict; resolve the conflict before confirmation",
            )

        return self._confirm_new_issue(
            envelope, state, candidate,
            body_position=body_positions[0] if body_positions else None,
            header_position=header_positions[0] if header_positions else None,
            extended=extended_claims[0] if extended_claims else None,
            declaration_dicts=declaration_dicts,
        )

    # Backward/ergonomic aliases for the ingestion entry point.
    ingest = receive
    handle = receive
    handle_message = receive
    process_message = receive
    process = receive
    route = receive
    route_message = receive
    on_message = receive
    add_message = receive
    submit = receive
    publish = receive

    def _confirm_new_issue(
        self,
        envelope: Envelope,
        state: Any,
        candidate: Any,
        *,
        body_position: Optional[Position],
        header_position: Optional[Position],
        extended: Optional[ExtendedAllocation],
        declaration_dicts: list[dict],
    ) -> ProcessingResult:
        receipt = self.ledger.add_receipt(
            issue_no=envelope.issue_no,
            message_id=envelope.message_id,
            allocation=candidate,
            envelope=envelope.original(),
        )

        deliveries: list[Delivery] = []

        modern_outgoing = project_modern_message(envelope, candidate)
        modern_delivery = self.new.post(
            kind=KIND_ALLOCATION,
            issue_no=envelope.issue_no,
            message_id=envelope.message_id,
            outgoing=modern_outgoing,
            original_envelope=envelope.original(),
            allocation=candidate.to_dict(),
            receipt_id=receipt.receipt_id,
            global_seq=envelope.seq,
        )
        receipt.subscription_deliveries[SUBSCRIPTION_NEW] = modern_delivery.delivery_id
        deliveries.append(modern_delivery)

        if isinstance(candidate, ExtendedAllocation):
            undeliverable_payload = build_undeliverable_receipt(envelope, candidate)
            legacy_delivery = self.old.post(
                kind=KIND_UNDELIVERABLE_RECEIPT,
                issue_no=envelope.issue_no,
                message_id=envelope.message_id,
                outgoing=undeliverable_payload,
                original_envelope=envelope.original(),
                allocation=candidate.to_dict(),
                receipt_id=receipt.receipt_id,
                global_seq=envelope.seq,
                note="legacy body contract cannot represent the extended allocation; receipt only",
            )
        else:
            legacy_outgoing = project_legacy_compat_message(envelope, candidate)
            body_native = body_position is not None and (
                header_position is None or body_position.equivalent(candidate)
            )
            if body_native:
                legacy_outgoing["format"] = "legacy_body"
                legacy_outgoing["contract"] = CHANNEL_LEGACY_BODY
                kind = KIND_ALLOCATION
                note = "legal legacy message attributed by its body contract"
            else:
                kind = KIND_COMPATIBILITY
                note = "modern header-only position projected into the legacy body contract"
            legacy_delivery = self.old.post(
                kind=kind,
                issue_no=envelope.issue_no,
                message_id=envelope.message_id,
                outgoing=legacy_outgoing,
                original_envelope=envelope.original(),
                allocation=candidate.to_dict(),
                receipt_id=receipt.receipt_id,
                global_seq=envelope.seq,
                note=note,
            )
        receipt.subscription_deliveries[SUBSCRIPTION_OLD] = legacy_delivery.delivery_id
        deliveries.append(legacy_delivery)

        state.arrivals.append(_arrival(envelope, declaration_dicts, OUTCOME_CONFIRMED, receipt.receipt_id))
        self._persist()
        return ProcessingResult(
            issue_no=envelope.issue_no,
            outcome=OUTCOME_CONFIRMED,
            envelope=envelope,
            canonical=candidate,
            receipt=receipt,
            deliveries=deliveries,
            detail="formal allocation confirmed and fanned out to both subscription exits",
        )

    def _record_duplicate(
        self,
        envelope: Envelope,
        state: Any,
        declaration_dicts: list[dict],
        confirmed_allocation: Any,
    ) -> ProcessingResult:
        receipt = self.ledger.receipt_for_issue(envelope.issue_no)
        if receipt is not None:
            if envelope.message_id not in receipt.duplicate_message_ids:
                receipt.duplicate_message_ids.append(envelope.message_id)
        state.arrivals.append(
            _arrival(envelope, declaration_dicts, OUTCOME_DUPLICATE, receipt.receipt_id if receipt else None)
        )
        self._persist()
        return ProcessingResult(
            issue_no=envelope.issue_no,
            outcome=OUTCOME_DUPLICATE,
            envelope=envelope,
            canonical=confirmed_allocation,
            receipt=receipt,
            deliveries=[],
            detail="same signing issue and equivalent position; one delivery, one warehouse receipt",
        )

    def _record_cross_arrival_conflict(
        self,
        envelope: Envelope,
        state: Any,
        declaration_dicts: list[dict],
        confirmed_allocation: Any,
    ) -> ProcessingResult:
        conflict = self.ledger.add_conflict(
            issue_no=envelope.issue_no,
            reason=REASON_SAME_ISSUE_POSITION_MISMATCH,
            declarations=declaration_dicts,
            message_id=envelope.message_id,
            kept_allocation=confirmed_allocation,
            kept_message_id=state.confirmed_message_id,
            later_message_id=envelope.message_id,
        )
        state.arrivals.append(_arrival(envelope, declaration_dicts, OUTCOME_CONFLICT))
        self._persist()
        return ProcessingResult(
            issue_no=envelope.issue_no,
            outcome=OUTCOME_CONFLICT,
            envelope=envelope,
            canonical=confirmed_allocation,
            conflict=conflict,
            detail="same issue number with a different position; confirmed original kept, later item pending",
        )

    # ------------------------------------------------------- connectivity/ack

    def connect(self, subscription: str) -> Subscription:
        sub = self.subscription(subscription)
        sub.connect()
        self._persist()
        return sub

    def disconnect(self, subscription: str) -> Subscription:
        sub = self.subscription(subscription)
        sub.disconnect()
        self._persist()
        return sub

    def receive_pending(self, subscription: str, limit: Optional[int] = None) -> list[Delivery]:
        """Fetch queued deliveries from a subscription exit (delivery step)."""
        sub = self.subscription(subscription)
        delivered = sub.receive(limit=limit)
        self._persist()
        return delivered

    # Short alias matching the narrative vocabulary.
    poll = receive_pending
    fetch = receive_pending

    def confirm(self, subscription: str, delivery_id: str) -> Delivery:
        """Record that a subscription actually signed for a delivery."""
        sub = self.subscription(subscription)
        delivery = sub.confirm(delivery_id)
        if delivery.receipt_id:
            receipt = self.ledger.receipts.get(delivery.receipt_id)
            if receipt is not None:
                receipt.acknowledgements[sub.name] = delivery.delivery_id
        self._persist()
        return delivery

    acknowledge = confirm
    ack = confirm
    sign = confirm

    def receive_and_confirm(self, subscription: str) -> list[Delivery]:
        """Fetch every queued delivery and sign for each (test/demo convenience)."""
        delivered = self.receive_pending(subscription)
        for delivery in delivered:
            self.confirm(subscription, delivery.delivery_id)
        return delivered

    def confirm_delivery(self, delivery_id: str, subscription: Optional[str] = None) -> Delivery:
        if subscription is None:
            for sub in self.subscriptions.values():
                try:
                    return self.confirm(sub.name, delivery_id)
                except KeyError:
                    continue
            raise KeyError(f"unknown delivery {delivery_id!r}")
        return self.confirm(subscription, delivery_id)

    def resolve_conflict(self, conflict_id: str, resolution: Optional[dict] = None) -> ConflictRecord:
        conflict = self.ledger.resolve_conflict(conflict_id, resolution or {"verified": True})
        self._persist()
        return conflict

    # ---------------------------------------------------------------- queries

    def signed_messages(self, subscription: str) -> list[Delivery]:
        """Messages actually signed for by one subscription, with envelopes."""
        return self.subscription(subscription).signed_messages()

    def deliveries(
        self,
        subscription: Optional[str] = None,
        *,
        status: Optional[str] = None,
        issue_no: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> list[Delivery]:
        subs = [self.subscription(subscription)] if subscription is not None else list(self.subscriptions.values())
        result: list[Delivery] = []
        for sub in subs:
            for delivery in sub.deliveries:
                if status is not None and delivery.status != status:
                    continue
                if issue_no is not None and delivery.issue_no != issue_no:
                    continue
                if kind is not None and delivery.kind != kind:
                    continue
                result.append(delivery)
        return result

    def receipts(self, issue_no: Optional[str] = None) -> list[WarehouseReceipt]:
        receipts = sorted(self.ledger.receipts.values(), key=lambda item: item.seq)
        if issue_no is not None:
            receipts = [receipt for receipt in receipts if receipt.issue_no == issue_no]
        return receipts

    def receipt_for_issue(self, issue_no: str) -> Optional[WarehouseReceipt]:
        return self.ledger.receipt_for_issue(issue_no)

    def conflicts(self, issue_no: Optional[str] = None) -> list[ConflictRecord]:
        conflicts = sorted(self.ledger.conflicts.values(), key=lambda item: item.seq)
        if issue_no is not None:
            conflicts = [conflict for conflict in conflicts if conflict.issue_no == issue_no]
        return conflicts

    def conflict_receipts(self, issue_no: Optional[str] = None) -> list[ConflictRecord]:
        """Alias for :meth:`conflicts` (the persisted same-number conflict receipts)."""
        return self.conflicts(issue_no)

    def warehouse_receipts(self, issue_no: Optional[str] = None) -> list[WarehouseReceipt]:
        """Alias for :meth:`receipts` (one inbound warehouse receipt per issue)."""
        return self.receipts(issue_no)

    def pending_conflicts(self) -> list[ConflictRecord]:
        return self.ledger.pending_conflicts()

    def allocation_for(self, issue_no: str) -> Optional[dict]:
        state = self.ledger.issues.get(issue_no)
        return state.confirmed_allocation if state is not None else None

    def canonical_allocation(self, issue_no: str) -> Optional[Any]:
        data = self.allocation_for(issue_no)
        return parse_allocation(data) if data is not None else None

    def confirmed_positions(self) -> dict[str, dict]:
        return self.ledger.confirmed_allocations()

    def undeliverable_receipts(self, subscription: str = SUBSCRIPTION_OLD) -> list[Delivery]:
        return self.deliveries(subscription, kind=KIND_UNDELIVERABLE_RECEIPT)

    def subscription_report(self, subscription: str) -> dict:
        sub = self.subscription(subscription)
        return {
            "name": sub.name,
            "channel": sub.channel,
            "connected": sub.connected,
            "signed": [delivery.summary() for delivery in sub.signed_messages()],
            "delivered_unconfirmed": [
                delivery.summary() for delivery in sub.delivered()
            ],
            "queued": [delivery.summary() for delivery in sub.queued()],
            "formal_allocations": [
                delivery.summary() for delivery in sub.formal_allocations()
            ],
        }

    def report(self) -> dict:
        """JSON-serializable queryable view of the whole migration state."""
        return {
            "subscriptions": {
                name: self.subscription_report(name) for name in (SUBSCRIPTION_OLD, SUBSCRIPTION_NEW)
            },
            "receipts": [receipt.to_dict() for receipt in self.receipts()],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts()],
            "pending_conflicts": [conflict.to_dict() for conflict in self.pending_conflicts()],
            "confirmed_allocations": self.confirmed_positions(),
            "issues": {
                issue_no: state.to_dict() for issue_no, state in sorted(self.ledger.issues.items())
            },
        }

    query = report
    get_report = report
    snapshot = report
    list_receipts = receipts
    get_receipts = receipts
    list_conflicts = conflicts
    get_conflicts = conflicts
    list_signed_messages = signed_messages
    get_signed_messages = signed_messages
    get_allocation = allocation_for
    get_confirmed_positions = confirmed_positions
    list_pending_conflicts = pending_conflicts

    def to_json(self, *, indent: int = 2) -> str:
        import json

        return json.dumps(self.report(), ensure_ascii=False, indent=indent)


def _arrival(envelope: Envelope, declaration_dicts: list[dict], outcome: str, receipt_id: Optional[str] = None):
    from .ledger import ArrivalRecord

    return ArrivalRecord(
        message_id=envelope.message_id,
        envelope=envelope.original(),
        declarations=declaration_dicts,
        outcome=outcome,
        seq=envelope.seq,
        duplicate_of_receipt=receipt_id,
    )
