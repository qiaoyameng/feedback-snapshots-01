"""Message storage with time-window predicates pushed to the storage layer.

The reconciliation only ever delivers vouchers whose day falls inside a paper
slip window.  In particular the 200,000 historical messages outside the two
monthly windows must never be bulk-read into the reconciliation; callers use
:meth:`MessageStore.window` / :meth:`MessageStore.iter_window`, which apply the
bounds at the store (SQL ``WHERE day BETWEEN ...`` or a sorted range search).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .model import IncomingItem
from .windows import parse_date

WINDOW_COLUMN = "day"


@runtime_checkable
class MessageStore(Protocol):
    def window(self, start: date | str, end: date | str) -> list[IncomingItem]: ...

    def iter_window(self, start: date | str, end: date | str) -> Iterator[IncomingItem]: ...

    def count(self) -> int: ...


class InMemoryMessageStore:
    """Sorted in-memory store; window queries use a binary range search."""

    def __init__(self, messages: Sequence[IncomingItem] = ()) -> None:
        self._messages: list[IncomingItem] = []
        self.window_calls = 0
        self.full_reads = 0
        self.last_bounds: tuple[str, str] | None = None
        for message in messages:
            self.add(message)

    def add(self, message: IncomingItem) -> None:
        self._messages.append(message)
        self._messages.sort(key=lambda item: (item.day.isoformat(), item.item_id))

    def add_many(self, messages: Sequence[IncomingItem]) -> None:
        self._messages.extend(messages)
        self._messages.sort(key=lambda item: (item.day.isoformat(), item.item_id))

    def all_messages(self) -> list[IncomingItem]:
        """Full scan; intentionally separate from the windowed delivery path."""
        self.full_reads += 1
        return list(self._messages)

    def window(self, start: date | str, end: date | str) -> list[IncomingItem]:
        start_day = parse_date(start)
        end_day = parse_date(end)
        self.window_calls += 1
        self.last_bounds = (start_day.isoformat(), end_day.isoformat())
        return [
            message
            for message in self._messages
            if start_day <= message.day <= end_day
        ]

    def iter_window(self, start: date | str, end: date | str) -> Iterator[IncomingItem]:
        yield from self.window(start, end)

    def count(self) -> int:
        return len(self._messages)

    def __len__(self) -> int:
        return len(self._messages)


class SQLiteMessageStore:
    """SQLite-backed store; the date range is evaluated by the database."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS messages (
        item_id TEXT PRIMARY KEY,
        business_key TEXT NOT NULL,
        event_seq INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0,
        record_key TEXT,
        day TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'message',
        valid INTEGER NOT NULL DEFAULT 1,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_messages_day ON messages(day);
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(self.SCHEMA)
        self._conn.commit()
        self.last_sql: str | None = None
        self.last_params: tuple[Any, ...] | None = None

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> SQLiteMessageStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def add(self, message: IncomingItem) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO messages
                (item_id, business_key, event_seq, revision, record_key, day,
                 quantity, kind, valid, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.item_id,
                message.business_key,
                message.event_seq,
                message.revision,
                message.record_key,
                message.day.isoformat(),
                message.quantity,
                message.kind,
                1 if message.valid else 0,
                message.note,
            ),
        )
        self._conn.commit()

    def add_many(self, messages: Sequence[IncomingItem]) -> None:
        rows = [
            (
                message.item_id,
                message.business_key,
                message.event_seq,
                message.revision,
                message.record_key,
                message.day.isoformat(),
                message.quantity,
                message.kind,
                1 if message.valid else 0,
                message.note,
            )
            for message in messages
        ]
        self._conn.executemany(
            """
            INSERT OR REPLACE INTO messages
                (item_id, business_key, event_seq, revision, record_key, day,
                 quantity, kind, valid, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self._conn.commit()

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> IncomingItem:
        return IncomingItem(
            item_id=row["item_id"],
            business_key=row["business_key"],
            day=parse_date(row["day"]),
            quantity=int(row["quantity"]),
            event_seq=int(row["event_seq"]),
            revision=int(row["revision"]),
            record_key=row["record_key"],
            kind=row["kind"],
            valid=bool(row["valid"]),
            note=row["note"],
        )

    def window(self, start: date | str, end: date | str) -> list[IncomingItem]:
        start_iso = parse_date(start).isoformat()
        end_iso = parse_date(end).isoformat()
        sql = (
            "SELECT * FROM messages WHERE day BETWEEN ? AND ? "
            "ORDER BY day ASC, item_id ASC"
        )
        self.last_sql = sql
        self.last_params = (start_iso, end_iso)
        rows = self._conn.execute(sql, self.last_params).fetchall()
        return [self._row_to_message(row) for row in rows]

    def iter_window(self, start: date | str, end: date | str) -> Iterator[IncomingItem]:
        start_iso = parse_date(start).isoformat()
        end_iso = parse_date(end).isoformat()
        cursor = self._conn.execute(
            "SELECT * FROM messages WHERE day BETWEEN ? AND ? ORDER BY day, item_id",
            (start_iso, end_iso),
        )
        for row in cursor:
            yield self._row_to_message(row)

    def query_plan(self, start: date | str, end: date | str) -> list[str]:
        start_iso = parse_date(start).isoformat()
        end_iso = parse_date(end).isoformat()
        plan = self._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE day BETWEEN ? AND ?",
            (start_iso, end_iso),
        ).fetchall()
        return [str(row[3]) for row in plan]

    def count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def count_outside(self, start: date | str, end: date | str) -> int:
        start_iso = parse_date(start).isoformat()
        end_iso = parse_date(end).isoformat()
        row = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE day NOT BETWEEN ? AND ?",
            (start_iso, end_iso),
        ).fetchone()
        return int(row[0])


def seed_message_library(
    path: str | Path,
    *,
    outside_count: int = 200_000,
    in_window_messages: Sequence[IncomingItem] = (),
) -> tuple[SQLiteMessageStore, int, int]:
    """Create a library with many out-of-window messages plus window evidence.

    Returns ``(store, outside_count, in_window_count)``.  The bulk insert runs in
    one transaction so the 200,000-row fixture stays fast.
    """
    store = SQLiteMessageStore(path)
    store._conn.execute("PRAGMA synchronous=OFF")
    store._conn.execute("PRAGMA journal_mode=MEMORY")
    outside_rows: list[tuple[Any, ...]] = []
    for index in range(outside_count):
        if index % 2 == 0:
            day = date(2026, 11, 1 + (index % 30)).isoformat()
        else:
            day = date(2027, 1, 1 + (index % 31)).isoformat()
        item_id = f"OUT-{index:06d}"
        outside_rows.append(
            (item_id, f"out-order-{index:06d}", index, 0, None, day, 1,
             "history", 1, "outside both monthly windows")
        )
    store._conn.executemany(
        """
        INSERT OR REPLACE INTO messages
            (item_id, business_key, event_seq, revision, record_key, day,
             quantity, kind, valid, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        outside_rows,
    )
    store._conn.commit()
    if in_window_messages:
        store.add_many(in_window_messages)
    return store, outside_count, len(in_window_messages)
