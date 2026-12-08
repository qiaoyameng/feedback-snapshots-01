"""Cross-binding replica merge, idempotent delivery and signed supplements."""

import pytest

from cloudevents.migration.errors import EventNotFoundError, SupplementVerificationError
from cloudevents.migration.gateway import (
    OUTCOME_DUPLICATE,
    OUTCOME_REPLICA,
)
from cloudevents.migration.scenario import build_event, encode_wire
from cloudevents.migration.signing import IssuerKey, issue_supplement
from cloudevents.migration.time_evidence import (
    STATUS_PENDING,
    STATUS_SUPPLEMENTED,
)


def _same_identity_two_bindings(token: str | None = "2026-03-01T08:00:00+08:00"):
    event = build_event(
        specversion="1.0",
        event_id="same-identity-42",
        source="/svc/twins",
        token=token,
        index=42,
    )
    http_wire = encode_wire(event, ("1.0", "http", "structured"))
    kafka_wire = encode_wire(event, ("1.0", "kafka", "binary"))
    return http_wire, kafka_wire


def test_same_identity_read_back_across_http_and_kafka(gateway) -> None:
    http_wire, kafka_wire = _same_identity_two_bindings()

    first = gateway.receive(http_wire)
    assert first.outcome == "accepted"
    second = gateway.receive(kafka_wire)
    assert second.outcome == OUTCOME_REPLICA
    assert second.event_key == first.event_key

    fact = gateway.get_time_fact(first.event_key)
    assert fact.status == "proven"
    assert fact.provable_time is not None
    assert fact.original_offset_minutes == 480
    assert fact.binding_offsets() == {"http": 480, "kafka": 480}
    assert len(fact.replicas) == 2
    assert {replica.binding for replica in fact.replicas} == {"http", "kafka"}

    read_back = gateway.read_back("/svc/twins", "same-identity-42")
    assert len(read_back.reads) == 2
    for binding_read in read_back.reads:
        assert binding_read.source == "/svc/twins"
        assert binding_read.event_id == "same-identity-42"
        assert binding_read.offset_minutes == 480
        assert binding_read.event.get_id() == "same-identity-42"

    assert gateway.store.count_events() == 1
    assert gateway.store.count_observations() == 2
    assert gateway.legacy.count() == 1


def test_non_zero_offsets_represented_differently_but_same_instant_merge(
    gateway,
) -> None:
    event_http = build_event(
        specversion="1.0",
        event_id="offset-twin",
        source="/svc/offsets",
        token="2026-03-01T10:00:00+05:30",
        index=1,
    )
    http_wire = encode_wire(event_http, ("1.0", "http", "binary"))

    event_kafka = build_event(
        specversion="1.0",
        event_id="offset-twin",
        source="/svc/offsets",
        token="2026-03-01T04:30:00Z",
        index=1,
    )
    kafka_wire = encode_wire(event_kafka, ("1.0", "kafka", "binary"))

    gateway.receive(http_wire)
    gateway.receive(kafka_wire)
    fact = gateway.get_time_fact("/svc/offsets#offset-twin")

    assert fact.binding_offsets()["http"] == 330
    assert fact.binding_offsets()["kafka"] == 0
    assert len({replica.instant_utc for replica in fact.replicas}) == 1
    assert fact.replicas[0].instant_utc == fact.provable_time


def test_exact_redelivery_is_idempotent(gateway) -> None:
    http_wire, _ = _same_identity_two_bindings()
    first = gateway.receive(http_wire)
    again = gateway.receive(http_wire)

    assert again.outcome == OUTCOME_DUPLICATE
    assert again.duplicate is True
    assert again.event_key == first.event_key
    assert gateway.store.count_events() == 1
    assert gateway.store.count_observations() == 1
    assert gateway.store.count_evidence() == 1
    assert gateway.store.count_outbox("PENDING") == 0

    third = gateway.receive(http_wire)
    assert third.outcome == OUTCOME_DUPLICATE
    assert gateway.store.count_observations() == 1


def test_late_signed_supplement_is_evidence_revision_not_duplicate(
    gateway, issuer_key
) -> None:
    pending_event = build_event(
        specversion="0.3",
        event_id="late-time-1",
        source="/archive/no-time",
        token=None,
        index=5,
    )
    wire = encode_wire(pending_event, ("0.3", "kafka", "structured"))
    received = gateway.receive(wire)
    key = received.event_key
    assert received.fact.status == STATUS_PENDING
    assert received.fact.business_date is None

    result = gateway.sign_and_submit(
        issuer_key,
        "/archive/no-time",
        "late-time-1",
        "2026-12-09T20:30:00+08:00",
        business_date="2026-12-09",
        note="late credentialed correction",
    )

    assert result.verified is True
    assert result.fact.status == STATUS_SUPPLEMENTED
    assert result.fact.business_date == "2026-12-09"
    assert result.fact.supplement is not None
    assert result.fact.supplement["issuer"] == issuer_key.issuer
    assert len(result.fact.revisions) == 2
    assert {revision.kind for revision in result.fact.revisions} == {
        "original",
        "supplement",
    }

    assert gateway.store.count_events() == 1
    assert gateway.store.count_observations() == 1
    assert gateway.store.count_evidence() == 2
    assert gateway.store.count_outbox("PENDING") == 0

    # Re-submitting the same signed supplement appends another revision but
    # never creates a duplicate event delivery.
    second = gateway.submit_supplement(
        issue_supplement(
            issuer_key,
            "/archive/no-time",
            "late-time-1",
            "2026-12-09T20:30:00+08:00",
            business_date="2026-12-09",
        )
    )
    assert second.fact.status == STATUS_SUPPLEMENTED
    assert gateway.store.count_events() == 1


def test_tampered_supplement_is_rejected_and_keeps_pending(gateway, issuer_key) -> None:
    event = build_event(
        specversion="1.0",
        event_id="bad-supplement",
        source="/svc/time",
        token=None,
        index=1,
    )
    gateway.receive(encode_wire(event, ("1.0", "http", "structured")))

    supplement = issue_supplement(
        issuer_key,
        "/svc/time",
        "bad-supplement",
        "2026-12-09T10:00:00+08:00",
        business_date="2026-12-09",
    )
    supplement.time = "2026-12-10T10:00:00+08:00"
    with pytest.raises(SupplementVerificationError):
        gateway.submit_supplement(supplement)

    fact = gateway.get_time_fact("/svc/time#bad-supplement")
    assert fact.status == STATUS_PENDING
    assert fact.business_date is None


def test_unknown_issuer_supplement_rejected(gateway) -> None:
    event = build_event(
        specversion="1.0",
        event_id="unknown-issuer",
        source="/svc/time",
        token=None,
        index=1,
    )
    gateway.receive(encode_wire(event, ("1.0", "kafka", "binary")))

    rogue_key = IssuerKey.from_secret_text("rogue-authority", "k", "whatever")
    supplement = issue_supplement(
        rogue_key, "/svc/time", "unknown-issuer", "2026-12-09T10:00:00+08:00"
    )
    with pytest.raises(SupplementVerificationError):
        gateway.submit_supplement(supplement)


def test_supplement_for_unknown_identity_raises(gateway, issuer_key) -> None:
    supplement = issue_supplement(
        issuer_key, "/missing", "ghost", "2026-12-09T10:00:00+08:00"
    )
    with pytest.raises(EventNotFoundError):
        gateway.submit_supplement(supplement)
