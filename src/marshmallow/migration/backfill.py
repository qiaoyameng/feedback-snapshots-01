"""Streaming backfill for the old gram store with memory-bounded retries.

The migration scans the legacy store in keyset/offset batches and applies each
batch through a sink.  A batch that fails transiently is retried by **cursor**:
the retry queue stores only ``(cursor, attempt)`` tokens and the batch records
are re-read from the source.  Full row sets and full retry payloads are never
buffered, so a lagging retry storm adds only O(number_of_batches) cursor tokens
plus one batch of records to the working set.

The memory acceptance guard (64 MiB extra peak) is exercised by
:func:`marshmallow.migration.perf.measure_retry_memory` and
``tests/test_migration_compat.py``.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from .model import CommandKind, EntityId, IntakeCommand, Source
from .quantity import Quantity, Unit, plain_str

if TYPE_CHECKING:
    from pathlib import Path


class TransientBatchError(RuntimeError):
    """Raised when a batch can be retried (e.g. a locked SQLite database)."""


@dataclass(frozen=True)
class OldRecord:
    """One row of the legacy gram store."""

    id: int
    warehouse_id: str
    device_id: str
    item_id: str
    grams: Any
    metric: str = "weight"


@dataclass(frozen=True)
class BatchCursor:
    """Re-readable position of a batch (exclusive pagination token)."""

    after: Any
    batch_no: int


@dataclass
class Batch:
    cursor: BatchCursor
    records: list[OldRecord]


class MigrationSource(Protocol):
    def iter_batches(self, batch_size: int) -> Iterator[Batch]: ...

    def fetch_batch(self, cursor: BatchCursor, batch_size: int) -> list[OldRecord]: ...


@dataclass
class MigrationReport:
    total_records: int = 0
    applied_records: int = 0
    batches_seen: int = 0
    retry_attempts: int = 0
    retried_batches: int = 0
    max_retry_queue: int = 0
    failed_cursors: list[BatchCursor] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        return not self.failed_cursors and self.applied_records == self.total_records


class ListOldSource:
    """In-memory legacy source sliced by offset (used by unit tests)."""

    def __init__(self, records: Sequence[OldRecord]) -> None:
        self._records = list(records)

    def __len__(self) -> int:
        return len(self._records)

    def iter_batches(self, batch_size: int) -> Iterator[Batch]:
        for batch_no, start in enumerate(
            range(0, len(self._records), batch_size), start=1
        ):
            yield Batch(
                BatchCursor(after=start, batch_no=batch_no),
                self._records[start : start + batch_size],
            )

    def fetch_batch(self, cursor: BatchCursor, batch_size: int) -> list[OldRecord]:
        start = int(cursor.after)
        return self._records[start : start + batch_size]


class SqliteOldSource:
    """Keyset-paginated SQLite source for realistic large-scale verification."""

    def __init__(
        self, path: str | Path = ":memory:", *, table: str = "old_measurements"
    ) -> None:
        self.path = path
        self.table = table
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row

    @classmethod
    def create_and_populate(
        cls,
        path: str | Path,
        records: Sequence[OldRecord],
        *,
        table: str = "old_measurements",
    ) -> SqliteOldSource:
        source = cls(path, table=table)
        source.conn.execute(
            f"CREATE TABLE {table} ("
            "id INTEGER PRIMARY KEY, warehouse_id TEXT NOT NULL, device_id TEXT NOT NULL, "
            "item_id TEXT NOT NULL, metric TEXT NOT NULL DEFAULT 'weight', grams TEXT NOT NULL)"
        )
        source.conn.executemany(
            f"INSERT INTO {table} (id, warehouse_id, device_id, item_id, metric, grams) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    record.id,
                    record.warehouse_id,
                    record.device_id,
                    record.item_id,
                    record.metric,
                    plain_str(Quantity(record.grams, "g").to_grams()),
                )
                for record in records
            ],
        )
        source.conn.commit()
        return source

    def close(self) -> None:
        self.conn.close()

    def count(self) -> int:
        row = self.conn.execute(f"SELECT COUNT(*) AS c FROM {self.table}").fetchone()
        return int(row["c"])

    def _query(self, after_id: int, batch_size: int) -> list[OldRecord]:
        rows = self.conn.execute(
            f"SELECT id, warehouse_id, device_id, item_id, metric, grams "
            f"FROM {self.table} WHERE id > ? ORDER BY id ASC LIMIT ?",
            (after_id, batch_size),
        ).fetchall()
        return [
            OldRecord(
                id=int(row["id"]),
                warehouse_id=str(row["warehouse_id"]),
                device_id=str(row["device_id"]),
                item_id=str(row["item_id"]),
                metric=str(row["metric"]),
                grams=Decimal(str(row["grams"])),
            )
            for row in rows
        ]

    def iter_batches(self, batch_size: int) -> Iterator[Batch]:
        after_id = 0
        batch_no = 0
        while True:
            records = self._query(after_id, batch_size)
            if not records:
                break
            batch_no += 1
            cursor = BatchCursor(after=after_id, batch_no=batch_no)
            yield Batch(cursor=cursor, records=records)
            after_id = records[-1].id

    def fetch_batch(self, cursor: BatchCursor, batch_size: int) -> list[OldRecord]:
        return self._query(int(cursor.after), batch_size)


BatchSink = Callable[[list[OldRecord]], None]
FailurePolicy = Callable[[Batch, int], bool]


class BackfillRunner:
    """Stream a source into a sink with bounded cursor-based retries."""

    def __init__(
        self,
        source: MigrationSource,
        sink: BatchSink,
        *,
        batch_size: int = 256,
        max_attempts: int = 4,
        failure_policy: FailurePolicy | None = None,
    ) -> None:
        self.source = source
        self.sink = sink
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self.failure_policy = failure_policy

    def run(self) -> MigrationReport:
        report = MigrationReport(total_records=self._count_source())
        # Retry tokens only: (cursor, next_attempt).  Never batch row payloads.
        retry_queue: deque[tuple[BatchCursor, int]] = deque()

        def process(batch: Batch, attempt: int) -> None:
            if self.failure_policy is not None and self.failure_policy(batch, attempt):
                raise TransientBatchError(
                    f"injected transient failure for batch {batch.cursor.batch_no} attempt {attempt}"
                )
            self.sink(batch.records)
            report.applied_records += len(batch.records)

        for batch in self.source.iter_batches(self.batch_size):
            report.batches_seen += 1
            try:
                process(batch, 1)
            except TransientBatchError:
                report.retried_batches += 1
                retry_queue.append((batch.cursor, 2))
            report.max_retry_queue = max(report.max_retry_queue, len(retry_queue))
            self._drain(retry_queue, report, process)

        self._drain(retry_queue, report, process)
        return report

    def _drain(
        self,
        retry_queue: deque[tuple[BatchCursor, int]],
        report: MigrationReport,
        process: Callable[[Batch, int], None],
    ) -> None:
        while retry_queue:
            cursor, next_attempt = retry_queue.popleft()
            records = self.source.fetch_batch(cursor, self.batch_size)
            batch = Batch(cursor=cursor, records=records)
            report.retry_attempts += 1
            try:
                process(batch, next_attempt)
            except TransientBatchError:
                if next_attempt >= self.max_attempts:
                    report.failed_cursors.append(cursor)
                else:
                    retry_queue.append((cursor, next_attempt + 1))
            report.max_retry_queue = max(report.max_retry_queue, len(retry_queue))

    def _count_source(self) -> int:
        if isinstance(self.source, ListOldSource):
            return len(self.source)
        if isinstance(self.source, SqliteOldSource):
            return self.source.count()
        return 0


class LedgerBackfillSink:
    """Apply streamed old rows into the reconciliation ledger as v1 claims.

    Deterministic request ids (``backfill:<row-id>``) make the backfill itself
    idempotent if a batch is replayed after a retry.
    """

    def __init__(self, ledger: Any, *, clock: Callable[[], str] | None = None) -> None:
        self.ledger = ledger
        self._clock = clock

    def __call__(self, records: list[OldRecord]) -> None:
        for record in records:
            quantity = Quantity(record.grams, Unit.GRAM)
            command = IntakeCommand(
                request_id=f"backfill:{record.id}",
                source=Source.V1,
                entity=EntityId(
                    warehouse=record.warehouse_id,
                    device=record.device_id,
                    item=record.item_id,
                    metric=record.metric,
                ),
                kind=CommandKind.MEASURE,
                at=self._clock() if self._clock else "backfill",
                payload={
                    "request_id": f"backfill:{record.id}",
                    "warehouse_id": record.warehouse_id,
                    "device_id": record.device_id,
                    "item_id": record.item_id,
                    "metric": record.metric,
                    "grams": plain_str(quantity.to_grams()),
                    "_backfill": True,
                },
                quantity=quantity.wire(),
                grams=plain_str(quantity.to_grams()),
            )
            self.ledger.apply(command)
