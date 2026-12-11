"""SQLite-backed archive and browsing reads for daily reports.

Schema notes
------------
``items`` keeps the JSON scalar twice: ``raw_json`` is the lossless original
and ``display_code`` is what a human sees.  Ordering is done exclusively by
``(partition, missing, sort_number, sort_text, item_id)``:

===== ==============================================================
field   meaning
===== ==============================================================
partition  numeric region (0), unconfirmed parking (1), text (2)
missing    ``0`` for present codes, ``1`` for missing ones (last)
sort_number  numeric region key, ordered numerically
sort_text    text region key, ordered lexicographically
item_id    original item id, the tie-breaker and stable locator
===== ==============================================================

The item id is unique inside a report, so the tuple is a total order even
when two items show the same code.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .models import (
    AmbiguousCodeError,
    ArchiveItem,
    ArchiveError,
    CodeKind,
    InvalidCursorError,
    InvalidReportError,
    Page,
    PageRequest,
    ReadStats,
    SortRegion,
    SourceIdentity,
    coerce_item,
)

SCHEMA_VERSION = 1

_ITEM_COLUMNS = (
    "report_id",
    "item_id",
    "category",
    "category_status",
    "source_category",
    "region",
    "raw_json",
    "raw_type",
    "display_code",
    "sort_key",
    "sort_number",
    "sort_text",
    "missing",
    "partition",
    "in_sort",
)

_ORDER = "partition, missing, sort_number, sort_text, item_id"
_ORDER_DESC = (
    "partition DESC, missing DESC, sort_number DESC, sort_text DESC, item_id DESC"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    report_id TEXT PRIMARY KEY,
    sorted_count INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS items (
    report_id TEXT NOT NULL REFERENCES reports(report_id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    category TEXT NOT NULL,
    category_status TEXT NOT NULL,
    source_category TEXT,
    region TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    raw_type TEXT NOT NULL,
    display_code TEXT NOT NULL,
    sort_key TEXT NOT NULL,
    sort_number NUMERIC NOT NULL,
    sort_text TEXT NOT NULL,
    missing INTEGER NOT NULL,
    partition INTEGER NOT NULL,
    in_sort INTEGER NOT NULL,
    PRIMARY KEY (report_id, item_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS items_order
    ON items (
        report_id, in_sort, partition, missing, sort_number, sort_text, item_id
    );

CREATE INDEX IF NOT EXISTS items_display
    ON items (
        report_id, display_code, partition, missing, sort_number, sort_text,
        item_id
    );

CREATE TABLE IF NOT EXISTS archive_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# SQLite invokes the handler every ``_STEP_INTERVAL`` VM instructions.  A
# per-instruction handler keeps the reported count exact; page reads touch a
# few hundred instructions, so the measurement overhead stays negligible.
_STEP_INTERVAL = 1


@dataclass(frozen=True, slots=True)
class _StoredKey:
    partition: int
    missing: int
    sort_number: int | float
    sort_text: str
    item_id: str


class _ReadMeter:
    """Measure VM work and logical source rows for one read operation."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._ticks = 0
        self._rows = 0

    def _tick(self) -> int:
        self._ticks += 1
        return 0

    def __enter__(self) -> _ReadMeter:
        self._ticks = 0
        self._rows = 0
        self._connection.set_progress_handler(self._tick, _STEP_INTERVAL)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._connection.set_progress_handler(None, 0)

    def account(self, rows: int | Sequence[Any]) -> None:
        self._rows += rows if isinstance(rows, int) else len(rows)

    @property
    def stats(self) -> ReadStats:
        return ReadStats(
            vm_steps=self._ticks * _STEP_INTERVAL, source_rows=self._rows
        )


class Archive:
    """A directory of archived daily reports."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._connection = sqlite3.connect(self.path, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL").fetchall()
        self._connection.executescript(_SCHEMA)
        self._connection.execute(
            "INSERT OR IGNORE INTO archive_meta(key, value) "
            "VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._connection.commit()

    # ------------------------------------------------------------------
    # ingestion
    # ------------------------------------------------------------------
    def archive_report(self, report: dict[str, Any]) -> int:
        """Archive (or replace) one polymorphic report.

        The report must contain ``report_id`` and ``items``.  Each item needs
        an ``item_id``, a ``category`` and a ``code``.  A missing/``None``
        ``code`` is stored as a genuine null.
        """
        report_id = report.get("report_id")
        if not isinstance(report_id, str) or not report_id:
            raise InvalidReportError("report_id must be a non-empty string")
        raw_items = report.get("items")
        if not isinstance(raw_items, list):
            raise InvalidReportError("items must be a list")

        prepared: list[tuple[Any, ...]] = []
        seen: set[str] = set()
        for entry in raw_items:
            if not isinstance(entry, dict):
                raise InvalidReportError("each item must be an object")
            item_id = entry.get("item_id")
            if not isinstance(item_id, str) or not item_id:
                raise InvalidReportError("each item needs a non-empty item_id")
            if item_id in seen:
                raise InvalidReportError(f"duplicate item_id {item_id!r}")
            seen.add(item_id)
            category = entry.get("category")
            if category is not None and not isinstance(category, str):
                raise InvalidReportError(
                    f"category of {item_id!r} must be a string"
                )
            item = coerce_item(
                report_id=report_id,
                item_id=item_id,
                category=category,
                raw=entry.get("code"),
            )
            prepared.append(self._row(item))

        with self._transaction():
            sorted_count = sum(1 for entry in prepared if entry[14])
            self._connection.execute(
                "INSERT INTO reports(report_id, sorted_count) VALUES (?, ?) "
                "ON CONFLICT(report_id) DO UPDATE SET "
                "sorted_count = excluded.sorted_count",
                (report_id, sorted_count),
            )
            self._connection.execute(
                "DELETE FROM items WHERE report_id = ?", (report_id,)
            )
            self._connection.executemany(
                f"INSERT INTO items ({', '.join(_ITEM_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _ITEM_COLUMNS)})",
                prepared,
            )
        return len(prepared)

    def archive_reports(self, reports: Iterable[dict[str, Any]]) -> int:
        """Archive several reports, each in its own transaction."""
        return sum(self.archive_report(report) for report in reports)

    @staticmethod
    def _row(item: ArchiveItem) -> tuple[Any, ...]:
        if item.region == "numeric":
            sort_number: int | float = (
                item.sort_key if item.sort_key is not None else 0
            )
            sort_text = ""
        elif item.region == "text":
            sort_number = 0
            sort_text = str(item.sort_key or "")
        else:
            sort_number = 0
            sort_text = ""
        return (
            item.report_id,
            item.item_id,
            item.category,
            item.category_status,
            item.source_category,
            item.region,
            json.dumps(item.raw, ensure_ascii=False),
            item.raw_type.value,
            item.display,
            json.dumps(item.sort_key, ensure_ascii=False),
            sort_number,
            sort_text,
            int(item.missing),
            item.partition if item.partition is not None else -1,
            int(item.is_sorted),
        )

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def get_item(self, identity: SourceIdentity) -> ArchiveItem:
        """Return one item addressed by its stable identity."""
        with _ReadMeter(self._connection) as meter:
            row = self._connection.execute(
                f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
                "WHERE report_id = ? AND item_id = ?",
                (identity.report_id, identity.item_id),
            ).fetchone()
            meter.account(1 if row is not None else 0)
            stats = meter.stats
        if row is None:
            raise KeyError(f"unknown item {identity.item_id!r}")
        return self._decode(row, stats)

    def item_at(self, item_id: str, *, report_id: str) -> ArchiveItem:
        return self.get_item(SourceIdentity(report_id=report_id, item_id=item_id))

    def find_by_display(
        self,
        code: str,
        *,
        report_id: str,
        require_unique: bool = False,
        include_unsorted: bool = True,
    ) -> list[ArchiveItem]:
        """Return every item whose displayed code is ``code``.

        Display codes are not identities.  A numeric ``2`` and a text ``"2"``
        are distinct items, and even within a region two source values can
        render alike.  By default all matches are returned; pass
        ``require_unique=True`` to turn ambiguity into an error instead of
        silently picking one item.

        A code request is never allowed to continue a page.  Callers must
        choose an item id from the returned list and use it as the cursor.
        """
        clause = "" if include_unsorted else "AND in_sort = 1 "
        with _ReadMeter(self._connection) as meter:
            rows = self._connection.execute(
                f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
                "WHERE report_id = ? AND display_code = ? "
                f"{clause}ORDER BY {_ORDER}",
                (report_id, code),
            ).fetchall()
            meter.account(rows)
            stats = meter.stats
        items = [self._decode(row, stats) for row in rows]
        if require_unique and len(items) > 1:
            raise AmbiguousCodeError(code, tuple(item.item_id for item in items))
        return items

    def locate(
        self,
        report_id: str,
        *,
        item_id: str | None = None,
        display_code: str | None = None,
    ) -> ArchiveItem:
        """Resolve a request anchor to exactly one item.

        An ``item_id`` is authoritative.  A display code is only accepted when
        it is unambiguous; otherwise :class:`AmbiguousCodeError` lists every
        candidate so the caller cannot accidentally continue from one of two
        same-code items.
        """
        if item_id is not None:
            return self.item_at(item_id, report_id=report_id)
        if display_code is None:
            raise ValueError("either item_id or display_code is required")
        matches = self.find_by_display(
            display_code, report_id=report_id, require_unique=True
        )
        if not matches:
            raise KeyError(f"no item displays {display_code!r}")
        return matches[0]

    def page(self, report_id: str, request: PageRequest) -> Page:
        """Read one page plus both neighborhoods around the cursor.

        The cursor is a concrete :class:`SourceIdentity`, never a display code
        and never an offset.  Repeated reads therefore keep their position.
        """
        with _ReadMeter(self._connection) as meter:
            if request.after is None:
                return self._page_at_start(report_id, request, meter)
            if request.after.report_id != report_id:
                raise InvalidCursorError("cursor belongs to a different report")
            anchor_row = self._connection.execute(
                f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
                "WHERE report_id = ? AND item_id = ?",
                (report_id, request.after.item_id),
            ).fetchone()
            meter.account(1 if anchor_row is not None else 0)
            if anchor_row is None:
                raise KeyError(f"unknown item {request.after.item_id!r}")
            anchor = self._decode(anchor_row, ReadStats.empty())
            if not anchor.is_sorted:
                raise ArchiveError(
                    f"item {anchor.item_id!r} is not in a sort region"
                )

            key = self._sort_key(anchor_row)
            before_rows = self._neighbors(report_id, key, request.limit + 1, True)
            after_rows = self._neighbors(report_id, key, request.limit + 1, False)
            meter.account(before_rows)
            meter.account(after_rows)
            total = self._sorted_count(report_id, meter)

        after_items = [self._decode(row, ReadStats.empty()) for row in after_rows]
        before_items = [self._decode(row, ReadStats.empty()) for row in before_rows]
        page_items = tuple(after_items[: request.limit])
        has_next = len(after_items) > request.limit
        has_previous = bool(before_items)
        anchor_identity = SourceIdentity(report_id, anchor.item_id)
        return Page(
            report_id=report_id,
            items=page_items,
            before=tuple(before_items[: request.limit]),
            after=tuple(after_items[: request.limit]),
            anchor=anchor_identity,
            previous=self._identity(before_items[0]) if before_items else None,
            next=self._identity(after_items[0]) if after_items else None,
            continuation=(
                self._identity(page_items[-1])
                if page_items and has_next
                else None
            ),
            has_previous=has_previous,
            has_next=has_next,
            total=total,
            region=anchor.region,
            cursor_region=anchor.region,
            read_stats=ReadStats(
                vm_steps=meter.stats.vm_steps,
                source_rows=meter.stats.source_rows,
                anchor_item_id=anchor.item_id,
                cursor_region=anchor.region,
            ),
        )

    def page_after(
        self, report_id: str, item_id: str | None, *, limit: int = 2
    ) -> Page:
        identity = (
            SourceIdentity(report_id=report_id, item_id=item_id)
            if item_id is not None
            else None
        )
        return self.page(report_id, PageRequest(limit=limit, after=identity))

    def neighbors(
        self, identity: SourceIdentity, *, limit: int = 10
    ) -> dict[str, Any]:
        """Return up to ``limit`` items on each side of ``identity``.

        This is the late-database locator: it never scans, and its reported
        VM/source-row counts cover the anchor lookup and both directions.
        """
        with _ReadMeter(self._connection) as meter:
            row = self._connection.execute(
                f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
                "WHERE report_id = ? AND item_id = ?",
                (identity.report_id, identity.item_id),
            ).fetchone()
            meter.account(1 if row is not None else 0)
            if row is None:
                raise KeyError(f"unknown item {identity.item_id!r}")
            anchor = self._decode(row, ReadStats.empty())
            if not anchor.is_sorted:
                raise ArchiveError(f"item {anchor.item_id!r} is not in a sort region")
            key = self._sort_key(row)
            before_rows = self._neighbors(identity.report_id, key, limit, True)
            after_rows = self._neighbors(identity.report_id, key, limit, False)
            meter.account(before_rows)
            meter.account(after_rows)
            stats = meter.stats

        before = tuple(
            self._decode(item, ReadStats.empty()) for item in reversed(before_rows)
        )
        after = tuple(self._decode(item, ReadStats.empty()) for item in after_rows)
        previous = before[-1] if before else None
        following = after[0] if after else None
        return {
            "anchor": anchor,
            "before": before,
            "after": after,
            "previous": previous,
            "next": following,
            "cursor_region": anchor.region,
            "read_stats": ReadStats(
                vm_steps=stats.vm_steps,
                source_rows=stats.source_rows,
                anchor_item_id=identity.item_id,
                cursor_region=anchor.region,
            ),
        }

    def _page_at_start(
        self, report_id: str, request: PageRequest, meter: _ReadMeter
    ) -> Page:
        rows = self._connection.execute(
            f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
            "WHERE report_id = ? AND in_sort = 1 "
            f"ORDER BY {_ORDER} LIMIT ?",
            (report_id, request.limit + 1),
        ).fetchall()
        meter.account(rows)
        total = self._sorted_count(report_id, meter)
        items = [self._decode(row, ReadStats.empty()) for row in rows]
        page_items = tuple(items[: request.limit])
        has_next = len(items) > request.limit
        stats = meter.stats
        return Page(
            report_id=report_id,
            items=page_items,
            before=(),
            after=page_items[1:],
            anchor=None,
            previous=None,
            next=self._identity(page_items[0]) if page_items else None,
            continuation=(
                self._identity(page_items[-1])
                if page_items and has_next
                else None
            ),
            has_previous=False,
            has_next=has_next,
            total=total,
            region=page_items[0].region if page_items else None,
            cursor_region=None,
            read_stats=ReadStats(
                vm_steps=stats.vm_steps,
                source_rows=stats.source_rows,
                anchor_item_id=None,
                cursor_region=None,
            ),
        )

    def _neighbors(
        self, report_id: str, key: _StoredKey, limit: int, before: bool
    ) -> list[sqlite3.Row]:
        order = _ORDER_DESC if before else _ORDER
        operator = "<" if before else ">"
        return self._connection.execute(
            f"SELECT {', '.join(_ITEM_COLUMNS)} FROM items "
            f"WHERE report_id = ? AND in_sort = 1 "
            f"AND ({_ORDER}) {operator} (?, ?, ?, ?, ?) "
            f"ORDER BY {order} LIMIT ?",
            (
                report_id,
                key.partition,
                key.missing,
                key.sort_number,
                key.sort_text,
                key.item_id,
                limit,
            ),
        ).fetchall()

    def _sorted_count(self, report_id: str, meter: _ReadMeter) -> int:
        row = self._connection.execute(
            "SELECT sorted_count FROM reports WHERE report_id = ?", (report_id,)
        ).fetchone()
        meter.account(1 if row is not None else 0)
        return int(row[0]) if row is not None else 0

    @staticmethod
    def _sort_key(row: sqlite3.Row) -> _StoredKey:
        return _StoredKey(
            partition=row["partition"],
            missing=row["missing"],
            sort_number=row["sort_number"],
            sort_text=row["sort_text"],
            item_id=row["item_id"],
        )

    @staticmethod
    def _identity(item: ArchiveItem) -> SourceIdentity:
        return SourceIdentity(report_id=item.report_id, item_id=item.item_id)

    @staticmethod
    def _decode(row: sqlite3.Row, stats: ReadStats) -> ArchiveItem:
        raw_value = json.loads(row["raw_json"])
        sort_value = json.loads(row["sort_key"])
        return ArchiveItem(
            report_id=row["report_id"],
            item_id=row["item_id"],
            category=row["category"],
            category_status=row["category_status"],
            source_category=row["source_category"],
            region=row["region"],
            raw=raw_value,
            raw_type=CodeKind(row["raw_type"]),
            display=row["display_code"],
            sort_key=sort_value,
            missing=bool(row["missing"]),
            partition=row["partition"] if row["in_sort"] else None,
        )

    # ------------------------------------------------------------------
    # maintenance
    # ------------------------------------------------------------------
    def report_ids(self) -> list[str]:
        return [
            row[0]
            for row in self._connection.execute(
                "SELECT report_id FROM reports ORDER BY report_id"
            )
        ]

    def count(self, report_id: str) -> int:
        row = self._connection.execute(
            "SELECT count(*) FROM items WHERE report_id = ?", (report_id,)
        ).fetchone()
        return int(row[0])

    def integrity_check(self) -> str:
        return self._connection.execute("PRAGMA integrity_check").fetchone()[0]

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Archive:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        else:
            self._connection.execute("COMMIT")


__all__ = ["Archive", "ArchiveError", "SCHEMA_VERSION", "SortRegion"]


def _unsorted_region() -> SortRegion:
    return SortRegion.UNCONFIRMED
