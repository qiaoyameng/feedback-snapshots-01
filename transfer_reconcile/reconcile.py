"""Pure reconciliation state machine.

No Tortoise imports live here. :func:`project_all` turns a globally ordered
event stream into every order's current state; the DB layer only persists
events and caches the projection.

Business rules encoded here (see the task narrative):

* A complete regional snapshot is authoritative *coverage* for the region:
  orders still attributed to that region but missing from the snapshot leave
  the current account (order C). Absence is decided while replaying the
  coverage marker, never guessed at ingestion time.
* A snapshot row that omits a field never wipes the stored value. A missing
  destination therefore does **not** clear the destination warehouse (order A
  in the historical East dump), and a missing status keeps the order's
  original status (order B's "status not provided").
* Snapshots never move an order between regions; only an explicit transfer
  revision does.
* A destination is cleared only by a revision that names the order and carries
  clearance permission. Replays change nothing because ingestion
  deduplicates by ``event_uid`` before this layer is reached.
* A revision that merely forgets to mention the destination leaves both the
  destination and the regional attribution untouched.
"""

from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol


class Unset:
    """Sentinel meaning 'the document did not provide this field'."""

    _instance: "Unset | None" = None

    def __new__(cls) -> "Unset":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNSET"


UNSET = Unset()

SNAPSHOT = "snapshot"
SNAPSHOT_COVERAGE = "snapshot_coverage"
REVISION = "revision"


class EventLike(Protocol):
    id: int
    event_uid: str
    order_code: str | None
    doc_type: str
    region: str | None
    seq: int
    arrival_seq: int
    status: str | None
    status_provided: bool
    destination: str | None
    destination_provided: bool
    clear_destination: bool
    can_clear_destination: bool
    payload: dict[str, Any]


@dataclass
class OrderState:
    order_code: str
    is_active: bool = True
    current_region: str | None = None
    status: str | None = None
    destination_warehouse: str | None = None
    pending_destination_review: bool = False
    counted_in_inventory: bool = False
    inventory_region: str | None = None
    covered_by_snapshot: bool = False
    last_event_uid: str | None = None
    evidence: list[str] = field(default_factory=list)

    def recompute_inventory(self) -> None:
        self.counted_in_inventory = (
            self.is_active
            and self.destination_warehouse is not None
            and not self.pending_destination_review
        )
        self.inventory_region = self.current_region if self.counted_in_inventory else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_code": self.order_code,
            "is_active": self.is_active,
            "current_region": self.current_region,
            "status": self.status,
            "destination_warehouse": self.destination_warehouse,
            "pending_destination_review": self.pending_destination_review,
            "counted_in_inventory": self.counted_in_inventory,
            "inventory_region": self.inventory_region,
            "covered_by_snapshot": self.covered_by_snapshot,
            "last_event_uid": self.last_event_uid,
            "evidence": list(self.evidence),
        }


def _apply_row_event(state: OrderState, event: EventLike) -> None:
    state.evidence.append(event.event_uid)
    state.last_event_uid = event.event_uid

    if event.doc_type == SNAPSHOT:
        if state.current_region is None and event.region is not None:
            state.current_region = event.region
        if event.region is not None:
            state.covered_by_snapshot = True
        # Omitted fields are preserved, never overwritten with NULL.
        if event.status_provided:
            state.status = event.status
        if event.destination_provided:
            state.destination_warehouse = event.destination
            state.pending_destination_review = False

    elif event.doc_type == REVISION:
        if event.region is not None:
            state.current_region = event.region
        if event.status_provided:
            state.status = event.status
        if event.clear_destination:
            # Named-order clearance is honoured only when permitted.
            if event.can_clear_destination:
                state.destination_warehouse = None
                state.pending_destination_review = True
        elif event.destination_provided:
            state.destination_warehouse = event.destination
            state.pending_destination_review = False
        # A revision that simply omits the destination changes nothing.

    state.recompute_inventory()


def _apply_coverage(
    states: dict[str, OrderState], event: EventLike
) -> None:
    present = set(event.payload.get("present", ()))
    region = event.region
    for order_code, state in states.items():
        if (
            state.is_active
            and region is not None
            and state.current_region == region
            and order_code not in present
        ):
            state.is_active = False
            state.recompute_inventory()
            state.evidence.append(event.event_uid)
            state.last_event_uid = event.event_uid


def project_all(events: Iterable[EventLike]) -> dict[str, OrderState]:
    """Replay the whole stream and return the current state of every order.

    Events are ordered by business ``seq``; ``arrival_seq`` breaks ties so
    late-arriving old documents settle at their true business position while
    same-sequence arrivals keep their actual ingestion order.
    """
    ordered = sorted(events, key=lambda event: (event.seq, event.arrival_seq, event.id))
    states: dict[str, OrderState] = {}

    for event in ordered:
        if event.doc_type == SNAPSHOT_COVERAGE:
            _apply_coverage(states, event)
            continue

        order_code = event.order_code
        if order_code is None:
            continue
        state = states.get(order_code)
        if state is None:
            state = OrderState(order_code=order_code)
            states[order_code] = state
        _apply_row_event(state, event)

    return states


def project_order(order_code: str, events: Iterable[EventLike]) -> OrderState | None:
    """Convenience wrapper for a single order."""
    return project_all(events).get(order_code)
