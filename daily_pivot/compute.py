"""Pivot cell and subtotal computation.

All functions in this module are deterministic and only depend on their
arguments.  That property is what makes them safe to use as Joblib cached
tasks and what lets the engine decide precisely which cached values are
affected by a correction.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Sequence

from .model import Metric, Transaction, as_money, money_text


def metric_dependencies(
    metric: Metric, transactions: Iterable[Transaction]
) -> tuple[tuple, ...]:
    """Return the sorted dependency set used as the Joblib cache key."""
    selected = []
    for transaction in transactions:
        if metric.kind == "cell":
            if (
                transaction.region != metric.region
                or transaction.expense_type != metric.expense_type
            ):
                continue
        elif metric.kind == "region":
            if transaction.region != metric.region:
                continue
        elif metric.kind == "type":
            if transaction.expense_type != metric.expense_type:
                continue
        selected.append(transaction)
    selected.sort(
        key=lambda t: (t.store_id, t.entry_id, t.revision, t.kind, t.region, t.expense_type)
    )
    return tuple(transaction.as_dependency() for transaction in selected)


def _cell_state(amount: Decimal, count: int, valid_count: int) -> str:
    if count == 0:
        return "empty"
    if valid_count == 0:
        # Transactions exist but none of them is a non-zero charge: a
        # reversal-only cell or a cell of zero-amount entries.
        return "no_valid_transaction"
    if amount == 0:
        # Real contributions cancel each other (including reversals).
        return "offset_to_zero"
    return "nonzero"


def compute_metric(metric: Metric, dependencies: Sequence[tuple]) -> dict:
    """Compute a metric payload from its dependency tuples.

    The payload deliberately records transaction counts and contribution
    details so that the caller can distinguish:

    * a cell with no valid transaction (``empty``);
    * a cell whose entries offset to zero (``offset_to_zero``);
    * a cell containing only reversals (``reversal_only``).
    """
    transactions = [Transaction.from_dependency(item) for item in dependencies]
    amount = as_money(sum((transaction.amount for transaction in transactions), Decimal(0)))
    valid_count = sum(1 for transaction in transactions if transaction.is_valid_transaction)
    reversal_count = sum(1 for transaction in transactions if transaction.is_reversal)
    state = _cell_state(amount, len(transactions), valid_count)

    if metric.kind == "cell":
        cell_count = 1 if transactions else 0
    else:
        cell_count = len({transaction.cell for transaction in transactions})

    return {
        "kind": metric.kind,
        "label": metric.label,
        "region": metric.region,
        "expense_type": metric.expense_type,
        "amount": money_text(amount),
        "state": state,
        "is_empty": state == "empty",
        "is_offset_to_zero": state == "offset_to_zero",
        "is_no_valid_transaction": state == "no_valid_transaction",
        "has_transactions": bool(transactions),
        "has_valid_transactions": valid_count > 0,
        "transaction_count": len(transactions),
        "valid_transaction_count": valid_count,
        "reversal_count": reversal_count,
        "cell_count": cell_count,
        "contributions": [
            transaction.contribution_json() for transaction in transactions
        ],
        "dependency_count": len(dependencies),
    }


def compute_metric_cached(
    kind: str, region: str, expense_type: str, dependencies: tuple
) -> dict:
    """Module-level Joblib task body, kept pickle-friendly.

    ``region`` and ``expense_type`` use empty strings for metrics that do not
    need them.
    """
    metric = Metric(
        kind,
        region or None,
        expense_type or None,
    )
    return compute_metric(metric, dependencies)


def metric_universe(
    *transaction_sets: Iterable[Transaction],
    regions: Iterable[str] = (),
    expense_types: Iterable[str] = (),
    cells: Iterable[tuple[str, str]] = (),
) -> tuple[Metric, ...]:
    """Build all cell and subtotal metrics that must exist in a version.

    ``regions``, ``expense_types`` and ``cells`` describe the report grid.
    They let the report contain explicit empty cells that have no transaction
    at all.  Cells present in the data are always included.
    """
    region_set: set[str] = set(regions)
    type_set: set[str] = set(expense_types)
    cell_set: set[tuple[str, str]] = set(cells)
    for transactions in transaction_sets:
        for transaction in transactions:
            region_set.add(transaction.region)
            type_set.add(transaction.expense_type)
            cell_set.add((transaction.region, transaction.expense_type))

    # A fully declared grid is the cross-product of its regions and types.
    if regions and expense_types:
        cell_set |= {(region, expense_type) for region in region_set for expense_type in type_set}

    metrics: list[Metric] = []
    metrics.extend(
        Metric.cell_metric(region, expense_type)
        for region, expense_type in sorted(cell_set)
    )
    metrics.extend(Metric.region_metric(region) for region in sorted(region_set))
    metrics.extend(Metric.type_metric(expense_type) for expense_type in sorted(type_set))
    metrics.append(Metric.grand_metric())
    return tuple(metrics)


