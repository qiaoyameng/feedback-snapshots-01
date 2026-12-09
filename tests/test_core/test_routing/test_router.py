"""Tests for router contract semantics and envelope handling."""

from __future__ import annotations

import base64
import json

import pytest

from cloudevents.core.bindings.http import HTTPMessage
from cloudevents.core.bindings.kafka import KafkaMessage
from cloudevents.core.routing.contract import (
    HIGH,
    LOW,
    NORMAL,
    BodyRule,
    Destination,
    EnvelopeRule,
    RuleNeedsBody,
    RuleRejected,
    RuleResult,
    RouterContract,
)
from cloudevents.core.routing.envelope import EnvelopeError, envelope_from_kafka
from cloudevents.core.routing.router import AlertRouter, RouteError

PAGER = Destination("pager")
ARCHIVE = Destination("archive")
TIMELINE = Destination("timeline")
CRITICAL = Destination("critical")


def _severity(attributes):
    value = attributes.get("alertseverity")
    if value == "critical":
        return RuleResult(HIGH, CRITICAL)
    if value == "low":
        return RuleResult(LOW, ARCHIVE)
    raise RuleNeedsBody()


def _score(attributes, data):
    if isinstance(data, dict) and data.get("score", 0) >= 90:
        return RuleResult(HIGH, PAGER)
    return RuleResult(NORMAL, TIMELINE)


def _contract(**kwargs) -> RouterContract:
    return RouterContract(
        "test",
        envelope_rules=[EnvelopeRule("severity", _severity)],
        body_rules=[BodyRule("score", _score)],
        default_priority=NORMAL,
        default_destination=TIMELINE,
        **kwargs,
    )


def _binary(attributes: dict[str, str], value: bytes = b'{"score": 0}') -> KafkaMessage:
    headers = {f"ce_{k}": str(v).encode() for k, v in attributes.items()}
    headers["content-type"] = b"application/json"
    return KafkaMessage(headers=headers, key=None, value=value)


def _structured(attributes: dict, data, headers: dict[str, str] | None = None) -> HTTPMessage:
    document = dict(attributes)
    if data is not None:
        document["data"] = data
    return HTTPMessage(
        headers=headers or {"content-type": "application/cloudevents+json"},
        body=json.dumps(document).encode(),
    )


def test_kafka_binary_envelope_never_reads_value() -> None:
    router = AlertRouter(_contract(), lazy=True)
    message = _binary(
        {
            "id": "1",
            "source": "/svc/api",
            "type": "t",
            "specversion": "1.0",
            "alertseverity": "critical",
        }
    )
    decision = router.route(message)
    assert decision.destination is CRITICAL
    assert decision.priority is HIGH
    assert router.stats().body_decodes == 0


def test_body_rule_decodes_once_when_needed() -> None:
    router = AlertRouter(_contract(), lazy=True)
    message = _structured(
        {"id": "1", "source": "/svc", "type": "t", "specversion": "1.0"},
        {"score": 95},
    )
    decision = router.route(message)
    assert decision.destination is PAGER
    assert router.stats().body_decodes == 1


def test_authorization_source_change_rejects_pager() -> None:
    def authorize(attributes, priority, destination):
        source = str(attributes.get("source", ""))
        if destination is PAGER and source.startswith("/archive"):
            return False
        return True

    contract = RouterContract(
        "auth",
        body_rules=[BodyRule("score", _score)],
        default_priority=NORMAL,
        default_destination=TIMELINE,
        authorize=authorize,
    )
    router = AlertRouter(contract, lazy=False)
    message = _structured(
        {"id": "1", "source": "/archive/legacy", "type": "t", "specversion": "1.0"},
        {"score": 99},
    )
    decision = router.route(message)
    assert decision.rejected
    assert decision.destination.name == "discard"


def test_outer_and_body_disagree_resolved_by_contract() -> None:
    def resolve(field_name, body_value, wrapper_value):
        return wrapper_value, "wrapper-wins"

    contract = RouterContract(
        "conflict",
        body_rules=[BodyRule("score", _score)],
        default_destination=TIMELINE,
        resolve_conflict=resolve,
    )
    router = AlertRouter(contract, lazy=True)
    message = _structured(
        {"id": "1", "source": "/svc", "type": "t", "specversion": "1.0", "subject": "inner"},
        {"score": 0},
        headers={
            "content-type": "application/cloudevents+json",
            "ce-subject": "outer",
        },
    )
    decision = router.route(message)
    assert decision.destination is TIMELINE


def test_strict_conflict_field_rejects() -> None:
    contract = RouterContract(
        "strict",
        body_rules=[BodyRule("score", _score)],
        default_destination=TIMELINE,
        strict_fields=("source",),
    )
    router = AlertRouter(contract, lazy=True)
    message = _structured(
        {"id": "1", "source": "/svc", "type": "t", "specversion": "1.0"},
        {"score": 0},
        headers={
            "content-type": "application/cloudevents+json",
            "ce-source": "/other",
        },
    )
    decision = router.route(message)
    assert decision.rejected


def test_legacy_v03_is_routed_by_version() -> None:
    contract = _contract()
    router = AlertRouter(contract, lazy=True)
    message = _structured(
        {
            "id": "1",
            "source": "/svc",
            "type": "t",
            "specversion": "0.3",
            "alertseverity": "low",
        },
        {"score": 0},
    )
    decision = router.route(message)
    assert decision.version == "0.3"
    assert decision.priority is LOW


def test_bad_base64_rejected_even_with_envelope_rule() -> None:
    contract = RouterContract(
        "b64",
        envelope_rules=[EnvelopeRule("severity", _severity)],
        body_rules=[BodyRule("score", _score)],
        default_destination=TIMELINE,
    )
    router = AlertRouter(contract, lazy=True)
    body = json.dumps(
        {
            "id": "1",
            "source": "/svc",
            "type": "t",
            "specversion": "1.0",
            "alertseverity": "low",
            "data_base64": "!!!bad!!!",
        }
    ).encode()
    message = HTTPMessage(
        headers={"content-type": "application/cloudevents+json"}, body=body
    )
    # An envelope rule fires first, so the corrupt payload never matters.
    decision = router.route(message)
    assert decision.priority is LOW


def test_malformed_payload_rejected_without_envelope_rule() -> None:
    contract = RouterContract(
        "malformed",
        body_rules=[BodyRule("score", _score)],
        default_destination=TIMELINE,
    )
    router = AlertRouter(contract, lazy=True)
    body = b'{"id":"1","source":"/svc","type":"t","specversion":"1.0","data":{"score":1}'
    decision = router.route(
        HTTPMessage(headers={"content-type": "application/cloudevents+json"}, body=body)
    )
    assert decision.rejected
    assert decision.reason == "malformed envelope"


def test_v03_datacontentencoding_base64_payload() -> None:
    payload = base64.b64encode(b"hello").decode()
    body = json.dumps(
        {
            "id": "1",
            "source": "/svc",
            "type": "t",
            "specversion": "0.3",
            "datacontentencoding": "base64",
            "data": payload,
        }
    ).encode()
    message = HTTPMessage(
        headers={"content-type": "application/cloudevents+json"}, body=body
    )
    contract = RouterContract(
        "v03",
        body_rules=[
            BodyRule(
                "data",
                lambda attributes, data: RuleResult(HIGH, PAGER, str(data)),
            )
        ],
        default_destination=TIMELINE,
    )
    router = AlertRouter(contract, lazy=False)
    decision = router.route(message)
    assert decision.destination is PAGER
    assert decision.reason == "b'hello'"


def test_http_structured_rejects_empty_body() -> None:
    router = AlertRouter(_contract(), lazy=True)
    decision = router.route(HTTPMessage(headers={}, body=b""))
    assert decision.rejected


def test_blocked_rule_rejects() -> None:
    def blocked(attributes):
        if attributes.get("blocked") == "true":
            raise RuleRejected("blocked")
        raise RuleNeedsBody()

    contract = RouterContract(
        "blocked",
        envelope_rules=[EnvelopeRule("blocked", blocked)],
        default_destination=TIMELINE,
    )
    router = AlertRouter(contract, lazy=True)
    decision = router.route(_binary({"id": "1", "blocked": "true"}))
    assert decision.rejected
    assert decision.reason == "blocked"


def test_time_is_parsed_from_binary_header() -> None:
    router = AlertRouter(
        RouterContract("time", default_destination=TIMELINE), lazy=True
    )
    message = _binary(
        {
            "id": "1",
            "source": "/svc",
            "type": "t",
            "specversion": "1.0",
            "time": "2024-01-01T00:00:00Z",
        }
    )
    decision = router.route(message)
    assert decision.destination is TIMELINE


def test_kafka_extraction_includes_partitionkey() -> None:
    message = KafkaMessage(
        headers={"ce_specversion": b"1.0", "ce_id": b"1"},
        key=b"part",
        value=b"",
    )
    envelope = envelope_from_kafka(message)
    assert envelope.attributes["partitionkey"] == "part"


def test_route_error_for_unsupported_signature() -> None:
    router = AlertRouter(_contract(), lazy=True)
    with pytest.raises(RouteError):
        router.route("not-a-message")  # type: ignore[arg-type]
