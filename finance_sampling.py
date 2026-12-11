# Copyright Amethyst Reese
# Licensed under the MIT license

"""
Financial document sampling across SQLite partitions.

Documents (the original receipts, "原件") live in several SQLite partition
files sharing one schema. A sampling window registers the recipient numbers in
scope and pages through every partition with the following guarantees:

* ordering is business date from newest to oldest; recipients sharing a date
  are sorted by their unique recipient number ("收件号") ascending; rows
  without a date form the final group, ordered by recipient number ascending;
* the business number ("业务号") is not a uniqueness key: different documents
  may repeat it, and only true resends carrying the same recipient number are
  collapsed to a single row;
* every partition is attached to one connection, so the union, resend
  deduplication, ordering and keyset pagination all happen inside a single SQL
  statement instead of two per-partition pages being merged in Python. Rows
  can therefore neither be lost at page tails nor wrongly removed, and the
  undated group is queried as its own explicit phase rather than skipped;
* the window keeps one read transaction open from creation to close. In WAL
  mode that snapshot is unaffected by rows committed by other connections
  while paging continues: an issued sequence can be re-fetched unchanged, and
  only a freshly opened window observes new arrivals;
* every query is filtered in SQL by the registered recipient numbers and a
  ``LIMIT``, so out-of-window rows (including a 500k-row backlog) never reach
  Python. A page of ``page_size`` documents materializes at most
  ``page_size`` raw rows, never more than ``max_materialized``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable, Optional, Sequence, Union, cast

import aiosqlite

PathLike = Union[str, Path]
TraceCallback = Callable[[str], None]

DOCUMENT_TABLE = "documents"
DEFAULT_PAGE_SIZE = 2
MAX_MATERIALIZED_ROWS = 32

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT NOT NULL,
    business_no TEXT NOT NULL,
    recipient_no INTEGER NOT NULL,
    biz_date TEXT,
    amount TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_recipient
    ON documents(recipient_no);
CREATE INDEX IF NOT EXISTS idx_documents_date_recipient
    ON documents(biz_date DESC, recipient_no ASC);
"""


@dataclass(frozen=True)
class DocumentRow:
    """One original document, deduplicated by :attr:`recipient_no`."""

    doc_id: str
    business_no: str
    recipient_no: int
    biz_date: Optional[str]
    amount: Decimal


@dataclass(frozen=True)
class Page:
    """A page of documents plus the subtotal of its own members."""

    seq: int
    rows: tuple[DocumentRow, ...]
    subtotal: Decimal
    materialized_rows: int


def _document_row_factory(cursor, row):  # noqa: ANN001
    doc_id, business_no, recipient_no, biz_date, amount = row
    return DocumentRow(
        doc_id=doc_id,
        business_no=business_no,
        recipient_no=recipient_no,
        biz_date=biz_date,
        amount=Decimal(str(amount)),
    )


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def _attached_table(alias: str) -> str:
    return f'{alias}."{DOCUMENT_TABLE}"'


def build_sampling_query(
    partition_aliases: Sequence[str],
    recipient_count: int,
    *,
    undated: bool,
    keyset: bool,
) -> str:
    """Build the keyset query over every attached partition.

    All partitions are unioned first and true resends (same recipient number)
    are collapsed globally with ``ROW_NUMBER`` -- even if the copies disagree
    on whether a date is present. The surviving copy is deterministic: the
    lowest partition index, then the lowest ``rowid``. The date filter and the
    keyset clause are applied afterwards, so nothing is lost or repeated across
    pages and the undated group is read as its own explicit phase.
    """
    recipient_list = _placeholders(recipient_count)
    scoped_blocks = []
    for partition_index, alias in enumerate(partition_aliases):
        scoped_blocks.append(
            f"""
    SELECT
        doc_id,
        business_no,
        recipient_no,
        biz_date,
        amount,
        {partition_index} AS partition_index,
        rowid AS source_rowid
    FROM {_attached_table(alias)}
    WHERE recipient_no IN ({recipient_list})
"""
        )
    union_sql = " UNION ALL ".join(scoped_blocks)
    date_filter = "biz_date IS NULL" if undated else "biz_date IS NOT NULL"

    if undated:
        order_sql = "recipient_no ASC"
        keyset_sql = " AND recipient_no > ?" if keyset else ""
    else:
        order_sql = "biz_date DESC, recipient_no ASC"
        keyset_sql = (
            " AND (biz_date < ? OR (biz_date = ? AND recipient_no > ?))"
            if keyset
            else ""
        )

    return f"""
WITH all_scoped AS (
{union_sql}
),
deduplicated AS (
    SELECT
        doc_id,
        business_no,
        recipient_no,
        biz_date,
        amount,
        ROW_NUMBER() OVER (
            PARTITION BY recipient_no
            ORDER BY partition_index, source_rowid
        ) AS occurrence
    FROM all_scoped
)
SELECT doc_id, business_no, recipient_no, biz_date, amount
FROM deduplicated
WHERE occurrence = 1 AND {date_filter}{keyset_sql}
ORDER BY {order_sql}
LIMIT ?
"""


async def init_partition(path: PathLike) -> None:
    """Create the shared document schema and indexes in a partition file."""
    async with aiosqlite.connect(path) as conn:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.executescript(SCHEMA_SQL)


class SamplingWindow:
    """A stable, keyset-paginated view over several document partitions.

    Use :func:`open_sampling_window` to create one. All partitions are attached
    to one connection inside a single transaction, so every query observes the
    same snapshot taken when the window opened.
    """

    _DATED = "dated"
    _UNDATED = "undated"

    def __init__(
        self,
        partitions: Sequence[PathLike],
        recipient_numbers: Sequence[int],
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_materialized: int = MAX_MATERIALIZED_ROWS,
        trace_callback: Optional[TraceCallback] = None,
    ) -> None:
        if not partitions:
            raise ValueError("at least one partition is required")
        if not recipient_numbers:
            raise ValueError("at least one registered recipient number is required")
        if not isinstance(page_size, int) or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        if not isinstance(max_materialized, int) or max_materialized < 1:
            raise ValueError("max_materialized must be a positive integer")
        if page_size > max_materialized:
            raise ValueError(
                "page_size must not exceed max_materialized raw rows per page"
            )

        self._paths = tuple(Path(partition) for partition in partitions)
        self._recipients = tuple(dict.fromkeys(recipient_numbers))
        self._page_size = page_size
        self._max_materialized = max_materialized
        self._trace_callback = trace_callback
        self._conn: Optional[aiosqlite.Connection] = None
        self._aliases = ("main",) + tuple(
            f"partition_{index}" for index in range(1, len(self._paths))
        )
        self._queries = {
            (self._DATED, False): build_sampling_query(
                self._aliases, len(self._recipients),
                undated=False, keyset=False,
            ),
            (self._DATED, True): build_sampling_query(
                self._aliases, len(self._recipients),
                undated=False, keyset=True,
            ),
            (self._UNDATED, False): build_sampling_query(
                self._aliases, len(self._recipients),
                undated=True, keyset=False,
            ),
            (self._UNDATED, True): build_sampling_query(
                self._aliases, len(self._recipients),
                undated=True, keyset=True,
            ),
        }

        self._phase = self._DATED
        self._last_dated: Optional[tuple[Optional[str], int]] = None
        self._last_undated: Optional[int] = None
        self._page_materialized = 0
        self.seq = 0
        self.materialized_by_page: list[int] = []
        self.closed = False

    @property
    def page_size(self) -> int:
        return self._page_size

    @property
    def registered_recipient_numbers(self) -> tuple[int, ...]:
        return self._recipients

    async def __aenter__(self) -> "SamplingWindow":
        await self.open()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()

    async def open(self) -> "SamplingWindow":
        """Open the connection, attach partitions and pin the snapshot."""
        if self._conn is not None:
            return self

        main_path = self._paths[0]
        conn = await aiosqlite.connect(main_path, isolation_level=None)
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            if self._trace_callback is not None:
                await conn.set_trace_callback(self._trace_callback)
            for alias, path in zip(self._aliases[1:], self._paths[1:]):
                await conn.execute(
                    f"ATTACH DATABASE ? AS {alias}", (str(path),)
                )
            await conn.execute("PRAGMA query_only=ON")
            conn.row_factory = cast(Optional[type], _document_row_factory)
            await conn.execute("BEGIN")
        except BaseException:
            await conn.close()
            raise
        self._conn = conn
        self.closed = False
        return self

    async def aclose(self) -> None:
        """Release the snapshot, detach partitions and close the connection."""
        if self._conn is None:
            self.closed = True
            return
        try:
            await self._conn.execute("COMMIT")
        except Exception:
            pass
        for alias in self._aliases[1:]:
            try:
                await self._conn.execute(f"DETACH DATABASE {alias}")
            except Exception:
                pass
        await self._conn.close()
        self._conn = None
        self.closed = True

    def reset(self) -> None:
        """Restart the issued sequence while keeping the same snapshot."""
        self._ensure_open()
        self._phase = self._DATED
        self._last_dated = None
        self._last_undated = None
        self._page_materialized = 0
        self.seq = 0
        self.materialized_by_page = []

    async def fetch_page(self) -> Optional[Page]:
        """Fetch the next page, or ``None`` once the sequence is exhausted."""
        self._ensure_open()
        self._page_materialized = 0
        page: list[DocumentRow] = []

        while len(page) < self._page_size:
            rows = await self._fetch_phase(self._page_size - len(page))
            if rows:
                page.extend(rows)
                continue
            if self._phase == self._DATED:
                self._phase = self._UNDATED
                continue
            break

        if not page:
            return None

        self.seq += 1
        self.materialized_by_page.append(self._page_materialized)
        subtotal = sum((row.amount for row in page), Decimal("0"))
        return Page(
            seq=self.seq,
            rows=tuple(page),
            subtotal=subtotal,
            materialized_rows=self._page_materialized,
        )

    async def fetch_all(self) -> list[Page]:
        """Convenience helper returning every remaining page."""
        pages: list[Page] = []
        while True:
            page = await self.fetch_page()
            if page is None:
                return pages
            pages.append(page)

    async def _fetch_phase(self, limit: int) -> list[DocumentRow]:
        params: list[object] = []
        params.extend(self._recipients * len(self._aliases))
        if self._phase == self._DATED:
            has_keyset = self._last_dated is not None
            sql = self._queries[(self._DATED, has_keyset)]
            if has_keyset:
                assert self._last_dated is not None
                date_value, recipient_value = self._last_dated
                params.extend((date_value, date_value, recipient_value))
        else:
            has_keyset = self._last_undated is not None
            sql = self._queries[(self._UNDATED, has_keyset)]
            if has_keyset:
                params.append(self._last_undated)
        params.append(limit)

        assert self._conn is not None
        async with self._conn.execute(sql, params) as cursor:
            rows = cast(
                "list[DocumentRow]", list(await cursor.fetchall())
            )

        self._page_materialized += len(rows)
        if self._page_materialized > self._max_materialized:
            raise RuntimeError(
                "page materialized "
                f"{self._page_materialized} raw rows, limit "
                f"{self._max_materialized}"
            )

        if self._phase == self._DATED:
            if rows:
                last = rows[-1]
                self._last_dated = (last.biz_date, last.recipient_no)
        else:
            if rows:
                self._last_undated = rows[-1].recipient_no

        return rows

    def _ensure_open(self) -> None:
        if self._conn is None:
            raise ValueError("sampling window is not open")


async def open_sampling_window(
    partitions: Sequence[PathLike],
    recipient_numbers: Sequence[int],
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_materialized: int = MAX_MATERIALIZED_ROWS,
    trace_callback: Optional[TraceCallback] = None,
) -> SamplingWindow:
    """Open a sampling window over ``partitions`` scoped to registered mail.

    The first partition is opened directly and every remaining partition is
    attached inside one transaction, so every query in the window observes the
    same database snapshot regardless of concurrent writers.
    """
    window = SamplingWindow(
        partitions,
        recipient_numbers,
        page_size=page_size,
        max_materialized=max_materialized,
        trace_callback=trace_callback,
    )
    await window.open()
    return window
