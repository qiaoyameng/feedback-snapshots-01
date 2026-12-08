"""Thread-safe persistent order store and request idempotency table.

The store keeps one JSON document per order record
``{"revision": int, "status": str, "order": <canonical external dict>}``.
Commits are atomic (temp file + ``os.replace``) and serialized per order, so
a failed validation or injected late failure never touches the previously
persisted order.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any


class OrderNotFound(KeyError):
    """Raised when an order key does not exist in the store."""


class OrderStore:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._global_lock = threading.RLock()
        self._order_locks: dict[str, threading.RLock] = {}
        self._orders: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._orders = data.get("orders", {})

    def _flush_locked(self) -> None:
        tmp_path = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = {"orders": self._orders}
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)

    def order_lock(self, order_key: str) -> threading.RLock:
        with self._global_lock:
            lock = self._order_locks.get(order_key)
            if lock is None:
                lock = threading.RLock()
                self._order_locks[order_key] = lock
            return lock

    def has(self, order_key: str) -> bool:
        with self._global_lock:
            return order_key in self._orders

    def get_record(self, order_key: str) -> dict[str, Any] | None:
        with self._global_lock:
            record = self._orders.get(order_key)
            return json.loads(json.dumps(record)) if record is not None else None

    def get_order(self, order_key: str) -> dict[str, Any] | None:
        record = self.get_record(order_key)
        return record["order"] if record else None

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Deep copy of all persisted order documents (for verification)."""
        with self._global_lock:
            return json.loads(json.dumps(self._orders))

    def seed(
        self, order_key: str, order: dict[str, Any], *, status: str = "open"
    ) -> dict[str, Any]:
        record = {
            "revision": 1,
            "status": status,
            "order": json.loads(json.dumps(order)),
        }
        with self.order_lock(order_key), self._global_lock:
            self._orders[order_key] = record
            self._flush_locked()
        return json.loads(json.dumps(record))

    def commit(self, order_key: str, record: dict[str, Any]) -> dict[str, Any]:
        """Persist a new record.  Caller must hold the per-order lock."""
        with self._global_lock:
            self._orders[order_key] = record
            self._flush_locked()
        return json.loads(json.dumps(record))

    def update_status(self, order_key: str, status: str) -> dict[str, Any]:
        with self.order_lock(order_key), self._global_lock:
            record = self._orders.get(order_key)
            if record is None:
                raise OrderNotFound(order_key)
            record["status"] = status
            self._flush_locked()
            return json.loads(json.dumps(record))


class IdempotencyTable:
    """Deduplicates retries of the same ``(order_key, idempotency_key)``.

    A retry that arrives while the first attempt is still running waits for
    its outcome and replays the exact receipt instead of applying the patch
    a second time.  All bookkeeping is in-memory and request-scoped; nothing
    here references a "current order" global, so concurrent orders cannot
    bleed into each other.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], dict[str, Any]] = {}

    def begin(
        self, order_key: str, idempotency_key: str, payload_hash: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Register an attempt.

        Returns ``("owner", None)`` for the first attempt,
        ``("replay", receipt)`` for a completed identical retry, or
        ``("conflict", existing_hash)`` for a reused key with another body.
        For an in-flight attempt returns ``("wait", holder)`` where the
        holder has an ``event`` and will receive ``receipt``.
        """
        key = (order_key, idempotency_key)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                holder = {
                    "state": "in_progress",
                    "hash": payload_hash,
                    "event": threading.Event(),
                    "receipt": None,
                }
                self._records[key] = holder
                return "owner", holder
            if record["hash"] != payload_hash:
                return "conflict", record["hash"]
            if record["state"] == "done":
                return "replay", record["receipt"]
            return "wait", record

    def complete(
        self, order_key: str, idempotency_key: str, receipt: dict[str, Any]
    ) -> None:
        key = (order_key, idempotency_key)
        with self._lock:
            record = self._records.get(key)
            if record is not None:
                record["state"] = "done"
                record["receipt"] = receipt
                record["event"].set()

    def wait_for(
        self, holder: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any] | None:
        if holder["event"].wait(timeout=timeout):
            return holder["receipt"]
        return None

    def size(self) -> int:
        with self._lock:
            return len(self._records)
