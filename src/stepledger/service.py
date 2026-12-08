"""Application facade for the step-level ledger.

The service is the only layer callers need: it ingests legacy and new-format
records through marshmallow, appends them idempotently, reopens the books
either fully or per activity, and answers both current and as-published
historical reports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .ledger import LedgerState
from .models import Event, PublishedSnapshot
from .schemas import dump_events, load_event, load_legacy_record
from .store import EventStore, StoreMetrics


@dataclass(frozen=True)
class IngestResult:
    received: int
    applied: int
    duplicated: int
    sequences: list[int]


class LedgerService:
    def __init__(self, directory: str | Path, name: str = "ledger") -> None:
        self.store = EventStore(directory, name=name)

    @property
    def metrics(self) -> StoreMetrics:
        return self.store.metrics

    def ingest_legacy_records(self, records: list[dict]) -> IngestResult:
        """Reopen an old contract from activity-level records.

        A negative signed amount is a legacy refund on the implicit step.
        Re-reading the same old file produces the same deterministic event
        ids, so a refund seen twice is applied once.
        """
        return self._ingest([load_legacy_record(row) for row in records])

    def ingest_legacy_file(self, path: str | Path) -> IngestResult:
        records = [
            json.loads(line)
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return self.ingest_legacy_records(records)

    def ingest_events(self, records: list[dict]) -> IngestResult:
        return self._ingest([load_event(row) for row in records])

    def _ingest(self, events: list[Event]) -> IngestResult:
        duplicated = sum(
            1 for event in events if self.store.has_event(event.event_id)
        )
        sequences = self.store.append_many(events)
        return IngestResult(
            received=len(events),
            applied=len(events) - duplicated,
            duplicated=duplicated,
            sequences=sequences,
        )

    def reopen(self) -> LedgerState:
        """Full replay of every event body."""
        return self.store.load_all()

    def reopen_activity(self, activity_id: str) -> LedgerState:
        """Selective replay: only one activity's event bodies are read."""
        return self.store.load_activity(activity_id)

    def publish_month(
        self, month: str, state: LedgerState | None = None
    ) -> PublishedSnapshot:
        if state is None:
            state = self.reopen()
        return self.store.publish(month, state)

    def current_report(self, month: str) -> dict[str, dict[str, Decimal]]:
        return self.reopen().month_report(month)

    def activity_report(
        self, activity_id: str
    ) -> dict[str, dict[str, Decimal]]:
        return self.reopen_activity(activity_id).activity_months(activity_id)

    def historical_report(
        self, month: str, revision: int = -1
    ) -> dict[str, dict[str, Decimal]]:
        return self.store.published_report(month, revision=revision)

    def historical_revisions(self, month: str) -> int:
        return len(self.store.published_revisions(month))

    def is_published(self, month: str) -> bool:
        return self.store.is_published(month)

    def reconcile(self) -> dict[str, dict[str, dict[str, Decimal]]]:
        """Per-activity / per-month / per-step actual amounts."""
        state = self.reopen()
        result: dict[str, dict[str, dict[str, Decimal]]] = {}
        for activity, months in sorted(state.accounts.items()):
            for month, steps in sorted(months.items()):
                if not steps:
                    continue
                result.setdefault(activity, {})[month] = dict(sorted(steps.items()))
        return result

    def export_journal(self, path: str | Path) -> None:
        events = self.store.read_all_events()
        Path(path).write_text(
            "\n".join(
                json.dumps(row, sort_keys=True) for row in dump_events(events)
            )
            + "\n",
            encoding="utf-8",
        )

    def close(self) -> None:
        self.store.close()
