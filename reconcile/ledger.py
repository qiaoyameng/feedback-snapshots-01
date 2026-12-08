"""Local order ledger with optimistic concurrency and durable read-back.

Two implementations share one protocol:

* :class:`InMemoryLedger` for fast tests and the 10k-line benchmark;
* :class:`DurableLedger` for the crash/recovery scenario, backed by an
  atomically replaced JSON file on the local machine.

Every line carries an ``item_token`` that changes when the line is deleted and
rebuilt under the same item id, so same-id reincarnations cannot pass for the
record the correction was drawn against.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from reconcile.errors import PersistenceError, VersionConflictError


@dataclass(frozen=True)
class OrderLine:
    item_id: str
    line_no: int
    balance: int
    item_token: str


@dataclass
class Order:
    order_id: str
    version: int
    total_limit: int
    lines: dict[str, OrderLine] = field(default_factory=dict)

    def digest(self) -> str:
        return order_digest(self)


def order_digest(order: Order) -> str:
    """Canonical digest of the complete persisted order, version included."""
    payload = {
        "order_id": order.order_id,
        "version": order.version,
        "total_limit": order.total_limit,
        "lines": [
            {
                "item_id": line.item_id,
                "line_no": line.line_no,
                "balance": line.balance,
                "item_token": line.item_token,
            }
            for line in sorted(order.lines.values(), key=lambda item: item.line_no)
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class Ledger(Protocol):
    def read(self, order_id: str) -> Order: ...

    def commit(
        self,
        order_id: str,
        expected_version: int,
        expected_tokens: dict[str, str],
        new_balances: dict[str, int],
    ) -> Order: ...

    def seed(self, order: Order) -> None: ...


def _apply_commit(
    current: Order,
    expected_version: int,
    expected_tokens: dict[str, str],
    new_balances: dict[str, int],
) -> Order:
    next_lines = dict(current.lines)
    for item_id in new_balances:
        line = next_lines.get(item_id)
        if line is None:
            raise VersionConflictError(
                current.order_id,
                expected_version,
                current.version,
                reason="item_missing",
                key=item_id,
            )
        expected_token = expected_tokens[item_id]
        if line.item_token != expected_token:
            raise VersionConflictError(
                current.order_id,
                expected_version,
                current.version,
                reason="item_reincarnated",
                key=item_id,
                expected_item_id=expected_token,
                found_item_id=line.item_token,
            )
    if current.version != expected_version:
        raise VersionConflictError(current.order_id, expected_version, current.version)
    for item_id, new_balance in new_balances.items():
        line = next_lines[item_id]
        next_lines[item_id] = OrderLine(
            item_id=line.item_id,
            line_no=line.line_no,
            balance=new_balance,
            item_token=line.item_token,
        )
    return Order(
        order_id=current.order_id,
        version=current.version + 1,
        total_limit=current.total_limit,
        lines=next_lines,
    )


class InMemoryLedger:
    def __init__(self) -> None:
        self._orders: dict[str, Order] = {}

    def seed(self, order: Order) -> None:
        self._orders[order.order_id] = copy.deepcopy(order)

    def read(self, order_id: str) -> Order:
        stored = self._orders[order_id]
        return Order(
            order_id=stored.order_id,
            version=stored.version,
            total_limit=stored.total_limit,
            lines=dict(stored.lines),
        )

    def commit(
        self,
        order_id: str,
        expected_version: int,
        expected_tokens: dict[str, str],
        new_balances: dict[str, int],
    ) -> Order:
        current = self.read(order_id)
        updated = _apply_commit(
            current, expected_version, expected_tokens, new_balances
        )
        self._orders[order_id] = Order(
            order_id=updated.order_id,
            version=updated.version,
            total_limit=updated.total_limit,
            lines=dict(updated.lines),
        )
        return updated

    def replace_line(self, order_id: str, line: OrderLine) -> None:
        """Test helper: delete and rebuild a line under the same item id."""
        order = self._orders[order_id]
        order.lines[line.item_id] = line
        order.version += 1

    def delete_line(self, order_id: str, item_id: str) -> None:
        """Test helper: remove a line outright."""
        order = self._orders[order_id]
        del order.lines[item_id]
        order.version += 1

    def touch(self, order_id: str) -> None:
        """Test helper: bump the version without touching the fragment."""
        self._orders[order_id].version += 1


def _encode_order(order: Order) -> dict:
    return {
        "order_id": order.order_id,
        "version": order.version,
        "total_limit": order.total_limit,
        "lines": [
            {
                "item_id": line.item_id,
                "line_no": line.line_no,
                "balance": line.balance,
                "item_token": line.item_token,
            }
            for line in order.lines.values()
        ],
    }


def _decode_order(payload: dict) -> Order:
    return Order(
        order_id=payload["order_id"],
        version=payload["version"],
        total_limit=payload["total_limit"],
        lines={
            raw["item_id"]: OrderLine(
                item_id=raw["item_id"],
                line_no=raw["line_no"],
                balance=raw["balance"],
                item_token=raw["item_token"],
            )
            for raw in payload["lines"]
        },
    )


class DurableLedger:
    """JSON-file ledger where every commit is atomic and every read hits disk."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.fail_next_publish = False
        if not self.path.exists():
            self._write_all({"orders": {}})

    def _read_all(self) -> dict:
        with self.path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def _write_all(self, payload: dict) -> None:
        tmp_path = self.path.with_name(f"{self.path.name}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise PersistenceError(f"durable write failed: {exc}") from exc

    def seed(self, order: Order) -> None:
        payload = self._read_all()
        payload["orders"][order.order_id] = _encode_order(order)
        self._write_all(payload)

    def read(self, order_id: str) -> Order:
        payload = self._read_all()
        if order_id not in payload["orders"]:
            raise KeyError(order_id)
        return _decode_order(payload["orders"][order_id])

    def replace_line(self, order_id: str, line: OrderLine) -> None:
        """Test helper: delete and rebuild a line under the same item id."""
        payload = self._read_all()
        order = _decode_order(payload["orders"][order_id])
        order.lines[line.item_id] = line
        order.version += 1
        payload["orders"][order_id] = _encode_order(order)
        self._write_all(payload)

    def delete_line(self, order_id: str, item_id: str) -> None:
        """Test helper: remove a line outright."""
        payload = self._read_all()
        order = _decode_order(payload["orders"][order_id])
        del order.lines[item_id]
        order.version += 1
        payload["orders"][order_id] = _encode_order(order)
        self._write_all(payload)

    def commit(
        self,
        order_id: str,
        expected_version: int,
        expected_tokens: dict[str, str],
        new_balances: dict[str, int],
    ) -> Order:
        if self.fail_next_publish:
            self.fail_next_publish = False
            raise PersistenceError("simulated publish failure before durable write")
        payload = self._read_all()
        if order_id not in payload["orders"]:
            raise KeyError(order_id)
        current = _decode_order(payload["orders"][order_id])
        updated = _apply_commit(
            current, expected_version, expected_tokens, new_balances
        )
        payload["orders"][order_id] = _encode_order(updated)
        self._write_all(payload)
        return self.read(order_id)
