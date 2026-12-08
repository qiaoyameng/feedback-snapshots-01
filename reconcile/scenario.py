"""Factories for repeatable reconciliation scenarios and test data."""

from __future__ import annotations

from datetime import UTC, datetime

from reconcile.ledger import Order, OrderLine
from reconcile.materials import (
    BoardMaterial,
    CorrectionLine,
    CorrectionMaterial,
    ItemFragment,
)


def build_order(
    order_id: str,
    balances: list[int],
    total_limit: int,
    *,
    version: int = 1,
    id_prefix: str = "item",
) -> Order:
    """Build an order whose lines are numbered 0..n-1 with unique tokens."""
    lines = {
        f"{id_prefix}-{index:05d}": OrderLine(
            item_id=f"{id_prefix}-{index:05d}",
            line_no=index,
            balance=balance,
            item_token=f"token-{index:05d}-v1",
        )
        for index, balance in enumerate(balances)
    }
    return Order(
        order_id=order_id,
        version=version,
        total_limit=total_limit,
        lines=lines,
    )


def build_large_order(
    order_id: str,
    line_count: int = 10_000,
    *,
    balance: int = 100,
    total_limit: int | None = None,
) -> Order:
    """Build the 10k-line order used by the performance script."""
    balances = [balance] * line_count
    if total_limit is None:
        total_limit = balance * line_count
    return build_order(order_id, balances, total_limit)


def board_from_order(order: Order, visible_line_nos: frozenset[int]) -> BoardMaterial:
    items = tuple(
        ItemFragment(item_id=line.item_id, line_no=line.line_no, balance=line.balance)
        for line in sorted(order.lines.values(), key=lambda item: item.line_no)
        if line.line_no in visible_line_nos
    )
    return BoardMaterial(
        order_id=order.order_id,
        snapshot_version=order.version,
        captured_at=datetime.now(UTC),
        items=items,
    )


def correction_from_order(
    order: Order,
    visible_line_nos: frozenset[int],
    new_balances: dict[str, int],
    correction_id: str,
    *,
    editable_slack: int = 1_000,
) -> CorrectionMaterial:
    """Build a correction image whose visible rows match a board image."""
    lines: list[CorrectionLine] = []
    for line in sorted(order.lines.values(), key=lambda item: item.line_no):
        if line.line_no not in visible_line_nos:
            continue
        new_balance = new_balances.get(line.item_id, line.balance)
        lines.append(
            CorrectionLine(
                item_id=line.item_id,
                line_no=line.line_no,
                balance=line.balance,
                new_balance=new_balance,
                origin_item_token=line.item_token,
                min_balance=line.balance - editable_slack,
                max_balance=line.balance + editable_slack,
            )
        )
    return CorrectionMaterial(
        correction_id=correction_id,
        order_id=order.order_id,
        snapshot_version=order.version,
        origin_version=order.version,
        captured_at=datetime.now(UTC),
        items=tuple(lines),
    )
