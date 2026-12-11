"""Persistent idempotency ledger.

Recovery after an interruption must never apply the same confirmation or the
same discrepancy recognition twice.  Every state-changing application carries a
stable event id; the ledger records it atomically and ``apply_once`` runs the
producer at most once.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class IdempotencyLedger:
    """JSON-file backed set of applied event ids."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._applied: dict[str, dict[str, Any]] = {}
        if self.path is not None and self.path.exists():
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {"applied": {}}
        self._applied = dict(data.get("applied", {}))

    def _flush(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"applied": self._applied}, ensure_ascii=False, indent=2, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def was_applied(self, event_id: str) -> bool:
        return event_id in self._applied

    def applied_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._applied))

    def record(self, event_id: str, reference: str = "") -> bool:
        """Record an event. Returns ``True`` when newly recorded."""
        if event_id in self._applied:
            return False
        self._applied[event_id] = {"reference": reference, "at": _utc_now_iso()}
        self._flush()
        return True

    def apply_once(
        self,
        event_id: str,
        producer: Callable[[], T],
        *,
        reference: str = "",
    ) -> tuple[T | None, bool]:
        """Run ``producer`` only if ``event_id`` has not been applied.

        Returns ``(result, applied)``.  On a repeated replay the stored event is
        recognized and the producer is not invoked again.
        """
        if event_id in self._applied:
            return None, False
        result = producer()
        self.record(event_id, reference=reference or str(result))
        return result, True
