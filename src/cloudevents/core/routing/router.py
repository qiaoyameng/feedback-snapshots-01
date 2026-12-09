"""Envelope-first alert router.

The router accepts messages from the real Kafka and HTTP-structured bindings,
resolves the envelope, and evaluates a
:class:`~cloudevents.core.routing.contract.RouterContract`.

Decision order matches a full read: envelope rules first, then body rules,
then the contract default.  The *lazy* option does not change that order; it
only lets a body rule be confirmed by trusted envelope information so that its
payload read is skipped.  When a payload read is unavoidable it happens exactly
once per message.

Rejections are returned as decisions with ``rejected=True`` and a stable
``reason`` so a reference run and an optimised run can be compared tuple by
tuple.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from cloudevents.core.bindings import kafka
from cloudevents.core.bindings.http import HTTPMessage
from cloudevents.core.bindings.kafka import KafkaMessage
from cloudevents.core.routing.contract import (
    ConflictError,
    DISCARD_DESTINATION,
    Destination,
    Priority,
    RuleNeedsBody,
    RuleRejected,
    RuleResult,
    RouterContract,
)
from cloudevents.core.routing.envelope import (
    ENVELOPE_ATTRIBUTES,
    Envelope,
    EnvelopeError,
    envelope_from_http,
    envelope_from_kafka,
    envelope_from_kafka_structured,
    header_claims,
)
from cloudevents.core.routing.payload import (
    payload_scan_from_result,
    read_payload,
    scan_payload,
)


class RouteError(Exception):
    """A message could not be routed (malformed envelope or body)."""


@dataclass(frozen=True)
class RouteDecision:
    """The routed outcome for one message."""

    destination: Destination
    priority: Priority
    rejected: bool = False
    reason: str = ""
    version: str = ""

    def fingerprint(self) -> tuple[str, str, bool, str, str]:
        """Comparable identity of the outcome, including the rejection kind.

        Two runs must agree on every element, message by message.
        """
        return (
            self.destination.name,
            self.priority.name,
            self.rejected,
            self.version,
            self.reason,
        )


@dataclass
class RouteStats:
    """Counters describing how much work routing performed."""

    messages: int = 0
    envelope_only: int = 0
    body_decodes: int = 0


PayloadReader = Callable[[bytes], Any]


def _default_payload_reader(body: bytes) -> Any:
    return read_payload(body)


class AlertRouter:
    """Routes CloudEvent messages according to a router contract.

    ``lazy=True`` (default) skips payload decoding when the trusted envelope
    confirms the body-rule outcome.  ``lazy=False`` performs the full read on
    every message that reaches body rules and is the reference behaviour.
    """

    def __init__(
        self,
        contract: RouterContract,
        *,
        lazy: bool = True,
        payload_reader: PayloadReader | None = None,
    ) -> None:
        self._contract = contract
        self._lazy = lazy
        self._payload_reader = payload_reader or _default_payload_reader
        self.reset_stats()

    @property
    def contract(self) -> RouterContract:
        return self._contract

    def reset_stats(self) -> None:
        self._stats = RouteStats()

    def stats(self) -> RouteStats:
        return self._stats

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------
    def route(self, message: HTTPMessage | KafkaMessage) -> RouteDecision:
        if isinstance(message, KafkaMessage):
            return self.route_kafka(message)
        if isinstance(message, HTTPMessage):
            return self.route_http(message)
        raise RouteError(f"unsupported message type: {type(message).__name__}")

    def route_kafka(self, message: KafkaMessage) -> RouteDecision:
        if _kafka_is_binary(message):
            try:
                envelope = envelope_from_kafka(message)
            except EnvelopeError:
                return self._reject_extraction()
            return self._route_binary(envelope, message)
        if not message.value:
            return self._reject_extraction()
        try:
            envelope = envelope_from_kafka_structured(message)
        except EnvelopeError:
            return self._reject_extraction()
        return self._route_structured(envelope, message.value)

    def route_http(self, message: HTTPMessage) -> RouteDecision:
        # HTTP deliveries routed here are structured: the body carries the
        # CloudEvent and any ``ce-`` headers are outer-layer claims, not a
        # binary envelope.
        if not message.body:
            return self._reject_extraction()
        try:
            wrapper = header_claims(message.headers, prefix="ce-")
            envelope = envelope_from_http(message, wrapper_attributes=wrapper)
        except EnvelopeError:
            return self._reject_extraction()
        return self._route_structured(envelope, message.body)

    # ------------------------------------------------------------------
    # Envelope / body evaluation
    # ------------------------------------------------------------------
    def _effective_attributes(self, envelope: Envelope) -> dict[str, Any]:
        """Resolve outer wrapper claims against the body envelope."""
        attributes = envelope.copy_attributes()
        conflicts: list[tuple[str, Any, Any]] = []
        for field_name, wrapper_value in envelope.wrapper_attributes.items():
            if field_name not in ENVELOPE_ATTRIBUTES:
                continue
            body_value = attributes.get(field_name)
            if body_value == wrapper_value:
                continue
            resolved = self._contract.resolve(field_name, body_value, wrapper_value)
            attributes[field_name] = resolved
            conflicts.append((field_name, body_value, wrapper_value))
        if conflicts:
            attributes["_conflicts"] = tuple(conflicts)
        attributes["_wrapper"] = dict(envelope.wrapper_attributes)
        attributes["_trusted"] = envelope.trusted
        return attributes

    def _route_binary(
        self, envelope: Envelope, message: KafkaMessage
    ) -> RouteDecision:
        attributes = dict(envelope.attributes)
        attributes["_trusted"] = True
        attributes["_wrapper"] = dict(envelope.attributes)
        return self._route(
            attributes,
            reader=lambda: self._payload_reader(message.value),
            has_body=bool(message.value),
        )

    def _route_structured(self, envelope: Envelope, body: bytes) -> RouteDecision:
        try:
            attributes = self._effective_attributes(envelope)
        except ConflictError as exc:
            return RouteDecision(
                destination=DISCARD_DESTINATION,
                priority=self._contract.default_priority,
                rejected=True,
                reason=str(exc),
            )
        cached_scan = envelope.scan

        def confirmed_scan() -> Any:
            if cached_scan is not None:
                return payload_scan_from_result(cached_scan)
            return scan_payload(body)

        return self._route(
            attributes,
            reader=lambda: self._payload_reader(body),
            has_body=bool(body),
            scan=confirmed_scan,
        )

    def _route(
        self,
        attributes: dict[str, Any],
        *,
        reader: Callable[[], Any],
        has_body: bool,
        scan: Callable[[], Any] | None = None,
    ) -> RouteDecision:
        self._stats.messages += 1
        _normalise_time(attributes)

        for rule in self._contract.envelope_rules:
            try:
                result = rule.evaluate(attributes)
            except RuleNeedsBody:
                continue
            except RuleRejected as exc:
                self._stats.envelope_only += 1
                return self._reject(exc, attributes)
            self._stats.envelope_only += 1
            return self._decide(result, attributes)

        if not self._contract.body_rules:
            self._stats.envelope_only += 1
            return self._decide_default(attributes)

        wrapper_claims = _wrapper_claims(attributes)

        if self._lazy:
            for rule in self._contract.body_rules:
                confirmed = rule.confirm(attributes, wrapper_claims)
                if confirmed is None:
                    continue
                if not has_body:
                    self._stats.envelope_only += 1
                    return self._decide(confirmed, attributes)
                if scan is not None:
                    try:
                        scan()
                    except EnvelopeError:
                        return self._reject_malformed(attributes)
                self._stats.envelope_only += 1
                return self._decide(confirmed, attributes)

        if not has_body:
            self._stats.envelope_only += 1
            return self._decide_default(attributes)

        try:
            payload = reader()
        except EnvelopeError:
            return self._reject_malformed(attributes)
        self._stats.body_decodes += 1
        for rule in self._contract.body_rules:
            try:
                result = rule.evaluate(attributes, payload)
            except RuleRejected as exc:
                return self._reject(exc, attributes)
            return self._decide(result, attributes)

        return self._decide_default(attributes)

    # ------------------------------------------------------------------
    # Outcome helpers
    # ------------------------------------------------------------------
    def _decide(self, result: RuleResult, attributes: dict[str, Any]) -> RouteDecision:
        if not self._contract.authorize_result(
            attributes, result.priority, result.destination
        ):
            return RouteDecision(
                destination=DISCARD_DESTINATION,
                priority=result.priority,
                rejected=True,
                reason="unauthorized destination or priority",
                version=_version(attributes),
            )
        return RouteDecision(
            destination=result.destination,
            priority=result.priority,
            rejected=False,
            reason=result.reason,
            version=_version(attributes),
        )

    def _decide_default(self, attributes: dict[str, Any]) -> RouteDecision:
        result = RuleResult(
            self._contract.default_priority,
            self._contract.default_destination,
            "no rule matched",
        )
        return self._decide(result, attributes)

    def _reject(self, exc: RuleRejected, attributes: dict[str, Any]) -> RouteDecision:
        return RouteDecision(
            destination=DISCARD_DESTINATION,
            priority=self._contract.default_priority,
            rejected=True,
            reason=str(exc),
            version=_version(attributes),
        )

    def _reject_malformed(self, attributes: dict[str, Any]) -> RouteDecision:
        return RouteDecision(
            destination=DISCARD_DESTINATION,
            priority=self._contract.default_priority,
            rejected=True,
            reason="malformed payload",
            version=_version(attributes),
        )

    def _reject_extraction(self) -> RouteDecision:
        return RouteDecision(
            destination=DISCARD_DESTINATION,
            priority=self._contract.default_priority,
            rejected=True,
            reason="malformed envelope",
        )


def _version(attributes: Mapping[str, Any]) -> str:
    return str(attributes.get("specversion", ""))


def _wrapper_claims(attributes: Mapping[str, Any]) -> dict[str, Any]:
    claims = attributes.get("_wrapper")
    if isinstance(claims, dict):
        return claims
    return {}


def _normalise_time(attributes: dict[str, Any]) -> None:
    value = attributes.get("time")
    if isinstance(value, str):
        from dateutil.parser import isoparse

        try:
            attributes["time"] = isoparse(value)
        except ValueError as exc:
            raise RouteError(f"invalid 'time' attribute: {exc}") from exc


def _kafka_is_binary(message: KafkaMessage) -> bool:
    return any(name.lower().startswith(kafka.CE_PREFIX) for name in message.headers)
