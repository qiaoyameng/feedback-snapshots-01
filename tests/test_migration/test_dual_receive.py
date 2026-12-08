"""Dual v0.3/v1 reception over real HTTP and Kafka bindings."""

import json

import pytest

from cloudevents.core.v03.event import CloudEvent as CloudEventV03
from cloudevents.migration.gateway import OUTCOME_ACCEPTED
from cloudevents.migration.scenario import build_event, encode_wire
from cloudevents.migration.time_evidence import STATUS_PROVEN


def test_gateway_accepts_v03_and_v1_over_http_and_kafka(gateway) -> None:
    cases = [
        ("0.3", "http", "structured", "2026-05-01T09:00:00+08:00", 480),
        ("0.3", "http", "binary", "2026-05-02T09:00:00+05:30", 330),
        ("1.0", "http", "structured", "2026-05-03T09:00:00Z", 0),
        ("1.0", "http", "binary", "2026-05-04T09:00:00-05:00", -300),
        ("0.3", "kafka", "structured", "2026-05-05T09:00:00+09:00", 540),
        ("0.3", "kafka", "binary", "2026-05-06T09:00:00+08:00", 480),
        ("1.0", "kafka", "structured", "2026-05-07T09:00:00+02:00", 120),
        ("1.0", "kafka", "binary", "2026-05-08T09:00:00+05:30", 330),
    ]
    for index, (spec, binding, mode, token, offset) in enumerate(cases):
        event = build_event(
            specversion=spec,
            event_id=f"dual-{index}",
            source="/svc/dual",
            token=token,
            index=100 + index,
        )
        wire = encode_wire(event, (spec, binding, mode))
        result = gateway.receive(wire)

        assert result.outcome == OUTCOME_ACCEPTED
        assert result.duplicate is False
        assert result.legacy_applied is True
        fact = result.fact
        assert fact is not None
        assert fact.status == STATUS_PROVEN
        assert fact.original_offset_minutes == offset
        assert fact.original_time_raw == token
        assert fact.business_date is not None

    assert gateway.store.count_events() == len(cases)
    assert gateway.legacy.count() == len(cases)
    assert gateway.store.count_outbox("PENDING") == 0


def test_issued_v03_material_reads_back_in_original_version(gateway) -> None:
    token = "2026-01-15T12:30:00+08:00"
    event = build_event(
        specversion="0.3",
        event_id="legacy-issued-001",
        source="/gov/legacy-events",
        token=token,
        index=9,
    )
    wire = encode_wire(event, ("0.3", "http", "structured"))
    result = gateway.receive(wire)
    key = result.event_key

    reconstructed = gateway.get_event(key)
    assert isinstance(reconstructed, CloudEventV03)
    assert reconstructed.get_specversion() == "0.3"
    assert reconstructed.get_schemaurl() == "https://schemas.gsb.example/order-v03/0"
    assert reconstructed.get_time() is not None
    assert reconstructed.get_time().utcoffset().total_seconds() == 8 * 3600
    assert reconstructed.get_data()["seq"] == 9

    legacy_event = gateway.legacy.read_event(key)
    assert isinstance(legacy_event, CloudEventV03)
    assert legacy_event.get_specversion() == "0.3"
    assert legacy_event.get_schemaurl() is not None
    legacy_envelope = json.loads(gateway.legacy.get_wire_json(key))
    assert legacy_envelope["specversion"] == "0.3"
    assert legacy_envelope["time"] == token


def test_public_http_headers_adapter_with_non_zero_offset(gateway) -> None:
    headers = {
        "Content-Type": "application/json",
        "ce-specversion": "1.0",
        "ce-id": "public-http-1",
        "ce-source": "/public/http",
        "ce-type": "com.example.public",
        "ce-time": "2026-06-01T07:00:00+05:30",
    }
    result = gateway.receive_public_http(headers, b'{"hello": "world"}')
    assert result.fact.original_offset_minutes == 330
    assert result.fact.business_date == "2026-06-01"
    assert result.legacy_applied is True
    legacy_envelope = json.loads(gateway.legacy.get_wire_json(result.event_key))
    assert legacy_envelope["specversion"] == "0.3"
    assert legacy_envelope["data"] == {"hello": "world"}


def test_public_kafka_namedtuple_adapter(gateway) -> None:
    from cloudevents.v1.kafka.conversion import KafkaMessage

    envelope = {
        "specversion": "1.0",
        "id": "public-kafka-1",
        "source": "/public/kafka",
        "type": "com.example.kafka",
        "time": "2026-06-02T09:00:00+09:00",
        "datacontenttype": "application/json",
        "data": {"ok": True},
    }
    message = KafkaMessage(
        headers={"content-type": b"application/cloudevents+json"},
        key=b"public-kafka-1",
        value=json.dumps(envelope).encode(),
    )
    result = gateway.receive_public_kafka(message)
    assert result.fact.original_offset_minutes == 540
    assert result.fact.business_date == "2026-06-02"
    event = gateway.get_event(result.event_key)
    assert event.get_id() == "public-kafka-1"
    assert event.get_data() == {"ok": True}

    from cloudevents.migration.wire import decode_preserving, from_public_kafka

    adapted = from_public_kafka(message)
    decoded_with_key, _ = decode_preserving(adapted)
    assert decoded_with_key.get_extension("partitionkey") == "public-kafka-1"


def test_gateway_rejects_non_wire_object(gateway) -> None:
    with pytest.raises(TypeError):
        gateway.receive({"not": "a wire"})
