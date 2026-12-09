"""Shift capacity reconciliation for shared (borrowed) workstations.

A spare workstation can be borrowed by more than one production line. The
roster may reserve it for several lines at once and the same capacity must not
be counted twice, while the real borrow tickets carry check-in, early return
and approval corrections. Prometheus counters and busy gauges can only confirm
that a workstation was actually working; attributing the output still requires
a valid borrow ticket for the current shift.

The reconciliation distinguishes four piece states:

* ``planned``    -- rostered, but no valid borrow ticket supports the work;
* ``effective``  -- one valid borrow covers the piece and work is observed;
* ``pending``    -- two or more valid borrows overlap, awaiting attribution;
* ``unobserved`` -- the work cannot be confirmed (collection gap or idle).

Pivots, exports and per-shift drill-downs are all built from one immutable
:class:`LedgerView`, so every report consumes the same version of the real
tickets and the same scraped evidence.
"""

import csv
from dataclasses import dataclass, replace
from enum import Enum
import io
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple


def hm(hour: int, minute: int = 0) -> int:
    """Return a clock time as minutes since midnight."""
    return hour * 60 + minute


class PieceStatus(str, Enum):
    """Attribution state of a capacity piece."""

    PLANNED = "planned"
    EFFECTIVE = "effective"
    PENDING = "pending"
    UNOBSERVED = "unobserved"


@dataclass(frozen=True)
class Ticket:
    """A borrow ticket reserving a workstation for one production line.

    Times are minutes since midnight. The effective borrow window starts at
    the actual check-in and ends at the return receipt when either exists.
    """

    id: str
    station: str
    line: str
    start: int
    end: int
    sign_in_at: Optional[int] = None
    return_at: Optional[int] = None
    approved: bool = True
    shift: str = "day"
    supersedes: Optional[str] = None
    cancelled: bool = False
    registered_version: int = 0

    @property
    def effective_start(self) -> int:
        return self.sign_in_at if self.sign_in_at is not None else self.start

    @property
    def effective_end(self) -> int:
        return self.return_at if self.return_at is not None else self.end

    def covers(self, at: int) -> bool:
        return self.effective_start <= at < self.effective_end


@dataclass(frozen=True)
class RosterEntry:
    """A planned borrow recorded on the shift roster."""

    station: str
    line: str
    start: int
    end: int
    shift: str = "day"

    def covers(self, at: int) -> bool:
        return self.start <= at < self.end


@dataclass(frozen=True)
class CapacityPiece:
    """One unit of capacity produced at a workstation at a given time."""

    station: str
    at: int
    amount: int = 1
    shift: str = "day"
    id: Optional[str] = None


@dataclass(frozen=True)
class Observation:
    """One Prometheus scrape of a workstation.

    ``busy`` is the in-progress gauge and ``counter`` the monotonic work
    counter. A scrape confirms work when the gauge is busy or the counter
    increased relative to the previous scrape.
    """

    station: str
    at: int
    busy: bool
    counter: int


@dataclass(frozen=True)
class PieceAttribution:
    """The classification of a single capacity piece."""

    piece: CapacityPiece
    status: PieceStatus
    owner: Optional[str]
    candidate_lines: Tuple[str, ...]
    observed: Optional[bool]
    version: int


@dataclass(frozen=True)
class LedgerView:
    """Immutable set of active tickets as of one ledger version.

    The mappings are read-only proxies. Per-station indexes let a drill-down
    read one workstation's plans and actuals directly, without re-scanning the
    whole factory.
    """

    version: int
    tickets: Mapping[str, Ticket]
    by_station: Mapping[str, Tuple[Ticket, ...]]

    def active_for(self, station: str) -> Tuple[Ticket, ...]:
        return self.by_station.get(station, ())

    def covering(self, station: str, at: int, shift: str = "day") -> List[Ticket]:
        return [
            ticket
            for ticket in self.active_for(station)
            if ticket.shift == shift and ticket.covers(at)
        ]


class BorrowLedger:
    """Versioned store of real borrow tickets.

    Only genuinely new ticket ids grow the ledger. Re-submitting a ticket
    (a duplicated return receipt or a second page listing the same form) is
    idempotent and never adds a second entry.
    """

    def __init__(self) -> None:
        self._tickets: Dict[str, Ticket] = {}
        self._history: Dict[str, List[Ticket]] = {}
        self._new_ticket_ids: Set[str] = set()
        self._version = 0
        self._views: Dict[int, LedgerView] = {}
        self._snapshot()

    @property
    def version(self) -> int:
        return self._version

    def view(self, version: Optional[int] = None) -> LedgerView:
        if version is None:
            version = self._version
        return self._views[version]

    @property
    def current_view(self) -> LedgerView:
        return self.view(self._version)

    def total_new_tickets(self) -> int:
        """Number of distinct, genuinely new tickets ever registered."""
        return len(self._new_ticket_ids)

    def get(self, ticket_id: str) -> Ticket:
        return self._tickets[ticket_id]

    def history(self, ticket_id: str) -> List[Ticket]:
        return list(self._history[ticket_id])

    def register(self, ticket: Ticket) -> Ticket:
        """Register a ticket, deduplicating repeated submissions by id."""
        existing = self._tickets.get(ticket.id)
        if existing is not None:
            return existing
        stored = replace(ticket, registered_version=self._version + 1)
        self._tickets[ticket.id] = stored
        self._history.setdefault(ticket.id, []).append(stored)
        self._new_ticket_ids.add(ticket.id)
        self._snapshot()
        return stored

    def amend(
        self,
        old_id: str,
        new_id: str,
        *,
        sign_in_at: Optional[int] = None,
        return_at: Optional[int] = None,
        approved: Optional[bool] = None,
        cancelled: Optional[bool] = None,
    ) -> Ticket:
        """File a corrected ticket that supersedes a previously filed one.

        A parameter left as ``None`` preserves the value from the original
        ticket, so callers only state the fields the correction changes.
        """
        old = self._tickets[old_id]
        corrected = replace(
            old,
            id=new_id,
            supersedes=old_id,
            sign_in_at=old.sign_in_at if sign_in_at is None else sign_in_at,
            return_at=old.return_at if return_at is None else return_at,
            approved=old.approved if approved is None else approved,
            cancelled=old.cancelled if cancelled is None else cancelled,
        )
        return self.register(corrected)

    def return_ticket(self, ticket_id: str, at: int) -> Ticket:
        """Record a return receipt. Repeated receipts do nothing."""
        current = self._tickets[ticket_id]
        if current.return_at is not None:
            return current
        returned = replace(current, return_at=at)
        self._tickets[ticket_id] = returned
        self._history[ticket_id].append(returned)
        self._snapshot()
        return returned

    def cancel(self, ticket_id: str) -> Ticket:
        current = self._tickets[ticket_id]
        if current.cancelled:
            return current
        cancelled = replace(current, cancelled=True)
        self._tickets[ticket_id] = cancelled
        self._history[ticket_id].append(cancelled)
        self._snapshot()
        return cancelled

    def _snapshot(self) -> None:
        self._version += 1
        superseded = {
            ticket.supersedes
            for ticket in self._tickets.values()
            if ticket.supersedes is not None
        }
        active: Dict[str, Ticket] = {}
        by_station: Dict[str, List[Ticket]] = {}
        for ticket in self._tickets.values():
            if not ticket.approved or ticket.cancelled or ticket.id in superseded:
                continue
            active[ticket.id] = ticket
            by_station.setdefault(ticket.station, []).append(ticket)
        frozen_index = {
            station: tuple(sorted(tickets, key=lambda item: item.effective_start))
            for station, tickets in by_station.items()
        }
        self._views[self._version] = LedgerView(
            version=self._version,
            tickets=MappingProxyType(dict(active)),
            by_station=MappingProxyType(frozen_index),
        )


class ObservationLog:
    """Scraped Prometheus evidence, kept per workstation.

    Each scrape covers a half-open interval ending at the next scrape. A gap
    window marks where collection stopped, so times past the last scrape are
    reported as unobserved rather than silently assumed idle.
    """

    def __init__(self) -> None:
        self._observations: Dict[str, List[Observation]] = {}
        self._gaps: Dict[str, Tuple[Tuple[int, Optional[int]], ...]] = {}

    def record(self, station: str, at: int, busy: bool, counter: int) -> None:
        observations = self._observations.setdefault(station, [])
        observations.append(Observation(station, at, busy, counter))
        observations.sort(key=lambda observation: observation.at)

    def mark_gap(
        self, station: str, start: int, end: Optional[int] = None
    ) -> None:
        """Record a collection gap, half-open until ``end`` or open-ended."""
        gaps = list(self._gaps.get(station, ()))
        gaps.append((start, end))
        self._gaps[station] = tuple(gaps)

    def coverage(self, station: str, at: int) -> Optional[bool]:
        """Return whether work is confirmed at ``at``.

        ``True``  -- a covering scrape shows busy or a counter increase;
        ``False`` -- a covering scrape shows the workstation idle;
        ``None``  -- no scrape covers the time (collection stopped/gap), so
        the workstation must be reported as unobserved, never as idle.
        """
        for gap_start, gap_end in self._gaps.get(station, ()):
            if gap_start <= at and (gap_end is None or at < gap_end):
                return None
        observations = self._observations.get(station)
        if not observations:
            return None
        for index, observation in enumerate(observations):
            if observation.at > at:
                return None
            next_observation = (
                observations[index + 1] if index + 1 < len(observations) else None
            )
            if next_observation is None or at < next_observation.at:
                previous_counter = (
                    observations[index - 1].counter if index > 0 else 0
                )
                return bool(
                    observation.busy or observation.counter > previous_counter
                )
        return None


class Reconciliation:
    """Single source of truth for pivots, exports and shift drill-downs."""

    def __init__(
        self,
        view: LedgerView,
        pieces: Sequence[CapacityPiece],
        observations: ObservationLog,
        roster: Sequence[RosterEntry] = (),
    ) -> None:
        self.view = view
        self._observations = observations
        self._roster = tuple(roster)
        self._attributions = tuple(
            self._classify(piece) for piece in pieces
        )

    def attributions(self) -> Tuple[PieceAttribution, ...]:
        return self._attributions

    def _roster_lines(self, piece: CapacityPiece) -> List[str]:
        return [
            entry.line
            for entry in self._roster
            if entry.station == piece.station
            and entry.shift == piece.shift
            and entry.covers(piece.at)
        ]

    def _classify(self, piece: CapacityPiece) -> PieceAttribution:
        candidates = self.view.covering(
            piece.station, piece.at, piece.shift
        )
        coverage = self._observations.coverage(piece.station, piece.at)
        if len(candidates) > 1:
            return PieceAttribution(
                piece=piece,
                status=PieceStatus.PENDING,
                owner=None,
                candidate_lines=tuple(
                    sorted(ticket.line for ticket in candidates)
                ),
                observed=coverage,
                version=self.view.version,
            )
        if len(candidates) == 1:
            owner = candidates[0].line
            if coverage is True:
                status = PieceStatus.EFFECTIVE
            else:
                status = PieceStatus.UNOBSERVED
            return PieceAttribution(
                piece=piece,
                status=status,
                owner=owner,
                candidate_lines=(owner,),
                observed=coverage,
                version=self.view.version,
            )
        roster_lines = self._roster_lines(piece)
        if roster_lines:
            return PieceAttribution(
                piece=piece,
                status=PieceStatus.PLANNED,
                owner=None,
                candidate_lines=tuple(sorted(roster_lines)),
                observed=coverage,
                version=self.view.version,
            )
        return PieceAttribution(
            piece=piece,
            status=PieceStatus.UNOBSERVED,
            owner=None,
            candidate_lines=(),
            observed=coverage,
            version=self.view.version,
        )

    def pivot(self) -> Dict[str, Dict[PieceStatus, Dict[str, int]]]:
        """Count pieces and amounts per workstation and status."""
        result: Dict[str, Dict[PieceStatus, Dict[str, int]]] = {}
        for attribution in self._attributions:
            station = attribution.piece.station
            bucket = result.setdefault(
                station,
                {
                    status: {"pieces": 0, "amount": 0}
                    for status in PieceStatus
                },
            )
            bucket[attribution.status]["pieces"] += 1
            bucket[attribution.status]["amount"] += attribution.piece.amount
        return result

    def effective_by_line(self) -> Dict[Tuple[str, str], int]:
        """Effective actual amount attributed to each (station, line)."""
        result: Dict[Tuple[str, str], int] = {}
        for attribution in self._attributions:
            if (
                attribution.status == PieceStatus.EFFECTIVE
                and attribution.owner is not None
            ):
                key = (attribution.piece.station, attribution.owner)
                result[key] = result.get(key, 0) + attribution.piece.amount
        return result

    def drilldown(
        self, station: str, shift: Optional[str] = None
    ) -> Tuple[PieceAttribution, ...]:
        """All attributions for one workstation and, optionally, one shift."""
        return tuple(
            attribution
            for attribution in self._attributions
            if attribution.piece.station == station
            and (shift is None or attribution.piece.shift == shift)
        )

    def export_rows(self) -> List[Dict[str, str]]:
        """Flat records sharing the exact data used by the pivot."""
        rows: List[Dict[str, str]] = []
        for attribution in self._attributions:
            piece = attribution.piece
            rows.append(
                {
                    "version": str(attribution.version),
                    "station": piece.station,
                    "shift": piece.shift,
                    "at": str(piece.at),
                    "amount": str(piece.amount),
                    "status": attribution.status.value,
                    "owner": attribution.owner or "",
                    "candidate_lines": "|".join(attribution.candidate_lines),
                    "observed": ""
                    if attribution.observed is None
                    else str(attribution.observed),
                }
            )
        return rows

    def export_csv(self) -> str:
        rows = self.export_rows()
        buffer = io.StringIO()
        if rows:
            writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return buffer.getvalue()

    def daily_report(
        self, station: str, times: Sequence[int]
    ) -> List[Dict[str, object]]:
        """Report each time slot without hiding collection gaps as idle."""
        report: List[Dict[str, object]] = []
        for at in times:
            coverage = self._observations.coverage(station, at)
            if coverage is None:
                state = "unobserved"
            elif coverage:
                state = "busy"
            else:
                state = "idle"
            covering = self.view.covering(station, at)
            owner: Optional[str]
            if len(covering) == 1:
                owner = covering[0].line
            else:
                owner = None
            report.append(
                {
                    "at": at,
                    "state": state,
                    "owner": owner,
                    "contested": len(covering) > 1,
                }
            )
        return report
