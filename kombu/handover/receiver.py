"""Receive items from both routes during a subscription handover.

The receiver applies one rule per incoming item:

1. Record the real route delivery, keyed by its transport signature.
   Replaying the same signature is idempotent, so a route that resumes
   after a crash cannot double-settle a revision.
2. If the revision was already settled, report a duplicate.  Coverage may
   also mention it, but having been delivered once is the stronger fact.
3. If an explicit retraction lists it, report it retracted and do not
   settle it.  An ACK never reaches this step.
4. If a full manifest covers that revision, do nothing more.  Coverage is
   *per party* and bounded by version: a party the manifest never
   mentions, or a version above the covered bound, still needs a business
   delivery.
5. Otherwise settle the revision once.

The receiver never stops one route because of what the other route says.
The transition ends when the caller decides to close it, not when a
barrier is seen.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .ledger import (
    COVERED,
    DUPLICATE,
    RETRACTED,
    SETTLED,
    Delivery,
    HandoverLedger,
    Outcome,
    Position,
    Route,
    Settlement,
)

__all__ = ['HandoverReceiver', 'Received']


@dataclass(frozen=True)
class Received:
    """The result of processing one incoming item."""

    delivery: Delivery
    outcome: Outcome
    settlement: Settlement | None = None
    position: Position | None = None
    replayed: bool = False

    @property
    def settled(self) -> bool:
        return self.outcome is SETTLED

    @property
    def delivered(self) -> bool:
        """Whether the item reached the business receiver."""
        return self.settlement is not None


class HandoverReceiver:
    """Feed route items into a :class:`~kombu.handover.HandoverLedger`."""

    def __init__(self, ledger: HandoverLedger) -> None:
        self.ledger = ledger

    def receive(
        self,
        route: str,
        signature: str,
        party: str,
        version: int,
        payload: Any = None,
        *,
        received_at: str | None = None,
        confirm_position: bool = True,
    ) -> Received:
        """Process one item from *route*.

        ``confirm_position`` records the route position for this delivery,
        which is how a restart knows how far each route got.
        """
        delivery, inserted = self.ledger.add_delivery(
            route, signature, party, version, payload, received_at,
        )

        outcome: Outcome
        settlement: Settlement | None = None
        existing = self.ledger.settlement(party, version)
        if self.ledger.is_retracted(party, version):
            outcome = RETRACTED
        elif existing is not None:
            # Already delivered to the business receiver.  Coverage may also
            # mention it, but the fact that matters is that it settled once.
            outcome = DUPLICATE
            settlement = existing
        elif self.ledger.covered(party, version):
            outcome = COVERED
        else:
            settlement, created = self.ledger.settle(
                party, version, delivery.delivery_id, received_at)
            outcome = SETTLED if created else DUPLICATE

        position = None
        if confirm_position:
            position = self.ledger.record_position(delivery, received_at)

        return Received(
            delivery=delivery,
            outcome=outcome,
            settlement=settlement,
            position=position,
            replayed=not inserted,
        )

    def ack(self, route: str, signature: str,
            acked_at: str | None = None) -> dict[str, Any]:
        """Acknowledge a transport signature without changing coverage."""
        return self.ledger.ack(route, signature, acked_at)

    # -- intake ports -------------------------------------------------
    def receive_from_old(self, signature: str, party: str, version: int,
                         payload: Any = None, **kwargs: Any) -> Received:
        """Receive one item on the legacy route."""
        return self.receive(
            Route.OLD.value, signature, party, version, payload, **kwargs)

    def receive_from_new(self, signature: str, party: str, version: int,
                         payload: Any = None, **kwargs: Any) -> Received:
        """Receive one item on the replacement route."""
        return self.receive(
            Route.NEW.value, signature, party, version, payload, **kwargs)

    def intake_open(self, route: str) -> bool:
        """Whether an intake port accepts items during the transition."""
        return route in {member.value for member in Route}

    # -- transition status -------------------------------------------
    def open_routes(self) -> tuple[str, ...]:
        """Both intake routes stay usable for the whole transition."""
        return (Route.OLD.value, Route.NEW.value)

    def next_old_after(self, signature: str) -> str | None:
        """Return the recorded successor of *signature* on the old route."""
        positions = self.ledger.positions(Route.OLD.value)
        for current, following in zip(positions, positions[1:]):
            if current.signature == signature:
                return following.signature
        return None
