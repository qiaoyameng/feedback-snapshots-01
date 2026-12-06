"""Domain model for the three-subscription dispatch scenario.

The model deliberately separates three questions that the incident conflated:

1. Was a real request issued (and therefore site quota consumed)?
2. Was a complete representation obtained (well-formed, non-bozo parse)?
3. Can "zero entries" be confirmed as a genuinely empty feed?

Only a *complete, non-bozo* feed with zero entries answers the third question
with "yes".
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Parse outcome kinds (derived from the real feedparser result)
# ---------------------------------------------------------------------------

CONFIRMED_EMPTY = "confirmed_empty"
FEED_OK = "feed_ok"
INTERRUPTED = "interrupted"  # headers/partial body arrived, transfer/parse broke
TRANSPORT_FAILURE = "transport_failure"  # no usable response (connection error)
HTTP_ERROR = "http_error"  # response with an error status code

SUCCESS_KINDS = frozenset({CONFIRMED_EMPTY, FEED_OK})
RETRYABLE_KINDS = frozenset({INTERRUPTED, TRANSPORT_FAILURE, HTTP_ERROR})

# ---------------------------------------------------------------------------
# Subscription lifecycle statuses
# ---------------------------------------------------------------------------

PENDING_FIRST = "pending_first"  # never dispatched; waiting for its first seat
AWAITING_SEAT = "awaiting_seat"  # due this tick but tick seat capacity was full
CONFIRMED_EMPTY_STATUS = "confirmed_empty"
OK_STATUS = "ok_with_entries"
INCOMPLETE_STATUS = "incomplete_retry"
FAILED_STATUS = "failed_retry"
BUDGET_WAIT_STATUS = "budget_wait"
COOLDOWN_STATUS = "site_cooldown"

# ---------------------------------------------------------------------------
# Tick skip reasons
# ---------------------------------------------------------------------------

SKIP_SITE_COOLDOWN = "site_cooldown"
SKIP_BUDGET_EXHAUSTED = "budget_exhausted"
SKIP_NO_SEAT = "no_seat"
SKIP_NOT_DUE = "not_due"


@dataclass(frozen=True)
class SubscriptionSpec:
    """Static configuration for one subscribed feed."""

    id: str
    name: str
    url: str
    site: str
    interval: float
    cooldown: float
    initial_due: float
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SubscriptionSpec":
        return cls(**data)


@dataclass
class FetchOutcome:
    """Classification of one real ``feedparser.parse`` call."""

    kind: str
    complete_representation: bool
    empty_confirmed: bool
    bozo: bool = False
    entries: int | None = None
    version: str | None = None
    status: int | None = None
    error_type: str | None = None
    error: str | None = None
    request_issued: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BudgetEntry:
    """One quota ledger line. A charge exists only for an executed dispatch."""

    seq: int
    ts: float
    site: str
    subscription_id: str
    attempt: int
    delta: int
    balance_after: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CallRecord:
    """One actual scheduler task invocation (one ``feedparser.parse`` call)."""

    seq: int
    ts: float
    subscription_id: str
    site: str
    url: str
    attempt: int
    outcome: str
    bozo: bool | None = None
    entries: int | None = None
    version: str | None = None
    status: int | None = None
    error_type: str | None = None
    error: str | None = None
    quota_charged: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SkipRecord:
    """A due-or-not item that the tick did not dispatch."""

    seq: int
    ts: float
    subscription_id: str
    site: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SubscriptionState:
    """Persisted per-subscription progress."""

    id: str
    url: str
    site: str
    interval: float
    cooldown: float
    status: str = PENDING_FIRST
    next_due: float = 0.0
    attempts: int = 0  # dispatch attempts ever (== parse calls)
    confirmed_empty_runs: int = 0
    last_ts: float | None = None
    last_outcome: str | None = None
    last_bozo: bool | None = None
    last_entries: int | None = None
    last_version: str | None = None
    last_status: int | None = None
    last_error_type: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SubscriptionState":
        return cls(**data)


@dataclass
class SiteState:
    """Persisted per-site quota budget and cooldown."""

    site: str
    budget_limit: int
    budget_remaining: int
    cooldown_until: float = 0.0
    calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SiteState":
        return cls(**data)


@dataclass
class TickReport:
    """Result of one scheduler tick."""

    ts: float
    dispatched: list[CallRecord] = field(default_factory=list)
    skipped: list[SkipRecord] = field(default_factory=list)

    @property
    def dispatched_ids(self) -> list[str]:
        return [call.subscription_id for call in self.dispatched]
