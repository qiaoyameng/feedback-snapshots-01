"""Durable read-back, crash recovery and separate stage delivery."""

from __future__ import annotations

import pytest

from reconcile import (
    AuthorizationRegistry,
    DurableLedger,
    OrderLine,
    PersistenceError,
    ReconciliationService,
    RuleBook,
    RuleViolationError,
    TotalBalanceCap,
    UniqueLineNumbers,
    order_digest,
)
from reconcile.scenario import build_order, correction_from_order
from tests.reconciliation.conftest import ORDER_ID, SECRET, VISIBLE


def build_service(path, clock):
    ledger = DurableLedger(path)
    ledger.seed(build_order(ORDER_ID, [100, 200, 50, 300, 150, 80], 1_000))
    rulebook = RuleBook([TotalBalanceCap(), UniqueLineNumbers()])
    authz = AuthorizationRegistry(SECRET, clock=clock)
    return ReconciliationService(ledger, rulebook, authz, clock=clock), ledger, authz


def test_publish_survives_process_restart_and_receipt_recomputes(tmp_path, clock):
    path = tmp_path / "ledger.json"
    service, ledger, authz = build_service(path, clock)
    token = authz.issue("grant-1", ORDER_ID, "write", ttl_seconds=60)
    correction = correction_from_order(
        ledger.read(ORDER_ID), VISIBLE, {"item-00000": 120}, "corr-1"
    )
    receipt = service.publish(service.decide(correction, token), token)
    assert path.exists()

    recovered_ledger = DurableLedger(path)
    recovered_service = ReconciliationService(
        recovered_ledger, service.rulebook, authz, clock=clock
    )
    assert recovered_ledger.read(ORDER_ID).version == 2
    replay = recovered_service.replay(receipt)
    assert replay.ok is True
    assert replay.stored_digest_matches is True


def test_failed_publish_changes_nothing_and_retries_after_recovery(tmp_path, clock):
    path = tmp_path / "ledger.json"
    service, ledger, authz = build_service(path, clock)
    token = authz.issue("grant-2", ORDER_ID, "write", ttl_seconds=60)
    correction = correction_from_order(
        ledger.read(ORDER_ID), VISIBLE, {"item-00000": 110}, "corr-2"
    )
    decision = service.decide(correction, token)
    before_digest = order_digest(ledger.read(ORDER_ID))
    ledger.fail_next_publish = True

    with pytest.raises(PersistenceError):
        service.publish(decision, token)
    assert order_digest(DurableLedger(path).read(ORDER_ID)) == before_digest
    assert not (tmp_path / "ledger.json.tmp").exists()

    recovered = ReconciliationService(
        DurableLedger(path), service.rulebook, authz, clock=clock
    )
    receipt = recovered.publish(decision, token)
    assert recovered.replay(receipt).ok is True


def test_grant_decision_and_publish_arrive_separately(tmp_path, clock):
    path = tmp_path / "ledger.json"
    _service, _ledger, authz = build_service(path, clock)

    token = authz.issue("grant-3", ORDER_ID, "write", ttl_seconds=60)

    decide_service = ReconciliationService(
        DurableLedger(path),
        RuleBook([TotalBalanceCap(), UniqueLineNumbers()]),
        authz,
        clock=clock,
    )
    correction = correction_from_order(
        decide_service.ledger.read(ORDER_ID),
        VISIBLE,
        {"item-00002": 60},
        "corr-3",
    )
    decision = decide_service.decide(correction, token)
    del decide_service

    publish_service = ReconciliationService(
        DurableLedger(path),
        RuleBook([TotalBalanceCap(), UniqueLineNumbers()]),
        authz,
        clock=clock,
    )
    receipt = publish_service.publish(decision, token)
    assert publish_service.ledger.read(ORDER_ID).lines["item-00002"].balance == 60

    replay_service = ReconciliationService(
        DurableLedger(path),
        RuleBook([TotalBalanceCap(), UniqueLineNumbers()]),
        authz,
        clock=clock,
    )
    assert replay_service.replay(receipt).ok is True


def test_identical_display_distinguishes_real_error_from_persisted_write(
    tmp_path, clock
):
    path_a = tmp_path / "a.json"
    path_b = tmp_path / "b.json"
    service_a, ledger_a, authz_a = build_service(path_a, clock)
    service_b, ledger_b, authz_b = build_service(path_b, clock)

    order_a = ledger_a.read(ORDER_ID)
    order_b = ledger_b.read(ORDER_ID)
    assert [line.balance for line in order_a.lines.values()] == [
        line.balance for line in order_b.lines.values()
    ]

    hidden = order_a.lines["item-00003"]
    ledger_a.replace_line(
        ORDER_ID,
        OrderLine(hidden.item_id, hidden.line_no, 500, hidden.item_token),
    )

    correction_a = correction_from_order(
        ledger_a.read(ORDER_ID), VISIBLE, {"item-00000": 120}, "corr-a"
    )
    correction_b = correction_from_order(
        order_b, VISIBLE, {"item-00000": 120}, "corr-b"
    )
    assert [
        item.balance for item in service_a.board_snapshot(ORDER_ID, VISIBLE).items
    ] == [item.balance for item in service_b.board_snapshot(ORDER_ID, VISIBLE).items]

    token_a = authz_a.issue("grant-a", ORDER_ID, "write", ttl_seconds=60)
    token_b = authz_b.issue("grant-b", ORDER_ID, "write", ttl_seconds=60)
    with pytest.raises(RuleViolationError):
        service_a.decide(correction_a, token_a)

    receipt_b = service_b.publish(service_b.decide(correction_b, token_b), token_b)
    assert service_b.replay(receipt_b).ok is True
    assert ledger_a.read(ORDER_ID).lines["item-00000"].balance == 100
    assert ledger_b.read(ORDER_ID).lines["item-00000"].balance == 120
