"""Temporal resolution of a delivery fact to a historical station.

The retired write side stored only a station *name* and a date.  A name is
not an identity: two stations can legitimately carry the same name while
their ``station_name_history`` intervals overlap.  This module turns
``(name, occurred_at)`` into at most one station, and records why.

Rules, in order:

* An applied correction is decisive inside its interval.  If the corrections
  covering a fact name exactly one station it is provable; if they disagree
  the fact stays ambiguous.  ``handover`` corrections repair overlapping
  names, ``interval`` corrections reassign a bounded segment.
* Otherwise the historical name intervals decide.  Exactly one distinct
  station means bound; none means there is no evidence yet; more than one
  means the fact is ambiguous.

The current station name is never consulted.  That is the defect this ledger
undoes: historical items were all attached to whichever station currently
holds the name.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa

from .constants import (
    AMBIGUOUS,
    BOUND,
    NO_EVIDENCE,
    RESOLVED_BY_BACKFILL,
)
from .tables import correction
from .tables import station_name_history


@dataclass(frozen=True)
class Evidence:
    """Name-history and correction rows relevant to a name."""

    history: tuple[dict, ...]
    corrections: tuple[dict, ...]


@dataclass(frozen=True)
class Resolution:
    station_id: int | None
    state: str
    evidence_count: int
    resolved_by: str

    @property
    def is_bound(self) -> bool:
        return self.state == BOUND


_HISTORY_COLUMNS = (
    station_name_history.c.station_id,
    station_name_history.c.valid_from,
    station_name_history.c.valid_to,
)

_CORRECTION_COLUMNS = (
    correction.c.station_id,
    correction.c.interval_start,
    correction.c.interval_end,
)


def _covers(moment, row_start, row_end) -> bool:
    """True when ``moment`` falls in the half-open ``[row_start, row_end)``."""
    if row_start > moment:
        return False
    if row_end is None:
        return True
    return row_end > moment


def _overlaps(start, end, row_start, row_end) -> bool:
    """True when ``[row_start, row_end)`` intersects ``[start, end)``."""
    if row_start >= end:
        return False
    if row_end is None:
        return True
    return row_end > start


def load_evidence_any(conn, name: str) -> Evidence:
    """Load all evidence for ``name`` with no time bound.

    Callers that resolve many timestamps for one name load once and reuse the
    result, which keeps a bulk backfill's read volume proportional to the
    number of distinct names rather than the number of facts.
    """
    history = conn.execute(
        sa.select(*_HISTORY_COLUMNS).where(
            station_name_history.c.name == name
        )
    ).mappings().all()
    corrections = conn.execute(
        sa.select(*_CORRECTION_COLUMNS).where(
            correction.c.name == name,
            correction.c.applied.is_(True),
        )
    ).mappings().all()
    return Evidence(tuple(history), tuple(corrections))


def load_evidence(conn, name: str, start, end) -> Evidence:
    """Load evidence for ``name`` overlapping the half-open ``[start, end)``."""
    history = conn.execute(
        sa.select(*_HISTORY_COLUMNS).where(
            station_name_history.c.name == name,
            station_name_history.c.valid_from < end,
            sa.or_(
                station_name_history.c.valid_to.is_(None),
                station_name_history.c.valid_to > start,
            ),
        )
    ).mappings().all()
    corrections = conn.execute(
        sa.select(*_CORRECTION_COLUMNS).where(
            correction.c.name == name,
            correction.c.applied.is_(True),
            correction.c.interval_start < end,
            sa.or_(
                correction.c.interval_end.is_(None),
                correction.c.interval_end > start,
            ),
        )
    ).mappings().all()
    return Evidence(tuple(history), tuple(corrections))


def resolve_in_memory(occurred_at, evidence: Evidence) -> Resolution:
    """Resolve one timestamp against pre-loaded evidence."""
    covering_history = [
        row
        for row in evidence.history
        if _covers(occurred_at, row["valid_from"], row["valid_to"])
    ]
    covering_corrections = [
        row
        for row in evidence.corrections
        if _covers(
            occurred_at, row["interval_start"], row["interval_end"]
        )
    ]

    evidence_count = len(covering_history) + len(covering_corrections)

    correction_stations = {row["station_id"] for row in covering_corrections}
    if correction_stations:
        if len(correction_stations) == 1:
            return Resolution(
                next(iter(correction_stations)),
                BOUND,
                evidence_count,
                RESOLVED_BY_BACKFILL,
            )
        return Resolution(
            None, AMBIGUOUS, evidence_count, RESOLVED_BY_BACKFILL
        )

    history_stations = {row["station_id"] for row in covering_history}
    if len(history_stations) == 1:
        return Resolution(
            next(iter(history_stations)),
            BOUND,
            evidence_count,
            RESOLVED_BY_BACKFILL,
        )
    if not history_stations:
        return Resolution(None, NO_EVIDENCE, 0, RESOLVED_BY_BACKFILL)
    return Resolution(None, AMBIGUOUS, evidence_count, RESOLVED_BY_BACKFILL)


def resolve(conn, name: str, occurred_at) -> Resolution:
    """Resolve a single ``(name, timestamp)`` pair."""
    evidence = load_evidence(conn, name, occurred_at, occurred_at)
    return resolve_in_memory(occurred_at, evidence)
