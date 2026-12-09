"""Routing contract definitions for the alert router.

An alert *contract* describes how a stream of CloudEvents is delivered:

* which rules select a destination and a priority,
* which rules need the (untrusted) message body to adjudicate,
* how conflicting envelope assertions are resolved, and
* which outcome applies when nothing else matches.

Rules are a strict sequence: the first rule that fires decides the outcome.  A
rule may be *suppressed* when the trusted envelope conclusively settles the
message, in which case the body is never read even though the rule's own logic
would have looked at it.  Suppression captures "this rule would only confirm
what the envelope already proves for this destination".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence


@dataclass(frozen=True)
class Priority:
    """A priority an alert can be assigned."""

    name: str


HIGH = Priority("high")
NORMAL = Priority("normal")
LOW = Priority("low")


@dataclass(frozen=True)
class Destination:
    """A delivery destination for routed alerts."""

    name: str


DEFAULT_DESTINATION = Destination("default")
DISCARD_DESTINATION = Destination("discard")


class RuleError(Exception):
    """Base class for problems while evaluating a routing rule."""


class ConflictError(Exception):
    """Raised when a contract declares conflicting envelope fields fatal."""


class RuleRejected(Exception):
    """Raised when a rule rejects an alert (it must be marked rejected)."""


class RuleNeedsBody(Exception):
    """Raised by an envelope-only rule that cannot decide without the body."""


@dataclass(frozen=True)
class RuleResult:
    """Outcome of a rule that fired."""

    priority: Priority
    destination: Destination
    reason: str = ""


@dataclass(frozen=True)
class EnvelopeRule:
    """A rule that consults only the (possibly untrusted) envelope.

    ``matches`` receives the resolved attribute mapping.  Raising
    :class:`RuleNeedsBody` defers the decision to later rules/body rules; raising
    :class:`RuleRejected` rejects the message.
    """

    name: str
    matches: Callable[[Mapping[str, Any]], RuleResult]

    def evaluate(self, attributes: Mapping[str, Any]) -> RuleResult:
        try:
            return self.matches(attributes)
        except (RuleNeedsBody, RuleRejected):
            raise
        except Exception as exc:  # pragma: no cover - defensive wrapper
            raise RuleError(str(exc)) from exc


@dataclass(frozen=True)
class BodyRule:
    """A rule that would decode the payload to adjudicate."""

    name: str
    matches: Callable[[Mapping[str, Any], Any], RuleResult]
    # When the trusted envelope already proves the rule's conclusion, this
    # predicate returns the corresponding result so the body is never read.
    envelope_confirmed: Callable[[Mapping[str, Any], Mapping[str, Any]], RuleResult | None] | None = (
        None
    )

    def evaluate(self, attributes: Mapping[str, Any], body: Any) -> RuleResult:
        return self.matches(attributes, body)

    def confirm(
        self, attributes: Mapping[str, Any], wrapper_claims: Mapping[str, Any]
    ) -> RuleResult | None:
        if self.envelope_confirmed is None:
            return None
        return self.envelope_confirmed(attributes, wrapper_claims)


ConflictResolver = Callable[
    [str, Any, Any], tuple[Any, str]
]


@dataclass(frozen=True)
class RouterContract:
    """A complete alert-routing contract."""

    name: str
    envelope_rules: Sequence[EnvelopeRule] = field(default_factory=tuple)
    body_rules: Sequence[BodyRule] = field(default_factory=tuple)
    default_priority: Priority = NORMAL
    default_destination: Destination = DEFAULT_DESTINATION
    # Authorizes a priority/destination tuple.  Returning False rejects.
    authorize: Callable[[Mapping[str, Any], Priority, Destination], bool] | None = None
    # Resolves a conflicting (body_value, wrapper_value).  Default keeps the
    # body value and records "body-wins".
    resolve_conflict: ConflictResolver | None = None
    # Fields whose wrapper/body conflicts are fatal for this contract.
    strict_fields: tuple[str, ...] = ()

    def all_rules(self) -> Iterable[EnvelopeRule | BodyRule]:
        yield from self.envelope_rules
        yield from self.body_rules

    def authorize_result(
        self,
        attributes: Mapping[str, Any],
        priority: Priority,
        destination: Destination,
    ) -> bool:
        if self.authorize is None:
            return True
        return bool(self.authorize(attributes, priority, destination))

    def resolve(self, field_name: str, body_value: Any, wrapper_value: Any) -> Any:
        if field_name in self.strict_fields:
            raise ConflictError(f"conflicting '{field_name}' envelope fields")
        if self.resolve_conflict is not None:
            resolved, _ = self.resolve_conflict(field_name, body_value, wrapper_value)
            return resolved
        return body_value
