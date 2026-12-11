"""Event-sourced inventory ledger.

The ledger models material held across independent warehouse zones (the
"north/south warehouses" of the domain) as an append-only sequence of
inventory facts.  It deliberately separates three concerns that are easy to
conflate when intake paperwork happens to look identical:

* Facts are keyed by their own slip id and belong to an explicit
  ``(zone, subject)`` pair, never by attachment content.  Two zones can file
  intake slips carrying byte-identical attachments and they remain two
  independent facts.
* Balances are derived solely by replaying the event log.  A downstream daily
  report that omits a fact cannot erase it, because the log is the source of
  truth.
* Attachment bodies are content-addressed and stored once.  Every intake fact
  references the shared body, so an archive holds a single copy while still
  reopening into independent per-zone facts.

Transfer work orders consist of two cross-identifying declarations (an
outbound leg and an inbound leg sharing one ``transfer_id``).  A transfer is
pending while only one leg has been recorded and does not move any published
balance; balances change once both legs have arrived.

All recording methods are idempotent on their slip/leg id: redelivering a
slip after its withdrawal never revives the retired balance, and redelivering
transfer receipts never accumulates the transferred quantity twice.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from typing import Optional

EVENT_INTAKE = "intake"
EVENT_WITHDRAWAL = "withdrawal"
EVENT_TRANSFER_OUT = "transfer_out"
EVENT_TRANSFER_IN = "transfer_in"
TRANSFER_EVENTS = (EVENT_TRANSFER_OUT, EVENT_TRANSFER_IN)


class LedgerError(ValueError):
    """Raised when an event contradicts the current ledger state."""


class AttachmentStore:
    """Content-addressed storage for attachment bodies.

    Each distinct byte sequence is stored exactly once, keyed by its SHA-256
    digest.  Any number of intake facts may reference the same attachment id.
    """

    def __init__(self):
        self._bodies: dict[str, bytes] = {}

    def put(self, body: bytes) -> str:
        if not isinstance(body, (bytes, bytearray)):
            raise TypeError("attachment body must be bytes")
        attachment_id = hashlib.sha256(bytes(body)).hexdigest()
        self._bodies.setdefault(attachment_id, bytes(body))
        return attachment_id

    def get(self, attachment_id: str) -> bytes:
        try:
            return self._bodies[attachment_id]
        except KeyError:
            raise LedgerError(f"Unknown attachment id: {attachment_id!r}.")

    def __contains__(self, attachment_id: str) -> bool:
        return attachment_id in self._bodies

    def __len__(self) -> int:
        return len(self._bodies)

    def to_dict(self) -> dict[str, str]:
        return {
            attachment_id: base64.b64encode(body).decode("ascii")
            for attachment_id, body in self._bodies.items()
        }

    @classmethod
    def from_dict(cls, raw: dict[str, str]) -> "AttachmentStore":
        store = cls()
        for attachment_id, encoded in raw.items():
            store._bodies[attachment_id] = base64.b64decode(encoded)
        return store


@dataclass(frozen=True)
class LedgerEvent:
    """A single immutable inventory fact.

    Attributes:
        event_id: idempotency key (the slip number, or ``<transfer>:<leg>``
            for transfer declarations).
        type: one of the ``EVENT_*`` constants.
        zone: warehouse zone the fact belongs to.
        subject: identifier of the material (e.g. ``"X"``).
        quantity: piece count affected by the fact.
        generation: per-``(zone, subject)`` sequence number of this fact,
            identifying the actual object generation.
        attachment_id: content hash of the attachment body, if any.
        transfer_id: shared id cross-identifying the two legs of a transfer.
        counterpart_zone: the other zone of a transfer leg.
        origin_event_id: for withdrawals, the intake slip being retired.
    """

    event_id: str
    type: str
    zone: str
    subject: str
    quantity: int
    generation: int
    attachment_id: Optional[str] = None
    transfer_id: Optional[str] = None
    counterpart_zone: Optional[str] = None
    origin_event_id: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "type": self.type,
            "zone": self.zone,
            "subject": self.subject,
            "quantity": self.quantity,
            "generation": self.generation,
            "attachment_id": self.attachment_id,
            "transfer_id": self.transfer_id,
            "counterpart_zone": self.counterpart_zone,
            "origin_event_id": self.origin_event_id,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "LedgerEvent":
        return cls(
            event_id=raw["event_id"],
            type=raw["type"],
            zone=raw["zone"],
            subject=raw["subject"],
            quantity=raw["quantity"],
            generation=raw["generation"],
            attachment_id=raw.get("attachment_id"),
            transfer_id=raw.get("transfer_id"),
            counterpart_zone=raw.get("counterpart_zone"),
            origin_event_id=raw.get("origin_event_id"),
        )


@dataclass
class Lot:
    """A distinguishable quantity of material held at one zone.

    A transfer inbound creates a new lot rather than merging into the
    destination's original intake, so withdrawing the original intake leaves
    transferred-in pieces untouched.
    """

    lot_id: str
    zone: str
    subject: str
    generation: int
    quantity: int
    remaining: int
    attachment_id: Optional[str] = None
    source_transfer_id: Optional[str] = None


class InventoryLedger:
    """Append-only inventory ledger with replay-derived balances."""

    def __init__(self, attachments: Optional[AttachmentStore] = None):
        self.attachments = attachments if attachments is not None else AttachmentStore()
        self.events: list[LedgerEvent] = []
        self._seen: set[str] = set()
        self._generations: dict[tuple[str, str], int] = {}
        self._lots: dict[str, Lot] = {}
        self._transfer_legs: dict[str, set[str]] = {}
        self._transfers_applied: set[str] = set()

    # ------------------------------------------------------------------ core

    def _next_generation(self, zone: str, subject: str) -> int:
        key = (zone, subject)
        self._generations[key] = self._generations.get(key, 0) + 1
        return self._generations[key]

    def _append(self, event: LedgerEvent) -> LedgerEvent:
        self._seen.add(event.event_id)
        self.events.append(event)
        return event

    @staticmethod
    def _find(events: list[LedgerEvent], event_id: str) -> LedgerEvent:
        return next(event for event in events if event.event_id == event_id)

    def record_intake(
        self,
        zone: str,
        subject: str,
        quantity: int,
        slip_id: str,
        body: Optional[bytes] = None,
        attachment_id: Optional[str] = None,
        _strict: bool = True,
    ) -> LedgerEvent:
        """Record an original intake slip.

        Either a raw attachment ``body`` (stored once, content-addressed) or
        an existing ``attachment_id`` may be supplied.  Re-posting a slip id
        that was already recorded is a no-op, even after it has been
        withdrawn: the retired balance never revives.
        """
        if quantity <= 0:
            raise LedgerError("Intake quantity must be positive.")
        if slip_id in self._seen:
            return self._find(self.events, slip_id)
        if body is not None:
            attachment_id = self.attachments.put(body)
        elif (
            _strict
            and attachment_id is not None
            and attachment_id not in self.attachments
        ):
            raise LedgerError(f"Unknown attachment id: {attachment_id!r}.")
        event = self._append(
            LedgerEvent(
                event_id=slip_id,
                type=EVENT_INTAKE,
                zone=zone,
                subject=subject,
                quantity=quantity,
                generation=self._next_generation(zone, subject),
                attachment_id=attachment_id,
            )
        )
        self._lots[slip_id] = Lot(
            lot_id=slip_id,
            zone=zone,
            subject=subject,
            generation=event.generation,
            quantity=quantity,
            remaining=quantity,
            attachment_id=attachment_id,
        )
        return event

    def record_withdrawal(
        self,
        zone: str,
        subject: str,
        slip_id: str,
        origin_slip_id: str,
        quantity: Optional[int] = None,
    ) -> LedgerEvent:
        """Withdraw (part of) a previously recorded intake lot.

        Withdrawals target the actual intake slip by id, so an inbound
        transfer lot is never touched by withdrawing a zone's original
        intake.  Re-posting the same withdrawal slip is a no-op.
        """
        if slip_id in self._seen:
            return self._find(self.events, slip_id)
        lot = self._lots.get(origin_slip_id)
        if lot is None:
            raise LedgerError(f"Unknown intake slip {origin_slip_id!r}.")
        if lot.zone != zone or lot.subject != subject:
            raise LedgerError(
                f"Intake slip {origin_slip_id!r} does not belong to "
                f"{zone!r}/{subject!r}."
            )
        if quantity is None:
            quantity = lot.remaining
        if quantity <= 0:
            raise LedgerError("Withdrawal quantity must be positive.")
        if quantity > lot.remaining:
            raise LedgerError(
                f"Cannot withdraw {quantity} from lot {origin_slip_id!r}; "
                f"only {lot.remaining} remain."
            )
        event = self._append(
            LedgerEvent(
                event_id=slip_id,
                type=EVENT_WITHDRAWAL,
                zone=zone,
                subject=subject,
                quantity=quantity,
                generation=self._next_generation(zone, subject),
                origin_event_id=origin_slip_id,
            )
        )
        lot.remaining -= quantity
        return event

    def record_transfer_leg(
        self,
        transfer_id: str,
        source_zone: str,
        destination_zone: str,
        subject: str,
        quantity: int,
        leg: str,
        _strict: bool = True,
    ) -> LedgerEvent:
        """Record one declaration of a transfer work order.

        ``leg`` is ``"out"`` (the source warehouse's outbound declaration) or
        ``"in"`` (the destination's inbound declaration).  Published balances
        do not move until both legs have arrived; the second arrival applies
        both legs atomically.  Redelivering either leg is a no-op.
        """
        if quantity <= 0:
            raise LedgerError("Transfer quantity must be positive.")
        if leg not in ("out", "in"):
            raise LedgerError("Transfer leg must be 'out' or 'in'.")
        event_type = EVENT_TRANSFER_OUT if leg == "out" else EVENT_TRANSFER_IN
        zone = source_zone if leg == "out" else destination_zone
        counterpart = destination_zone if leg == "out" else source_zone
        event_id = f"{transfer_id}:{leg}"
        if event_id in self._seen:
            return self._find(self.events, event_id)
        counterpart_leg = "in" if leg == "out" else "out"
        will_complete = counterpart_leg in self._transfer_legs.get(transfer_id, set())
        if (
            _strict
            and will_complete
            and transfer_id not in self._transfers_applied
        ):
            available = self.balance(source_zone, subject)
            if available < quantity:
                raise LedgerError(
                    f"Cannot transfer {quantity} from {source_zone!r}; only "
                    f"{available} of {subject!r} available."
                )
        event = self._append(
            LedgerEvent(
                event_id=event_id,
                type=event_type,
                zone=zone,
                subject=subject,
                quantity=quantity,
                generation=self._next_generation(zone, subject),
                transfer_id=transfer_id,
                counterpart_zone=counterpart,
            )
        )
        self._transfer_legs.setdefault(transfer_id, set()).add(leg)
        self._apply_transfer_if_complete(
            transfer_id, source_zone, destination_zone, subject
        )
        return event

    def _apply_transfer_if_complete(
        self, transfer_id, source_zone, destination_zone, subject
    ):
        legs = self._transfer_legs.get(transfer_id, set())
        if transfer_id in self._transfers_applied or legs != {"out", "in"}:
            return
        quantity = max(
            event.quantity
            for event in self.events
            if event.transfer_id == transfer_id
        )
        # Recording-time validation already guaranteed sufficient stock; during
        # a replay the trusted log is simply re-applied rather than re-validated.
        remaining = quantity
        for lot in sorted(
            (
                lot
                for lot in self._lots.values()
                if lot.zone == source_zone
                and lot.subject == subject
                and lot.remaining > 0
            ),
            key=lambda lot: lot.generation,
        ):
            take = min(remaining, lot.remaining)
            lot.remaining -= take
            remaining -= take
            if remaining == 0:
                break
        if remaining != 0:
            raise LedgerError(
                f"Inconsistent log: transfer {transfer_id!r} could not be fully "
                f"applied to {source_zone!r}/{subject!r}."
            )
        inbound_event = next(
            event
            for event in self.events
            if event.transfer_id == transfer_id and event.type == EVENT_TRANSFER_IN
        )
        lot_id = f"{transfer_id}:inbound"
        self._lots[lot_id] = Lot(
            lot_id=lot_id,
            zone=destination_zone,
            subject=subject,
            generation=inbound_event.generation,
            quantity=quantity,
            remaining=quantity,
            source_transfer_id=transfer_id,
        )
        self._transfers_applied.add(transfer_id)

    # --------------------------------------------------------------- queries

    def balance(self, zone: str, subject: str) -> int:
        """Published balance, derived from the active lots in the event log."""
        return sum(
            lot.remaining
            for lot in self._lots.values()
            if lot.zone == zone and lot.subject == subject
        )

    def balances(self, subject: str) -> dict[str, int]:
        zones = {
            lot.zone
            for lot in self._lots.values()
            if lot.subject == subject
        }
        return {zone: self.balance(zone, subject) for zone in sorted(zones)}

    def lots(self, zone: str, subject: str) -> list[Lot]:
        return [
            lot
            for lot in self._lots.values()
            if lot.zone == zone and lot.subject == subject
        ]

    def transfer_status(self, transfer_id: str) -> set[str]:
        """Recorded legs (``{"out"}``, ``{"in"}`` or ``{"out", "in"}``)."""
        return set(self._transfer_legs.get(transfer_id, set()))

    def is_transfer_applied(self, transfer_id: str) -> bool:
        return transfer_id in self._transfers_applied

    def find_events(
        self,
        zone: Optional[str] = None,
        subject: Optional[str] = None,
        generation: Optional[int] = None,
        type: Optional[str] = None,
    ) -> list[LedgerEvent]:
        """Look facts back by zone, subject, actual object generation, type."""
        return [
            event
            for event in self.events
            if (zone is None or event.zone == zone)
            and (subject is None or event.subject == subject)
            and (generation is None or event.generation == generation)
            and (type is None or event.type == type)
        ]

    def attachment_for(self, event: LedgerEvent) -> Optional[bytes]:
        if event.attachment_id is None:
            return None
        return self.attachments.get(event.attachment_id)

    # ------------------------------------------------------------- replay/io

    @classmethod
    def from_events(
        cls,
        events: list[LedgerEvent],
        attachments: Optional[AttachmentStore] = None,
    ) -> "InventoryLedger":
        """Rebuild a ledger by replaying its event log."""
        ledger = cls(attachments=attachments)
        for event in events:
            if event.type == EVENT_INTAKE:
                ledger.record_intake(
                    zone=event.zone,
                    subject=event.subject,
                    quantity=event.quantity,
                    slip_id=event.event_id,
                    attachment_id=event.attachment_id,
                    _strict=False,
                )
            elif event.type == EVENT_WITHDRAWAL:
                ledger.record_withdrawal(
                    zone=event.zone,
                    subject=event.subject,
                    slip_id=event.event_id,
                    origin_slip_id=event.origin_event_id,
                    quantity=event.quantity,
                )
            elif event.type in TRANSFER_EVENTS:
                leg = "out" if event.type == EVENT_TRANSFER_OUT else "in"
                source_zone = (
                    event.zone if leg == "out" else event.counterpart_zone
                )
                destination_zone = (
                    event.counterpart_zone if leg == "out" else event.zone
                )
                ledger.record_transfer_leg(
                    transfer_id=event.transfer_id,
                    source_zone=source_zone,
                    destination_zone=destination_zone,
                    subject=event.subject,
                    quantity=event.quantity,
                    leg=leg,
                    _strict=False,
                )
            else:
                raise LedgerError(f"Unknown event type {event.type!r}.")
        return ledger


class LedgerArchive:
    """JSON archive of a ledger and its single-copy attachment bodies."""

    VERSION = 1

    @staticmethod
    def serialize(ledger: InventoryLedger) -> dict:
        return {
            "version": LedgerArchive.VERSION,
            "events": [event.to_dict() for event in ledger.events],
            "attachments": ledger.attachments.to_dict(),
        }

    @staticmethod
    def deserialize(raw: dict) -> InventoryLedger:
        if raw.get("version") != LedgerArchive.VERSION:
            raise LedgerError(
                f"Unsupported archive version: {raw.get('version')!r}."
            )
        attachments = AttachmentStore.from_dict(raw.get("attachments", {}))
        events = [LedgerEvent.from_dict(item) for item in raw.get("events", [])]
        return InventoryLedger.from_events(events, attachments=attachments)

    @staticmethod
    def save(ledger: InventoryLedger, path: str) -> None:
        directory = os.path.dirname(os.path.abspath(path))
        fd, tmp_path = tempfile.mkstemp(prefix=".ledger-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(LedgerArchive.serialize(ledger), handle, indent=2)
            os.replace(tmp_path, path)
        except BaseException:
            os.unlink(tmp_path)
            raise

    @staticmethod
    def open(path: str) -> InventoryLedger:
        with open(path, encoding="utf-8") as handle:
            return LedgerArchive.deserialize(json.load(handle))
