"""Entry withdrawal, persisted mode and the no-new-date rebooking regression."""

import time

import pytest

from cloudevents.migration.errors import EntryWithdrawnError, InjectedCrash
from cloudevents.migration.gateway import CrashHook, MigrationGateway
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.replay import compare_gateway_to_replay
from cloudevents.migration.scenario import (
    build_event,
    encode_wire,
    generate_mixed_batch,
    make_legacy_pending_wire,
)


def test_withdraw_persists_mode_and_blocks_new_version(tmp_path, registry) -> None:
    db = tmp_path / "gw.sqlite3"
    legacy = tmp_path / "legacy.sqlite3"
    gateway = MigrationGateway(
        str(db), legacy=LegacyEntryLedger(str(legacy)), registry=registry
    )
    assert gateway.mode == "dual"

    change = gateway.withdraw_new_entry(reason="operator rollback")
    assert change.mode == "legacy-v03"
    assert gateway.mode == "legacy-v03"
    gateway.close()

    reopened = MigrationGateway(
        str(db), legacy=LegacyEntryLedger(str(legacy)), registry=registry
    )
    assert reopened.mode == "legacy-v03"

    v1_wire = encode_wire(
        build_event(
            specversion="1.0",
            event_id="after-withdraw-v1",
            source="/svc/new",
            token="2026-12-09T10:00:00+08:00",
            index=1,
        ),
        ("1.0", "http", "structured"),
    )
    with pytest.raises(EntryWithdrawnError):
        reopened.receive(v1_wire)

    v03_pending = make_legacy_pending_wire(0)
    result = reopened.receive(v03_pending)
    assert result.fact.pending is True
    assert result.fact.business_date is None
    assert reopened.get_event(result.event_key).get_time() is None

    restored = reopened.restore_new_entry()
    assert restored.mode == "dual"
    accepted = reopened.receive(v1_wire)
    assert not accepted.duplicate
    assert accepted.fact.status == "proven"
    reopened.close()


def test_withdraw_drains_outbox_and_matches_replay_of_prefix(
    tmp_path, registry
) -> None:
    db = tmp_path / "gw.sqlite3"
    legacy = tmp_path / "legacy.sqlite3"
    batch = generate_mixed_batch(300, seed=601, cross_replicas=40)

    crashing = MigrationGateway(
        str(db), legacy=LegacyEntryLedger(str(legacy)), registry=registry
    )
    crashing.crash = CrashHook(
        action="raise", trigger_counts={"after_new_accepted": 80}
    )
    crashed = False
    for wire in batch.wires:
        try:
            crashing.receive(wire)
        except InjectedCrash:
            crashed = True
            break
    assert crashed
    crashing.close()

    gateway = MigrationGateway(
        str(db), legacy=LegacyEntryLedger(str(legacy)), registry=registry
    )
    prefix = batch.wires[:80]
    change = gateway.withdraw_new_entry(reason="withdraw after crash", drain=True)

    assert change.mode == "legacy-v03"
    assert change.pending_outbox == 0
    assert change.recovery is not None and change.recovery.failed == 0
    mismatches = compare_gateway_to_replay(gateway, gateway.legacy, prefix)
    assert mismatches == [], mismatches
    gateway.close()


def test_legacy_path_never_books_missing_time_on_today(tmp_path, registry) -> None:
    gateway = MigrationGateway(
        str(tmp_path / "gw.sqlite3"),
        legacy=LegacyEntryLedger(str(tmp_path / "legacy.sqlite3")),
        registry=registry,
        mode="legacy-v03",
    )
    today = time.strftime("%Y-%m-%d")
    wires = [make_legacy_pending_wire(index) for index in range(5)]
    for wire in wires:
        result = gateway.receive(wire)
        assert result.fact.status == "pending"
        assert result.fact.business_date is None
        event = gateway.get_event(result.event_key)
        assert event.get_time() is None
        legacy_envelope = gateway.legacy.get_wire_json(result.event_key)
        assert '"time"' not in legacy_envelope
        assert today not in (result.fact.business_date or "")

    facts = gateway.get_time_facts()
    assert all(fact.pending and fact.business_date is None for fact in facts)
    gateway.close()


def test_mode_switch_does_not_rewrite_evidence_dates(
    tmp_path, registry, issuer_key
) -> None:
    from cloudevents.migration.signing import issue_supplement

    gateway = MigrationGateway(
        str(tmp_path / "gw.sqlite3"),
        legacy=LegacyEntryLedger(str(tmp_path / "legacy.sqlite3")),
        registry=registry,
    )
    wire = make_legacy_pending_wire(42, source="/svc/review")
    result = gateway.receive(wire)
    key = result.event_key

    supplement = issue_supplement(
        issuer_key,
        "/svc/review",
        "legacy-pending-000042",
        "2026-11-30T23:00:00+08:00",
        business_date="2026-11-30",
    )
    gateway.submit_supplement(supplement)
    fact_before = gateway.get_time_fact(key)
    assert fact_before.business_date == "2026-11-30"

    gateway.withdraw_new_entry()
    gateway.restore_new_entry()

    fact_after = gateway.get_time_fact(key)
    assert fact_after.status == "supplemented"
    assert fact_after.business_date == "2026-11-30"
    assert len(fact_after.revisions) == 2
    gateway.close()
