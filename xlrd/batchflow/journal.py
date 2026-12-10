"""Append-only audit journal and resource accounting."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .model import append_jsonl, read_jsonl, utc_now_iso


class EventLog:
    """Append-only JSONL event stream used as the human/audit trail."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = len(read_jsonl(self.path))

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "seq": self._next_seq(),
            "ts": utc_now_iso(),
            "event": event,
        }
        record.update(fields)
        with self._lock:
            append_jsonl(self.path, record)
        return record

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def read(self) -> list[dict[str, Any]]:
        return read_jsonl(self.path)

    def events(self, event_type: str | None = None) -> list[dict[str, Any]]:
        records = self.read()
        if event_type is None:
            return records
        return [record for record in records if record.get("event") == event_type]

    def last(self, event_type: str | None = None) -> dict[str, Any] | None:
        matches = self.events(event_type)
        return matches[-1] if matches else None


class ResourceLedger:
    """Records resident complete-page counts and the observed peak.

    Every cache transition is appended to ``resources.jsonl``.  The peak is
    seeded from the historical ledger so a restarted process still reports
    the all-run high-water mark when asked.
    """

    def __init__(self, path: str | Path, report_path: str | Path | None = None,
                 resident_limit: int = 3):
        self.path = Path(path)
        self.report_path = Path(report_path) if report_path else None
        self.resident_limit = int(resident_limit)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.resident = 0
        self.peak = 0
        self.spilled = 0
        self.records = read_jsonl(self.path)
        for record in self.records:
            resident = int(record.get("resident", 0) or 0)
            self.peak = max(self.peak, resident, int(record.get("peak", 0) or 0))
            self.spilled = max(self.spilled, int(record.get("spilled", 0) or 0))

    def record(self, kind: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            resident = int(fields.pop("resident", self.resident))
            self.resident = resident
            self.peak = max(self.peak, resident)
            if "spilled" in fields:
                self.spilled = max(self.spilled, int(fields["spilled"] or 0))
            record = {
                "ts": utc_now_iso(),
                "kind": kind,
                "event": fields.pop("event", kind),
                "resident": resident,
                "peak": self.peak,
                "limit": self.resident_limit,
            }
            record.update(fields)
            append_jsonl(self.path, record)
            self.records.append(record)
            self._write_report()
            return record

    def set_resident(self, resident: int, **fields: Any) -> dict[str, Any]:
        return self.record("page_cache", resident=resident, **fields)

    def snapshot(self, **fields: Any) -> dict[str, Any]:
        payload = {
            "updated_at": utc_now_iso(),
            "resident_complete_pages": self.resident,
            "peak_resident": self.peak,
            "resident_limit": self.resident_limit,
            "spilled_pages": self.spilled,
            "resource_records": len(self.records),
        }
        payload.update(fields)
        if self.report_path is not None:
            from .model import atomic_write_json

            atomic_write_json(self.report_path, payload)
        return payload

    def _write_report(self) -> None:
        if self.report_path is None:
            return
        self.snapshot()

    def max_resident_observed(self) -> int:
        return max(
            (int(record.get("resident", 0) or 0) for record in self.records),
            default=0,
        )
