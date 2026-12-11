"""Per-subscription durable delivery queues and sign-off state."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Mapping, Optional

DELIVERY_QUEUED = "queued"
DELIVERY_DELIVERED = "delivered"
DELIVERY_CONFIRMED = "confirmed"

KIND_ALLOCATION = "allocation"
KIND_COMPATIBILITY = "compatibility"
KIND_UNDELIVERABLE_RECEIPT = "undeliverable_receipt"

SUBSCRIPTION_OLD = "old"
SUBSCRIPTION_NEW = "new"

CHANNEL_LEGACY_BODY = "legacy_body"
CHANNEL_MODERN_HEADER = "modern_header"


class SubscriptionDisconnected(RuntimeError):
    """Raised when an explicit push is attempted while the link is down."""


@dataclass
class Delivery:
    """One message placed on one subscription's exit queue."""

    delivery_id: str
    subscription: str
    kind: str
    issue_no: str
    message_id: str
    outgoing: dict
    original_envelope: dict
    allocation: Optional[dict] = None
    receipt_id: Optional[str] = None
    status: str = DELIVERY_QUEUED
    seq: int = 0
    delivery_seq: int = 0
    note: Optional[str] = None

    def confirm(self) -> None:
        self.status = DELIVERY_CONFIRMED

    def mark_delivered(self) -> None:
        if self.status == DELIVERY_QUEUED:
            self.status = DELIVERY_DELIVERED

    @property
    def is_signed(self) -> bool:
        return self.status == DELIVERY_CONFIRMED

    @property
    def is_formal_allocation(self) -> bool:
        return self.kind in (KIND_ALLOCATION, KIND_COMPATIBILITY)

    def summary(self) -> dict:
        return {
            "delivery_id": self.delivery_id,
            "subscription": self.subscription,
            "kind": self.kind,
            "status": self.status,
            "issue_no": self.issue_no,
            "message_id": self.message_id,
            "receipt_id": self.receipt_id,
            "allocation": self.allocation,
            "note": self.note,
            "outgoing": self.outgoing,
            "original_envelope": self.original_envelope,
            "seq": self.seq,
            "delivery_seq": self.delivery_seq,
        }

    def to_dict(self) -> dict:
        return self.summary()

    @classmethod
    def from_dict(cls, data: Mapping) -> "Delivery":
        return cls(
            delivery_id=data["delivery_id"],
            subscription=data["subscription"],
            kind=data["kind"],
            issue_no=data["issue_no"],
            message_id=data["message_id"],
            outgoing=dict(data.get("outgoing") or {}),
            original_envelope=dict(data.get("original_envelope") or {}),
            allocation=data.get("allocation"),
            receipt_id=data.get("receipt_id"),
            status=data.get("status", DELIVERY_QUEUED),
            seq=int(data.get("seq", 0)),
            delivery_seq=int(data.get("delivery_seq", 0)),
            note=data.get("note"),
        )


@dataclass
class Subscription:
    """A subscriber end (the old body contract or the new header contract)."""

    name: str
    channel: str
    connected: bool = True
    deliveries: list[Delivery] = field(default_factory=list)
    _counter: itertools.count = field(default_factory=lambda: itertools.count(1), repr=False)

    def post(
        self,
        *,
        kind: str,
        issue_no: str,
        message_id: str,
        outgoing: dict,
        original_envelope: dict,
        allocation: Optional[dict] = None,
        receipt_id: Optional[str] = None,
        note: Optional[str] = None,
        global_seq: int = 0,
    ) -> Delivery:
        delivery_number = next(self._counter)
        delivery = Delivery(
            delivery_id=f"{self.name}-D{delivery_number:05d}",
            subscription=self.name,
            kind=kind,
            issue_no=issue_no,
            message_id=message_id,
            outgoing=outgoing,
            original_envelope=original_envelope,
            allocation=allocation,
            receipt_id=receipt_id,
            status=DELIVERY_QUEUED,
            seq=global_seq,
            delivery_seq=delivery_number,
            note=note,
        )
        self.deliveries.append(delivery)
        return delivery

    def connect(self) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def receive(self, limit: Optional[int] = None) -> list[Delivery]:
        """Fetch queued deliveries over the live link and mark them delivered."""
        if not self.connected:
            return []
        pending = [delivery for delivery in self.deliveries if delivery.status == DELIVERY_QUEUED]
        if limit is not None:
            pending = pending[:limit]
        for delivery in pending:
            delivery.mark_delivered()
        return pending

    def confirm(self, delivery_id: str) -> Delivery:
        delivery = self.get(delivery_id)
        delivery.confirm()
        return delivery

    acknowledge = confirm
    ack = confirm

    def confirm_all_delivered(self) -> list[Delivery]:
        confirmed = []
        for delivery in self.deliveries:
            if delivery.status in (DELIVERY_DELIVERED, DELIVERY_CONFIRMED):
                if delivery.status == DELIVERY_DELIVERED:
                    delivery.confirm()
                confirmed.append(delivery)
        return confirmed

    def get(self, delivery_id: str) -> Delivery:
        for delivery in self.deliveries:
            if delivery.delivery_id == delivery_id:
                return delivery
        raise KeyError(f"unknown delivery {delivery_id!r} on subscription {self.name!r}")

    def for_issue(self, issue_no: str) -> list[Delivery]:
        return [delivery for delivery in self.deliveries if delivery.issue_no == issue_no]

    def queued(self) -> list[Delivery]:
        return [delivery for delivery in self.deliveries if delivery.status == DELIVERY_QUEUED]

    def delivered(self) -> list[Delivery]:
        return [delivery for delivery in self.deliveries if delivery.status == DELIVERY_DELIVERED]

    def signed_messages(self) -> list[Delivery]:
        """Messages this subscription has actually signed for (confirmed)."""
        return [delivery for delivery in self.deliveries if delivery.is_signed]

    def formal_allocations(self) -> list[Delivery]:
        return [
            delivery
            for delivery in self.deliveries
            if delivery.is_formal_allocation and delivery.status != DELIVERY_QUEUED
        ]

    def has_formal_allocation_for(self, issue_no: str) -> bool:
        return any(
            delivery.issue_no == issue_no and delivery.is_formal_allocation
            for delivery in self.deliveries
        )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "channel": self.channel,
            "connected": self.connected,
            "counter": self._counter_initial(),
            "deliveries": [delivery.to_dict() for delivery in self.deliveries],
        }

    def _counter_initial(self) -> int:
        # Reconstruct the per-subscription sequence from stored deliveries.
        return max((delivery.delivery_seq for delivery in self.deliveries), default=0)

    @classmethod
    def from_dict(cls, data: Mapping) -> "Subscription":
        subscription = cls(
            name=data["name"],
            channel=data["channel"],
            connected=bool(data.get("connected", True)),
        )
        for item in data.get("deliveries", []):
            delivery = Delivery.from_dict(item)
            subscription.deliveries.append(delivery)
        next_seq = max((delivery.delivery_seq for delivery in subscription.deliveries), default=0)
        subscription._counter = itertools.count(next_seq + 1)
        return subscription
