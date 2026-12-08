"""Cross-item rules of a full order.

Rules always evaluate the *whole* order, never just the visible fragment, so
a small change to a few lines cannot slip past an invariant that depends on
lines hidden from either image.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from reconcile.ledger import Order


class OrderRule(Protocol):
    @property
    def code(self) -> str: ...

    def check(self, order: Order) -> list[str]:
        """Return human-readable violations; an empty list means the rule holds."""


@dataclass(frozen=True)
class TotalBalanceCap:
    """The sum of every line balance must stay within the order's cap."""

    code: str = "total_balance_cap"

    def check(self, order: Order) -> list[str]:
        total = sum(line.balance for line in order.lines.values())
        if total > order.total_limit:
            return [f"total balance {total} exceeds order limit {order.total_limit}"]
        return []


@dataclass(frozen=True)
class UniqueLineNumbers:
    code: str = "unique_line_numbers"

    def check(self, order: Order) -> list[str]:
        seen: dict[int, str] = {}
        duplicates: list[str] = []
        for item_id, line in order.lines.items():
            owner = seen.get(line.line_no)
            if owner is not None:
                duplicates.append(
                    f"line_no {line.line_no} used by {owner} and {item_id}"
                )
            else:
                seen[line.line_no] = item_id
        return duplicates


@dataclass(frozen=True)
class GroupBalanceCap:
    """Sum of balances inside an item-id prefix group must stay under a cap."""

    group_prefix: str
    cap: int
    code: str = "group_balance_cap"

    def check(self, order: Order) -> list[str]:
        group_total = sum(
            line.balance
            for item_id, line in order.lines.items()
            if item_id.startswith(self.group_prefix)
        )
        if group_total > self.cap:
            return [
                f"group {self.group_prefix!r} balance {group_total} "
                f"exceeds cap {self.cap}"
            ]
        return []


class RuleBook:
    """An ordered collection of rules with a stable digest for receipts."""

    def __init__(self, rules: list[OrderRule]) -> None:
        if not rules:
            raise ValueError("a rule book needs at least one rule")
        self.rules = tuple(rules)

    @property
    def digest(self) -> str:
        spec = [
            {"code": rule.code, "params": _rule_params(rule)} for rule in self.rules
        ]
        encoded = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def evaluate(self, order: Order) -> dict[str, list[str]]:
        violations: dict[str, list[str]] = {}
        for rule in self.rules:
            found = rule.check(order)
            if found:
                violations[rule.code] = found
        return violations


def _rule_params(rule: OrderRule) -> dict:
    return {
        key: value
        for key, value in vars(rule).items()
        if key != "code" and not key.startswith("_")
    }
