"""
Historical review and incremental business-date recomputation.

A full review aggregates every identity from the durable store.  When only a
small set of time supplements lands, the incremental path touches just the
affected primary keys (and their indexed evidence rows).  Both paths report
persistent read volume through :class:`ReadMeter`, allowing the migration
acceptance criterion to be checked directly:

    incremental_bytes_read <= 0.1 * full_bytes_read

for a small supplement batch (e.g. tens of supplements among 100k events).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from cloudevents.migration.gateway import MigrationGateway
from cloudevents.migration.store import ReadUsage
from cloudevents.migration.time_evidence import (
    STATUS_PENDING,
    TimeFact,
)


@dataclass
class ReviewReport:
    scope: str
    facts: list[TimeFact] = field(default_factory=list)
    usage: ReadUsage = field(default_factory=ReadUsage)
    business_date_counts: dict[str, int] = field(default_factory=dict)
    pending_keys: list[str] = field(default_factory=list)
    supplemented_keys: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "event_count": len(self.facts),
            "rows_read": self.usage.rows_read,
            "bytes_read": self.usage.bytes_read,
            "business_date_counts": self.business_date_counts,
            "pending_count": len(self.pending_keys),
            "supplemented_count": len(self.supplemented_keys),
        }


class HistoricalReview:
    """Full vs incremental time-fact review over a :class:`MigrationGateway`."""

    def __init__(self, gateway: MigrationGateway) -> None:
        self.gateway = gateway
        self.store = gateway.store

    def full_recompute(self) -> ReviewReport:
        """Scan the whole ledger and aggregate every time fact."""
        self.store.meter.reset()
        facts = self.gateway.get_time_facts()
        usage = self.store.meter.snapshot()
        return self._build_report("full", facts, usage)

    def refresh_keys(self, event_keys: Iterable[str]) -> ReviewReport:
        """
        Re-aggregate only the given identity keys via indexed point reads.

        This is the path used after a small batch of signed supplements.
        It never scans the events table.
        """
        keys = list(event_keys)
        self.store.meter.reset()
        facts = [self.gateway.get_time_fact(key) for key in keys]
        usage = self.store.meter.snapshot()
        return self._build_report("incremental", facts, usage)

    def refresh_pending(self, limit: int | None = None) -> ReviewReport:
        """Refresh every currently-pending key using the status index."""
        keys = self.store.list_event_keys_by_status(STATUS_PENDING)
        if limit is not None:
            keys = keys[:limit]
        return self.refresh_keys(keys)

    def amplification(self, supplement_keys: Iterable[str]) -> dict[str, Any]:
        """
        Compare incremental supplement reads against a full recomputation.

        Returns byte/row ratios; the acceptance threshold is 0.1.
        """
        full = self.full_recompute()
        incremental = self.refresh_keys(supplement_keys)
        byte_ratio = (
            incremental.usage.bytes_read / full.usage.bytes_read
            if full.usage.bytes_read
            else 0.0
        )
        row_ratio = (
            incremental.usage.rows_read / full.usage.rows_read
            if full.usage.rows_read
            else 0.0
        )
        return {
            "supplement_keys": len(list(supplement_keys)),
            "full": full.to_dict(),
            "incremental": incremental.to_dict(),
            "byte_read_ratio": byte_ratio,
            "row_read_ratio": row_ratio,
            "within_one_tenth_bytes": byte_ratio <= 0.1,
            "within_one_tenth_rows": row_ratio <= 0.1,
        }

    @staticmethod
    def _build_report(
        scope: str, facts: list[TimeFact], usage: ReadUsage
    ) -> ReviewReport:
        date_counts: dict[str, int] = {}
        pending: list[str] = []
        supplemented: list[str] = []
        for fact in facts:
            if fact.business_date:
                date_counts[fact.business_date] = (
                    date_counts.get(fact.business_date, 0) + 1
                )
            if fact.pending:
                pending.append(fact.event_key)
            if fact.verified:
                supplemented.append(fact.event_key)
        return ReviewReport(
            scope=scope,
            facts=facts,
            usage=usage,
            business_date_counts=dict(sorted(date_counts.items())),
            pending_keys=pending,
            supplemented_keys=supplemented,
        )
