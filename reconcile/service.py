"""Reconciliation service: fragment intake, full-order revalidation, publish.

The flow has three separately arriving stages:

1. an authorization token is issued and handed over out-of-band;
2. :meth:`ReconciliationService.decide` validates a correction against the
   *current complete* order without mutating anything;
3. :meth:`ReconciliationService.publish` re-opens the grant, commits with
   optimistic concurrency, reads the result back from storage and issues a
   receipt that can be recomputed after a crash.

The legacy :func:`legacy_fragment_entrypoint` is kept on purpose: it is the
old board-only reading that validates the fragment and nothing else, so the
tests can prove it accepts a change that the full-order service rejects.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from reconcile.errors import (
    AuthorizationError,
    RuleViolationError,
    VersionConflictError,
)
from reconcile.ledger import Ledger, Order, OrderLine, order_digest
from reconcile.materials import (
    BoardMaterial,
    CorrectionMaterial,
    ItemFragment,
    board_fragment_rows,
    correction_fragment_rows,
)

if TYPE_CHECKING:
    from reconcile.authz import AuthorizationRegistry
    from reconcile.rules import RuleBook


@dataclass(frozen=True)
class Decision:
    """A validated, not-yet-published write-back proposal."""

    correction_id: str
    order_id: str
    grant_id: str
    expected_version: int
    expected_tokens: dict[str, str]
    new_balances: dict[str, int]
    base_digest: str
    rulebook_digest: str
    decided_at: float

    def canonical(self) -> bytes:
        payload = {
            "correction_id": self.correction_id,
            "order_id": self.order_id,
            "grant_id": self.grant_id,
            "expected_version": self.expected_version,
            "expected_tokens": self.expected_tokens,
            "new_balances": self.new_balances,
            "base_digest": self.base_digest,
            "rulebook_digest": self.rulebook_digest,
            "decided_at": self.decided_at,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Receipt:
    """Durable proof of a publish; every field is recomputable later."""

    receipt_id: str
    correction_id: str
    order_id: str
    grant_id: str
    base_version: int
    committed_version: int
    changes: dict[str, int]
    base_digest: str
    post_digest: str
    rulebook_digest: str
    published_at: float
    receipt_digest: str

    def canonical(self) -> bytes:
        payload = {
            "receipt_id": self.receipt_id,
            "correction_id": self.correction_id,
            "order_id": self.order_id,
            "grant_id": self.grant_id,
            "base_version": self.base_version,
            "committed_version": self.committed_version,
            "changes": self.changes,
            "base_digest": self.base_digest,
            "post_digest": self.post_digest,
            "rulebook_digest": self.rulebook_digest,
            "published_at": self.published_at,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class ReplayResult:
    receipt_digest_matches: bool
    rulebook_digest_matches: bool
    stored_version_matches: bool
    stored_digest_matches: bool
    rules_hold_now: bool

    @property
    def ok(self) -> bool:
        return all(
            (
                self.receipt_digest_matches,
                self.rulebook_digest_matches,
                self.stored_version_matches,
                self.stored_digest_matches,
                self.rules_hold_now,
            )
        )


def receipt_digest(receipt_fields: dict) -> str:
    encoded = json.dumps(receipt_fields, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def legacy_fragment_entrypoint(
    board: BoardMaterial, correction: CorrectionMaterial
) -> dict[str, object]:
    """The old board-based reading.

    It only proves that both images show the same fragment and that each
    requested value sits inside the line's editable range. It never opens the
    full order, so a hidden line can push the completed order over its cap.
    """
    if board.order_id != correction.order_id:
        raise ValueError("materials do not belong to the same order")
    if board_fragment_rows(board) != correction_fragment_rows(correction):
        raise ValueError("fragment rows differ between the two images")
    for line in correction.items:
        if not line.min_balance <= line.new_balance <= line.max_balance:
            raise ValueError(f"line {line.item_id} leaves its editable range")
    return {
        "accepted": True,
        "mode": "legacy_fragment_only",
        "checked_lines": len(correction.items),
    }


class ReconciliationService:
    def __init__(
        self,
        ledger: Ledger,
        rulebook: RuleBook,
        authz: AuthorizationRegistry,
        *,
        clock=time.time,
    ) -> None:
        self.ledger = ledger
        self.rulebook = rulebook
        self.authz = authz
        self._clock = clock

    def board_snapshot(
        self,
        order_id: str,
        visible_line_nos: frozenset[int],
        token: str | None = None,
    ) -> BoardMaterial:
        """Render the current visible fragment as a kanban material.

        A read-only grant is enough here; write grants are accepted too.
        """
        order = self.ledger.read(order_id)
        if token is not None:
            self.authz.authorize(token, order_id, frozenset(), need_write=False)
        visible = tuple(
            ItemFragment(
                item_id=line.item_id, line_no=line.line_no, balance=line.balance
            )
            for line in sorted(order.lines.values(), key=lambda item: item.line_no)
            if line.line_no in visible_line_nos
        )
        return BoardMaterial(
            order_id=order_id,
            snapshot_version=order.version,
            captured_at=datetime.now(UTC),
            items=visible,
        )

    def decide(self, correction: CorrectionMaterial, token: str) -> Decision:
        """Validate a correction against the current complete order."""
        item_ids = frozenset(line.item_id for line in correction.items)
        grant = self.authz.authorize(
            token, correction.order_id, item_ids, need_write=True
        )
        order = self.ledger.read(correction.order_id)
        expected_tokens = self._check_origin(correction, order)
        candidate = self._build_candidate(order, correction)
        violations = self.rulebook.evaluate(candidate)
        if violations:
            raise RuleViolationError(violations)
        return Decision(
            correction_id=correction.correction_id,
            order_id=correction.order_id,
            grant_id=grant.grant_id,
            expected_version=order.version,
            expected_tokens=expected_tokens,
            new_balances={line.item_id: line.new_balance for line in correction.items},
            base_digest=order_digest(order),
            rulebook_digest=self.rulebook.digest,
            decided_at=self._clock(),
        )

    def publish(self, decision: Decision, token: str) -> Receipt:
        """Re-check the grant, commit optimistically and read the result back."""
        grant = self.authz.authorize(
            token,
            decision.order_id,
            frozenset(decision.new_balances),
            need_write=True,
        )
        if grant.grant_id != decision.grant_id:
            raise AuthorizationError(
                "publish token does not match the grant that made the decision"
            )
        committed = self.ledger.commit(
            decision.order_id,
            decision.expected_version,
            decision.expected_tokens,
            decision.new_balances,
        )
        read_back = self.ledger.read(decision.order_id)
        if read_back != committed:
            raise VersionConflictError(
                decision.order_id,
                decision.expected_version,
                read_back.version,
                reason="read_back_mismatch",
            )
        post_digest = order_digest(read_back)
        fields = {
            "receipt_id": f"rcpt-{decision.correction_id}",
            "correction_id": decision.correction_id,
            "order_id": decision.order_id,
            "grant_id": grant.grant_id,
            "base_version": decision.expected_version,
            "committed_version": read_back.version,
            "changes": decision.new_balances,
            "base_digest": decision.base_digest,
            "post_digest": post_digest,
            "rulebook_digest": decision.rulebook_digest,
            "published_at": self._clock(),
        }
        return Receipt(
            receipt_id=fields["receipt_id"],
            correction_id=fields["correction_id"],
            order_id=fields["order_id"],
            grant_id=fields["grant_id"],
            base_version=fields["base_version"],
            committed_version=fields["committed_version"],
            changes=dict(fields["changes"]),
            base_digest=fields["base_digest"],
            post_digest=fields["post_digest"],
            rulebook_digest=fields["rulebook_digest"],
            published_at=fields["published_at"],
            receipt_digest=receipt_digest(fields),
        )

    def replay(self, receipt: Receipt) -> ReplayResult:
        """Recompute every claim of a receipt against durable storage."""
        order = self.ledger.read(receipt.order_id)
        recomputed_digest = receipt_digest(
            {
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
        )
        return ReplayResult(
            receipt_digest_matches=recomputed_digest == receipt.receipt_digest,
            rulebook_digest_matches=self.rulebook.digest == receipt.rulebook_digest,
            stored_version_matches=order.version == receipt.committed_version,
            stored_digest_matches=order_digest(order) == receipt.post_digest,
            rules_hold_now=not self.rulebook.evaluate(order),
        )

    @staticmethod
    def _check_origin(correction: CorrectionMaterial, order: Order) -> dict[str, str]:
        expected_tokens: dict[str, str] = {}
        for line in correction.items:
            current = order.lines.get(line.item_id)
            if current is None:
                raise VersionConflictError(
                    order.order_id,
                    correction.origin_version,
                    order.version,
                    reason="item_missing",
                    key=line.item_id,
                )
            if current.item_token != line.origin_item_token:
                raise VersionConflictError(
                    order.order_id,
                    correction.origin_version,
                    order.version,
                    reason="item_reincarnated",
                    key=line.item_id,
                    expected_item_id=line.origin_item_token,
                    found_item_id=current.item_token,
                )
            if current.line_no != line.line_no:
                raise VersionConflictError(
                    order.order_id,
                    correction.origin_version,
                    order.version,
                    reason="line_moved",
                    key=line.item_id,
                )
            expected_tokens[line.item_id] = current.item_token
        return expected_tokens

    @staticmethod
    def _build_candidate(order: Order, correction: CorrectionMaterial) -> Order:
        changes = {line.item_id: line.new_balance for line in correction.items}
        next_lines = dict(order.lines)
        for item_id, new_balance in changes.items():
            current = next_lines[item_id]
            next_lines[item_id] = OrderLine(
                item_id=current.item_id,
                line_no=current.line_no,
                balance=new_balance,
                item_token=current.item_token,
            )
        return Order(
            order_id=order.order_id,
            version=order.version,
            total_limit=order.total_limit,
            lines=next_lines,
        )
