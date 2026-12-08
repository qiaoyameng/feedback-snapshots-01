"""Domain model for the step-level monthly ledger.

Money lives on two levels:

* an **activity** (``activity_id``) is what the legacy finance system knows,
  carrying one two-decimal total;
* an activity is split into **steps** (工步, e.g. ``X``/``Y``/``Z``) whose
  cent-quantiles are fixed by approval-table issuances.

Every state change is an immutable, append-only :class:`Event`.  The ledger
state is whatever a left fold of these events produces, so replaying the log
always reconstructs the same books.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .decimals import ZERO

LEGACY_STEP = "MAIN"
MONTH_FMT = "%Y-%m"


@dataclass(frozen=True)
class StepShare:
    """One approved step and its cent-quantile amount."""

    step: str
    amount: Decimal


@dataclass(frozen=True)
class Event:
    """Base event.

    ``event_id`` is the stable identity used for idempotent delivery: a second
    copy of the same issuance (for example after a publish interruption) is
    never applied twice.  ``seq`` is assigned by the store when appended and is
    ``None`` on freshly built events.
    """

    event_id: str
    activity_id: str
    kind: str
    month: str
    seq: int | None = None


@dataclass(frozen=True)
class LegacyIssueEvent(Event):
    """Old-contract issuance: one activity total on a single implicit step."""

    amount: Decimal = ZERO


@dataclass(frozen=True)
class ApprovalIssueEvent(Event):
    """New-contract initial issuance with explicit per-step quantiles."""

    shares: tuple[StepShare, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ResignEvent(Event):
    """Approval quantile update: every step of the month is re-signed."""

    shares: tuple[StepShare, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ReissueEvent(Event):
    """Second delivery after an interrupted publish.

    It replaces the full step set of the month; delivery itself stays
    idempotent through ``event_id``.
    """

    shares: tuple[StepShare, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class MoveMonthEvent(Event):
    """Move steps to another execution month.

    Amounts and step identity are preserved; only the month bucket changes.
    """

    steps: tuple[str, ...] = field(default_factory=tuple)
    target_month: str = ""


@dataclass(frozen=True)
class RefundEvent(Event):
    """Partial or full refund, attributed at step level."""

    shares: tuple[StepShare, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CorrectionEvent(Event):
    """Late correction that re-signs every step quantile of a month.

    ``target_month`` may be older than the recording ``month``: a correction
    arriving in the current period can still rewrite an already published
    historical month.
    """

    target_month: str = ""
    shares: tuple[StepShare, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PublishedSnapshot:
    """Frozen view of a month at publish time."""

    month: str
    seq: int
    positions: dict[str, dict[str, Decimal]]
