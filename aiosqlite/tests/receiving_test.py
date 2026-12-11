# Copyright Amethyst Reese
# Licensed under the MIT license

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from aiosqlite.receiving import (
    UNCONFIRMED,
    BackfillInterrupted,
    ReceivingStore,
)


class ReceivingMigrationTest(IsolatedAsyncioTestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db_path = str(Path(td.name).resolve() / "receiving.db")

    async def open_store(self) -> ReceivingStore:
        store = await ReceivingStore.open(self.db_path)
        self.addAsyncCleanup(store.close)
        return store

    async def bootstrap(self) -> ReceivingStore:
        store = await ReceivingStore.bootstrap_legacy(self.db_path, [2, 3, 5])
        self.addAsyncCleanup(store.close)
        return store

    async def confirm_historical(self, store: ReceivingStore) -> None:
        await store.record_handoff(receipt_id=1, unit="箱", pieces_per_unit=6)
        await store.record_original_unit(receipt_id=2, unit="件", confirmed_pieces=3)

    async def legacy_quantities(self, batch_size: int = 2):
        store = await self.open_store()
        quantities = []
        batch_sizes = []
        async for batch in store.read_legacy_report(batch_size):
            batch_sizes.append(len(batch))
            quantities.extend(receipt.quantity for receipt in batch)
        return quantities, batch_sizes

    async def test_legacy_port_keeps_original_quantities_throughout_migration(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)

        quantities, batch_sizes = await self.legacy_quantities(batch_size=2)
        self.assertEqual(quantities, [2, 3, 5])
        self.assertEqual(batch_sizes, [2, 1])

    async def test_legacy_port_picks_up_arrival_between_batches_without_gap(self):
        store = await self.bootstrap()
        await store.record_arrival("ARR-1", 1)
        await store.incorporate_arrivals()

        seen = []
        agen = store.read_legacy_report(batch_size=2)
        first = await agen.__anext__()
        seen.extend(receipt.quantity for receipt in first)
        self.assertEqual(seen, [2, 3])

        await store.record_arrival("ARR-2", 7)
        await store.incorporate_arrivals()

        async for batch in agen:
            seen.extend(receipt.quantity for receipt in batch)
        self.assertEqual(seen, [2, 3, 5, 1, 7])
        self.assertEqual(len(seen), len(set(seen)))

    async def test_new_port_blocked_while_backfill_incomplete(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        with self.assertRaises(RuntimeError):
            await store.enable_new_port()

    async def test_new_port_reports_pieces_after_full_backfill(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        self.assertEqual(await store.backfill_pending(), 1)
        await store.enable_new_port()

        views = await store.read_confirmed_report()
        self.assertEqual(
            [view.confirmed_pieces for view in views], [12, 3, None]
        )
        self.assertEqual(
            [view.pieces_display for view in views], ["12", "3", UNCONFIRMED]
        )
        self.assertEqual([view.quantity for view in views], [2, 3, 5])
        self.assertEqual([view.unit for view in views], ["箱", "件", None])

    async def test_interrupted_backfill_keeps_legacy_port_complete(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)

        with self.assertRaises(BackfillInterrupted):
            await store.backfill_pending(fail_after=1)
        self.assertEqual(await store.pending_backfill_count(), 1)
        await store.close()

        quantities, _ = await self.legacy_quantities(batch_size=1)
        self.assertEqual(quantities, [2, 3, 5])

        store = await self.open_store()
        self.assertEqual(await store.backfill_pending(), 1)
        self.assertEqual(await store.pending_backfill_count(), 0)
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(
            [view.pieces_display for view in views], ["12", "3", UNCONFIRMED]
        )

    async def test_backfill_is_idempotent_across_restarts(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        with self.assertRaises(BackfillInterrupted):
            await store.backfill_pending(fail_after=1)
        await store.close()

        store = await self.open_store()
        self.assertEqual(await store.backfill_pending(), 1)
        self.assertEqual(await store.backfill_pending(), 0)
        await store.close()

        store = await self.open_store()
        self.assertEqual(await store.backfill_pending(), 0)
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(len(views), 3)
        self.assertEqual(
            [view.confirmed_pieces for view in views], [12, 3, None]
        )

    async def test_arrival_appears_once_per_report_version(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        await store.record_arrival("ARR-1", 1)
        self.assertEqual(await store.incorporate_arrivals(), 1)
        await store.close()

        quantities, batch_sizes = await self.legacy_quantities(batch_size=2)
        self.assertEqual(quantities, [2, 3, 5, 1])
        self.assertEqual(batch_sizes, [2, 2])

        store = await self.open_store()
        with self.assertRaises(RuntimeError):
            await store.read_confirmed_report()
        self.assertEqual(await store.backfill_pending(), 1)
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(
            [view.confirmed_pieces for view in views], [12, 3, None, 1]
        )
        self.assertEqual(len(views), 4)

    async def test_arrival_incorporation_is_idempotent_on_restart(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        await store.record_arrival("ARR-1", 1)
        self.assertEqual(await store.incorporate_arrivals(), 1)
        await store.close()

        store = await self.open_store()
        self.assertEqual(await store.incorporate_arrivals(), 0)
        await store.backfill_pending()
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(
            [view.confirmed_pieces for view in views], [12, 3, None, 1]
        )
        self.assertEqual(len(views), 4)

    async def test_duplicate_arrival_id_is_ignored(self):
        store = await self.bootstrap()
        await store.record_arrival("ARR-1", 1)
        await store.record_arrival("ARR-1", 1)
        self.assertEqual(await store.incorporate_arrivals(), 1)
        self.assertEqual(await store.incorporate_arrivals(), 0)
        await store.backfill_pending()
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(len(views), 4)

    async def test_handoff_cannot_be_confirmed_twice(self):
        store = await self.bootstrap()
        await store.record_handoff(receipt_id=1, unit="箱", pieces_per_unit=6)
        with self.assertRaises(ValueError):
            await store.record_handoff(receipt_id=1, unit="箱", pieces_per_unit=6)
        with self.assertRaises(ValueError):
            await store.record_original_unit(
                receipt_id=1, unit="件", confirmed_pieces=12
            )

    async def test_legacy_port_and_new_port_agree_on_row_count(self):
        store = await self.bootstrap()
        await self.confirm_historical(store)
        await store.record_arrival("ARR-1", 1)
        await store.incorporate_arrivals()
        await store.backfill_pending()
        await store.enable_new_port()

        legacy = []
        async for batch in store.read_legacy_report(10):
            legacy.extend(batch)
        confirmed = await store.read_confirmed_report()
        self.assertEqual(len(legacy), len(confirmed))
        self.assertEqual(
            [receipt.quantity for receipt in legacy],
            [view.quantity for view in confirmed],
        )

    async def test_interrupted_arrival_then_restart_does_not_double_apply(self):
        store = await self.bootstrap()
        await store.record_arrival("ARR-1", 1)
        await store.record_arrival("ARR-2", 4)

        real_execute = store.db.execute
        insert_calls = 0

        async def failing_execute(sql, parameters=()):
            nonlocal insert_calls
            if "insert into receipts" in sql:
                insert_calls += 1
                if insert_calls == 2:
                    raise RuntimeError("process crashed mid-transaction")
            return await real_execute(sql, parameters)

        store.db.execute = failing_execute  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            await store.incorporate_arrivals()
        await store.close()

        store = await self.open_store()
        cursor = await store.db.execute("select count(*) from receipts")
        self.assertEqual((await cursor.fetchone())[0], 3)
        cursor = await store.db.execute(
            "select count(*) from new_arrivals where incorporated = 0"
        )
        self.assertEqual((await cursor.fetchone())[0], 2)

        self.assertEqual(await store.incorporate_arrivals(), 2)
        self.assertEqual(await store.incorporate_arrivals(), 0)
        await store.backfill_pending()
        await store.enable_new_port()
        views = await store.read_confirmed_report()
        self.assertEqual(len(views), 5)
        self.assertEqual(
            [view.quantity for view in views], [2, 3, 5, 1, 4]
        )

    async def test_concurrent_arrivals_each_incorporated_once(self):
        store = await self.bootstrap()

        async def record(index: int) -> None:
            await store.record_arrival(f"ARR-{index}", 1)

        await asyncio.gather(*(record(i) for i in range(5)))
        results = await asyncio.gather(
            *(store.incorporate_arrivals() for _ in range(3))
        )
        self.assertEqual(sum(results), 5)
        self.assertEqual(await store.incorporate_arrivals(), 0)

        cursor = await store.db.execute(
            "select count(*) from receipts where unit = '件'"
        )
        self.assertEqual((await cursor.fetchone())[0], 5)
