"""End-to-end behavior of the reconciliation service."""

from __future__ import annotations

import pytest

from reconcile import (
    AuthorizationError,
    InMemoryLedger,
    OrderLine,
    ReconciliationService,
    RuleViolationError,
    VersionConflictError,
    legacy_fragment_entrypoint,
    order_digest,
)
from reconcile.scenario import build_order, correction_from_order
from reconcile.service import receipt_digest
from tests.reconciliation.conftest import ORDER_ID, VISIBLE


def change_hidden_balance(ledger, item_id: str, new_balance: int) -> None:
    order = ledger.read(ORDER_ID)
    old = order.lines[item_id]
    ledger.replace_line(
        ORDER_ID,
        OrderLine(
            item_id=old.item_id,
            line_no=old.line_no,
            balance=new_balance,
            item_token=old.item_token,
        ),
    )


def test_legacy_entrypoint_accepts_what_full_order_revalidation_rejects(
    service, ledger, images, write_token
):
    board, correction = images
    assert legacy_fragment_entrypoint(board, correction)["accepted"] is True

    change_hidden_balance(ledger, "item-00001", 310)
    fresh_board = service.board_snapshot(ORDER_ID, VISIBLE)
    assert fresh_board.snapshot_version != board.snapshot_version
    assert list(fresh_board.items[0].__dataclass_fields__)  # visible rows still render

    with pytest.raises(RuleViolationError) as excinfo:
        service.decide(correction, write_token)
    assert "total_balance_cap" in excinfo.value.violations


def test_hidden_line_change_keeps_fragment_but_moves_version(
    service, ledger, images, write_token
):
    board, correction = images
    change_hidden_balance(ledger, "item-00003", 320)
    fresh_board = service.board_snapshot(ORDER_ID, VISIBLE)
    assert [row.balance for row in fresh_board.items] == [
        row.balance for row in board.items
    ]
    assert fresh_board.snapshot_version == board.snapshot_version + 1

    decision = service.decide(correction, write_token)
    assert decision.expected_version == fresh_board.snapshot_version


def test_legal_change_publishes_and_reads_back(service, ledger, images, write_token):
    _, correction = images
    before_digest = order_digest(ledger.read(ORDER_ID))

    decision = service.decide(correction, write_token)
    receipt = service.publish(decision, write_token)

    stored = ledger.read(ORDER_ID)
    assert stored.version == receipt.committed_version == 2
    assert stored.lines["item-00000"].balance == 120
    assert order_digest(stored) == receipt.post_digest
    assert receipt.base_digest == before_digest

    replay = service.replay(receipt)
    assert replay.ok is True


def test_genuine_error_is_distinguishable_from_a_persisted_read_back(
    service, ledger, images, write_token
):
    _, legal_correction = images
    illegal_correction = correction_from_order(
        ledger.read(ORDER_ID),
        VISIBLE,
        {"item-00000": 900},
        correction_id="corr-illegal",
    )
    untouched_digest = order_digest(ledger.read(ORDER_ID))

    with pytest.raises(RuleViolationError):
        service.decide(illegal_correction, write_token)
    assert order_digest(ledger.read(ORDER_ID)) == untouched_digest

    decision = service.decide(legal_correction, write_token)
    service.publish(decision, write_token)
    assert order_digest(ledger.read(ORDER_ID)) != untouched_digest


def test_read_only_grant_cannot_change_finished_order(service, images, read_token):
    _, correction = images
    with pytest.raises(AuthorizationError):
        service.decide(correction, read_token)


def test_read_only_grant_can_render_board_snapshot(service, read_token):
    snapshot = service.board_snapshot(ORDER_ID, VISIBLE, token=read_token)
    assert snapshot.order_id == ORDER_ID
    assert len(snapshot.items) == len(VISIBLE)


def test_revoked_grant_is_rejected(service, ledger, images, authz):
    _, correction = images
    token = authz.issue("grant-doomed", ORDER_ID, "write", ttl_seconds=60)
    authz.revoke("grant-doomed")
    with pytest.raises(AuthorizationError):
        service.decide(correction, token)
    assert ledger.read(ORDER_ID).version == 1


def test_expired_grant_is_rejected(service, images, authz, clock):
    _, correction = images
    token = authz.issue("grant-short", ORDER_ID, "write", ttl_seconds=10)
    clock.advance(11)
    with pytest.raises(AuthorizationError):
        service.decide(correction, token)


def test_scoped_grant_rejects_change_outside_its_lines(service, images, authz):
    _, correction = images
    token = authz.issue(
        "grant-narrow",
        ORDER_ID,
        "write",
        ttl_seconds=60,
        allowed_item_ids=frozenset({"item-00002"}),
    )
    with pytest.raises(AuthorizationError):
        service.decide(correction, token)


def test_tampered_grant_token_is_rejected(service, images):
    _, correction = images
    with pytest.raises(AuthorizationError):
        service.decide(correction, "grant-write.deadbeef")


def test_version_conflict_when_order_moved_between_decide_and_publish(
    service, ledger, images, write_token
):
    _, correction = images
    decision = service.decide(correction, write_token)
    ledger.touch(ORDER_ID)
    with pytest.raises(VersionConflictError) as excinfo:
        service.publish(decision, write_token)
    assert excinfo.value.reason == "version_moved"
    assert ledger.read(ORDER_ID).lines["item-00000"].balance == 100


def test_deleted_and_rebuilt_same_id_item_conflicts_at_decide(
    service, ledger, images, write_token
):
    _, correction = images
    old = ledger.read(ORDER_ID).lines["item-00002"]
    ledger.delete_line(ORDER_ID, "item-00002")
    ledger.replace_line(
        ORDER_ID,
        OrderLine(
            item_id="item-00002",
            line_no=old.line_no,
            balance=old.balance,
            item_token="token-00002-reborn",
        ),
    )
    with pytest.raises(VersionConflictError) as excinfo:
        service.decide(correction, write_token)
    assert excinfo.value.reason == "item_reincarnated"
    assert excinfo.value.key == "item-00002"


def test_deleted_item_conflicts_as_missing(service, ledger, images, write_token):
    _, correction = images
    ledger.delete_line(ORDER_ID, "item-00004")
    with pytest.raises(VersionConflictError) as excinfo:
        service.decide(correction, write_token)
    assert excinfo.value.reason == "item_missing"


def test_reincarnation_between_decide_and_publish_conflicts(
    service, ledger, images, write_token
):
    _, correction = images
    decision = service.decide(correction, write_token)
    old = ledger.read(ORDER_ID).lines["item-00000"]
    ledger.replace_line(
        ORDER_ID,
        OrderLine(
            item_id=old.item_id,
            line_no=old.line_no,
            balance=old.balance,
            item_token="token-00000-reborn",
        ),
    )
    with pytest.raises(VersionConflictError) as excinfo:
        service.publish(decision, write_token)
    assert excinfo.value.reason == "item_reincarnated"


def test_cross_item_group_rule_cannot_be_bypassed(rulebook, authz, clock):
    ledger = InMemoryLedger()
    ledger.seed(build_order("ord-group", [100, 200, 50], total_limit=1_000_000))
    service = ReconciliationService(ledger, rulebook, authz, clock=clock)
    token = authz.issue("grant-group", "ord-group", "write", ttl_seconds=60)
    correction = correction_from_order(
        ledger.read("ord-group"),
        frozenset({0}),
        {"item-00000": 520},
        correction_id="corr-group",
    )
    with pytest.raises(RuleViolationError) as excinfo:
        service.decide(correction, token)
    assert "group_balance_cap" in excinfo.value.violations


def test_receipt_digest_is_recomputable(service, images, write_token):
    _, correction = images
    receipt = service.publish(service.decide(correction, write_token), write_token)
    fields = {
        "receipt_id": receipt.receipt_id,
        "correction_id": receipt.correction_id,
        "order_id": receipt.order_id,
        "grant_id": receipt.grant_id,
        "base_version": receipt.base_version,
        "committed_version": receipt.committed_version,
        "changes": receipt.changes,
        "base_digest": receipt.base_digest,
        "post_digest": receipt.post_digest,
        "rulebook_digest": receipt.rulebook_digest,
        "published_at": receipt.published_at,
    }
    assert receipt_digest(fields) == receipt.receipt_digest
