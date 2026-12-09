"""Envelope-first routing for CloudEvent alert streams."""

from cloudevents.core.routing.contract import (
    DEFAULT_DESTINATION,
    DISCARD_DESTINATION,
    HIGH,
    LOW,
    NORMAL,
    BodyRule,
    ConflictError,
    Destination,
    EnvelopeRule,
    Priority,
    RuleNeedsBody,
    RuleRejected,
    RuleResult,
    RouterContract,
)
from cloudevents.core.routing.router import (
    AlertRouter,
    RouteDecision,
    RouteError,
    RouteStats,
)

__all__ = [
    "AlertRouter",
    "BodyRule",
    "ConflictError",
    "DEFAULT_DESTINATION",
    "DISCARD_DESTINATION",
    "Destination",
    "EnvelopeRule",
    "HIGH",
    "LOW",
    "NORMAL",
    "Priority",
    "RouteDecision",
    "RouteError",
    "RouteStats",
    "RuleNeedsBody",
    "RuleRejected",
    "RuleResult",
    "RouterContract",
]
