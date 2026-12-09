"""Business delta construction between two issued versions."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable

from .compute import metric_universe
from .model import Metric, Transaction, as_money, money_text


def _payload_or_empty(metric: Metric, values: dict[Metric, dict[str, Any]]) -> dict[str, Any]:
    return values.get(metric) or {
        "kind": metric.kind,
        "label": metric.label,
        "region": metric.region,
        "expense_type": metric.expense_type,
        "amount": "0.00",
        "state": "empty",
        "transaction_count": 0,
        "valid_transaction_count": 0,
        "cell_count": 0,
    }


def _metric_json(metric: Metric, old: dict, new: dict) -> dict[str, Any]:
    before = as_money(old["amount"])
    after = as_money(new["amount"])
    return {
        "metric": metric.label,
        "kind": metric.kind,
        "region": metric.region,
        "expense_type": metric.expense_type,
        "before": money_text(before),
        "after": money_text(after),
        "delta": money_text(after - before),
        "before_state": old.get("state"),
        "after_state": new.get("state"),
        "state_transition": f'{old.get("state")}->{new.get("state")}',
        "changed": before != after or old.get("state") != new.get("state"),
    }


def _entry_change(old: Transaction | None, new: Transaction | None) -> dict[str, Any]:
    transaction = new or old
    entry_id = transaction.entry_id
    store_id = transaction.store_id
    before_amount = old.amount if old is not None else Decimal("0.00")
    after_amount = new.amount if new is not None else Decimal("0.00")
    if old is None:
        movement = "entered"
    elif new is None:
        movement = "left"
    elif old.cell != new.cell:
        movement = "moved"
    elif old.amount != new.amount or old.kind != new.kind:
        movement = "amount_changed"
    else:
        movement = "unchanged"
    return {
        "entry_id": entry_id,
        "store_id": store_id,
        "movement": movement,
        "before": None if old is None else old.contribution_json(),
        "after": None if new is None else new.contribution_json(),
        "before_cell": None if old is None else old.cell.label,
        "after_cell": None if new is None else new.cell.label,
        "before_amount": money_text(before_amount),
        "after_amount": money_text(after_amount),
        "amount_delta": money_text(after_amount - before_amount),
    }


def build_delta(
    *,
    from_version_id: str | None,
    to_version_id: str,
    old_transactions: Iterable[Transaction],
    new_transactions: Iterable[Transaction],
    old_values: dict[Metric, dict[str, Any]],
    new_values: dict[Metric, dict[str, Any]],
    cache_repairs: Iterable[Metric] = (),
    affected_metrics: Iterable[Metric] = (),
    recomputed_metrics: Iterable[Metric] = (),
    cache_hits: Iterable[Metric] = (),
) -> dict[str, Any]:
    """Build the delta report.

    ``entries`` traces each confirmed entry version that entered, left, moved
    or changed amount.  ``cells`` traces the old cell, the new cell and their
    subtotal changes.  ``subtotals`` contains region/expense-type and grand
    totals, so both sides of a move are visible.

    ``cache_repairs`` is explicitly separated: a metric recomputed because
    its local cache was missing is not a business difference.
    """
    old_by_entry = {
        (transaction.store_id, transaction.entry_id): transaction
        for transaction in old_transactions
    }
    new_by_entry = {
        (transaction.store_id, transaction.entry_id): transaction
        for transaction in new_transactions
    }
    all_entry_ids = sorted(set(old_by_entry) | set(new_by_entry))

    entries = []
    for entry_id in all_entry_ids:
        change = _entry_change(old_by_entry.get(entry_id), new_by_entry.get(entry_id))
        if change["movement"] != "unchanged":
            entries.append(change)

    repair_set = {metric.label for metric in cache_repairs}
    affected_set = {metric.label for metric in affected_metrics}
    recomputed_set = {metric.label for metric in recomputed_metrics}
    hit_set = {metric.label for metric in cache_hits}

    metrics = metric_universe(old_transactions, new_transactions)
    cell_changes = []
    subtotal_changes = []
    for metric in metrics:
        # A cache repair can change nothing in the business report.  If its
        # rebuilt value differs from the stored one, that is a repair
        # discrepancy, not a business delta, and it is reported separately.
        if metric.label in repair_set and metric.label not in affected_set:
            continue
        item = _metric_json(
            metric,
            _payload_or_empty(metric, old_values),
            _payload_or_empty(metric, new_values),
        )
        if not item["changed"] and metric.label not in affected_set:
            continue
        item["business_delta"] = metric.label in affected_set
        if metric.kind == "cell":
            cell_changes.append(item)
        else:
            subtotal_changes.append(item)

    repair_items = []
    for metric in cache_repairs:
        old = _payload_or_empty(metric, old_values)
        new = _payload_or_empty(metric, new_values)
        repair_items.append(
            {
                **_metric_json(metric, old, new),
                "business_delta": False,
                "reason": "cache_missing_recovered_from_source",
                "note": "Recomputed from raw transactions to repair a missing cache; not a business difference.",
            }
        )

    return {
        "from_version": from_version_id,
        "to_version": to_version_id,
        "entries": entries,
        "moved_out": [
            entry for entry in entries if entry["movement"] in {"moved", "left"}
        ],
        "moved_in": [
            entry for entry in entries if entry["movement"] in {"moved", "entered"}
        ],
        "moved_out_entries": [entry for entry in entries if entry["movement"] in {"moved", "left"}],
        "moved_in_entries": [entry for entry in entries if entry["movement"] in {"moved", "entered"}],
        "cells": cell_changes,
        "subtotals": subtotal_changes,
        "cache_repairs": repair_items,
        "scope": {
            "affected_metrics": sorted(affected_set),
            "recomputed_metrics": sorted(recomputed_set),
            "cache_hit_metrics": sorted(hit_set),
            "cache_repair_metrics": sorted(repair_set),
        },
        "totals": _metric_json(
            Metric.grand_metric(),
            _payload_or_empty(Metric.grand_metric(), old_values),
            _payload_or_empty(Metric.grand_metric(), new_values),
        ),
        "summary": {
            "entries_changed": len(entries),
            "cells_changed": len(cell_changes),
            "subtotals_changed": len(subtotal_changes),
            "cache_repairs": len(repair_items),
            "business_delta": bool(entries or cell_changes or subtotal_changes),
        },
    }
