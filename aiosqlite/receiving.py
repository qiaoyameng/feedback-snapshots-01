"""
Receiving warehouse storage migrating from a single ``quantity`` column
to a schema that keeps the original quantity, original unit and the
confirmed piece count side by side.

The legacy read port always reports the original ``quantity`` values,
even while the backfill is in progress. The new read port is only exposed
once every historical row has been processed, so callers can never observe
a half-backfilled table.
"""

import asyncio
from dataclasses import dataclass
from typing import AsyncIterator, Optional

import aiosqlite

UNCONFIRMED = "待核"
PIECE_UNIT = "件"
NEW_PORT_FLAG = "new_port_ready"


class BackfillInterrupted(RuntimeError):
    """Raised when a backfill run is stopped before its transaction commits."""


@dataclass(frozen=True)
class LegacyReceipt:
    receipt_id: int
    quantity: int


@dataclass(frozen=True)
class ReceiptView:
    receipt_id: int
    quantity: int
    unit: Optional[str]
    confirmed_pieces: Optional[int]

    @property
    def pieces_display(self) -> str:
        if self.confirmed_pieces is None:
            return UNCONFIRMED
        return str(self.confirmed_pieces)


class ReceivingStore:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db
        self._tx_lock = asyncio.Lock()

    @classmethod
    async def open(cls, path: str) -> "ReceivingStore":
        db = await aiosqlite.connect(path, isolation_level=None)
        store = cls(db)
        await store.create_schema()
        return store

    async def close(self) -> None:
        await self.db.close()

    async def __aenter__(self) -> "ReceivingStore":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()

    async def create_schema(self) -> None:
        await self.db.executescript(
            """
            create table if not exists receipts (
                id integer primary key asc,
                quantity integer not null,
                unit text,
                confirmed_pieces integer,
                backfill_done integer not null default 0
            );
            create table if not exists new_arrivals (
                arrival_id text primary key,
                quantity integer not null,
                unit text not null,
                incorporated integer not null default 0
            );
            create table if not exists migration_meta (
                key text primary key,
                value text not null
            );
            """
        )
        await self.db.commit()

    @classmethod
    async def bootstrap_legacy(
        cls, path: str, quantities: list[int]
    ) -> "ReceivingStore":
        store = await cls.open(path)
        await store.db.executemany(
            "insert into receipts (quantity) values (?)",
            [(quantity,) for quantity in quantities],
        )
        await store.db.commit()
        return store

    async def record_handoff(
        self, receipt_id: int, unit: str, pieces_per_unit: int
    ) -> None:
        cursor = await self.db.execute(
            """
            update receipts
               set unit = ?,
                   confirmed_pieces = quantity * ?,
                   backfill_done = 1
             where id = ? and backfill_done = 0
            """,
            (unit, pieces_per_unit, receipt_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"unknown or already processed receipt {receipt_id}")
        await self.db.commit()

    async def record_original_unit(
        self, receipt_id: int, unit: str, confirmed_pieces: int
    ) -> None:
        cursor = await self.db.execute(
            """
            update receipts
               set unit = ?,
                   confirmed_pieces = ?,
                   backfill_done = 1
             where id = ? and backfill_done = 0
            """,
            (unit, confirmed_pieces, receipt_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"unknown or already processed receipt {receipt_id}")
        await self.db.commit()

    async def record_arrival(
        self, arrival_id: str, quantity: int, unit: str = PIECE_UNIT
    ) -> None:
        await self.db.execute(
            "insert or ignore into new_arrivals (arrival_id, quantity, unit)"
            " values (?, ?, ?)",
            (arrival_id, quantity, unit),
        )
        await self.db.commit()

    async def incorporate_arrivals(self) -> int:
        async with self._tx_lock:
            await self.db.execute("begin immediate")
            try:
                cursor = await self.db.execute(
                    "select arrival_id, quantity, unit from new_arrivals"
                    " where incorporated = 0 order by arrival_id"
                )
                pending = await cursor.fetchall()
                for arrival_id, quantity, unit in pending:
                    confirmed_pieces = quantity if unit == PIECE_UNIT else None
                    await self.db.execute(
                        "insert into receipts"
                        " (quantity, unit, confirmed_pieces, backfill_done)"
                        " values (?, ?, ?, 1)",
                        (quantity, unit, confirmed_pieces),
                    )
                    await self.db.execute(
                        "update new_arrivals set incorporated = 1"
                        " where arrival_id = ? and incorporated = 0",
                        (arrival_id,),
                    )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return len(pending)

    async def pending_backfill_count(self) -> int:
        cursor = await self.db.execute(
            "select count(*) from receipts where backfill_done = 0"
        )
        row = await cursor.fetchone()
        return int(row[0])

    async def backfill_pending(self, fail_after: Optional[int] = None) -> int:
        async with self._tx_lock:
            await self.db.execute("begin immediate")
            processed = 0
            try:
                cursor = await self.db.execute(
                    "select id, quantity, unit from receipts"
                    " where backfill_done = 0 order by id"
                )
                pending = await cursor.fetchall()
                for receipt_id, quantity, unit in pending:
                    if unit == PIECE_UNIT:
                        await self.db.execute(
                            "update receipts set confirmed_pieces = ?"
                            " where id = ? and confirmed_pieces is null",
                            (quantity, receipt_id),
                        )
                    await self.db.execute(
                        "update receipts set backfill_done = 1 where id = ?",
                        (receipt_id,),
                    )
                    processed += 1
                    if fail_after is not None and processed >= fail_after:
                        raise BackfillInterrupted(
                            f"backfill stopped after {processed} row(s)"
                        )
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return processed

    async def is_new_port_ready(self) -> bool:
        cursor = await self.db.execute(
            "select value from migration_meta where key = ?", (NEW_PORT_FLAG,)
        )
        row = await cursor.fetchone()
        return row is not None and row[0] == "1"

    async def enable_new_port(self) -> None:
        if await self.pending_backfill_count():
            raise RuntimeError(
                "cannot expose the new read port before backfill completes"
            )
        await self.db.execute(
            "insert into migration_meta (key, value) values (?, '1')"
            " on conflict(key) do update set value = excluded.value",
            (NEW_PORT_FLAG,),
        )
        await self.db.commit()

    async def read_legacy_report(
        self, batch_size: int
    ) -> AsyncIterator[list[LegacyReceipt]]:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        last_id = 0
        while True:
            cursor = await self.db.execute(
                "select id, quantity from receipts"
                " where id > ? order by id limit ?",
                (last_id, batch_size),
            )
            rows = await cursor.fetchall()
            if not rows:
                break
            yield [
                LegacyReceipt(receipt_id=receipt_id, quantity=quantity)
                for receipt_id, quantity in rows
            ]
            if len(rows) < batch_size:
                break
            last_id = rows[-1][0]

    async def read_confirmed_report(self) -> list[ReceiptView]:
        if not await self.is_new_port_ready():
            raise RuntimeError("new read port is not enabled yet")
        cursor = await self.db.execute(
            "select id, quantity, unit, confirmed_pieces"
            " from receipts order by id"
        )
        rows = await cursor.fetchall()
        return [
            ReceiptView(
                receipt_id=receipt_id,
                quantity=quantity,
                unit=unit,
                confirmed_pieces=confirmed_pieces,
            )
            for receipt_id, quantity, unit, confirmed_pieces in rows
        ]
