# Copyright Amethyst Reese
# Licensed under the MIT license

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from ..receivables import (
    ORDER_ROUTE,
    PAYMENT_ROUTE,
    ReceivablesService,
)

EVENING = "evening"
MORNING = "morning"
NIGHT = "night"


class ReceivablesTest(IsolatedAsyncioTestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db = Path(td.name).resolve() / "receivables.db"
        self.backup = Path(td.name).resolve() / "backup.db"

    async def asyncSetUp(self):
        self.service = await ReceivablesService.open(self.db)
        self.addCleanup(self._cleanup_service)

    async def _cleanup_service(self):
        await self.service.close()

    async def _build_evening_originals(self):
        self.assertTrue(
            await self.service.record_order("O-7", EVENING, 120, 14)
        )
        self.assertTrue(
            await self.service.record_payment("P-4", "O-7", 120, 19)
        )
        self.assertTrue(
            await self.service.record_reversal("R-9", "P-4", 120, 21)
        )

    async def test_originals_are_idempotent_and_not_prematurely_posted(self):
        await self._build_evening_originals()

        self.assertFalse(
            await self.service.record_order("O-7", EVENING, 120, 14)
        )
        self.assertFalse(
            await self.service.record_payment("P-4", "O-7", 120, 19)
        )
        self.assertFalse(
            await self.service.record_reversal("R-9", "P-4", 120, 21)
        )

        status = await self.service.shift_status(EVENING)
        self.assertFalse(status.closed)
        self.assertIsNone(status.current_version)
        self.assertEqual(status.order_route.required, 14)
        self.assertEqual(status.payment_route.required, 21)
        self.assertFalse(status.order_route.has_receipt)
        self.assertFalse(status.payment_route.has_receipt)
        self.assertEqual(
            await self.service.original_counts(EVENING),
            {"orders": 1, "payments": 1, "reversals": 1},
        )

        self.assertEqual(await self.service.reversal_target("R-9"), "P-4")

    async def test_order_route_receipt_alone_does_not_close_shift(self):
        await self._build_evening_originals()

        published = await self.service.record_coverage_receipt(
            EVENING, ORDER_ROUTE, 14
        )
        self.assertIsNone(published)

        status = await self.service.shift_status(EVENING)
        self.assertFalse(status.closed)
        self.assertTrue(status.order_route.complete)
        self.assertFalse(status.payment_route.complete)
        self.assertEqual(await self.service.list_versions(EVENING), ())

    async def test_both_route_receipts_publish_official_balance(self):
        await self._build_evening_originals()

        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        report = await self.service.record_coverage_receipt(
            EVENING, PAYMENT_ROUTE, 21
        )

        self.assertIsNotNone(report)
        assert report is not None
        self.assertEqual(report.version, 1)
        self.assertEqual(report.balance, 120)
        self.assertEqual(len(report.entries), 1)
        entry = report.entries[0]
        self.assertEqual(entry.order_id, "O-7")
        self.assertEqual(entry.original_amount, 120)
        self.assertEqual(entry.payment_amount, 120)
        self.assertEqual(entry.reversal_amount, 120)
        self.assertEqual(entry.balance, 120)

        status = await self.service.shift_status(EVENING)
        self.assertTrue(status.closed)
        self.assertEqual(status.current_version, 1)
        self.assertEqual(status.current_balance, 120)
        self.assertEqual(len(status.receipts), 2)

        current = await self.service.get_report(EVENING)
        self.assertEqual(current.version, 1)
        self.assertEqual(current.balance, 120)

    async def test_redelivered_receipts_and_originals_do_not_republish(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)

        for _ in range(5):
            await self.service.record_coverage_receipt(
                EVENING, ORDER_ROUTE, 14
            )
            await self.service.record_coverage_receipt(
                EVENING, PAYMENT_ROUTE, 21
            )
            await self.service.record_reversal("R-9", "P-4", 120, 21)

        versions = await self.service.list_versions(EVENING)
        self.assertEqual(len(versions), 1)
        self.assertEqual(
            await self.service.original_counts(EVENING),
            {"orders": 1, "payments": 1, "reversals": 1},
        )

    async def test_closed_shifts_publish_independently(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)

        self.assertTrue(
            await self.service.record_order("O-100", MORNING, 50, 1)
        )
        self.assertTrue(
            await self.service.record_payment("P-100", "O-100", 50, 1)
        )
        morning_report = await self.service.record_coverage_receipt(
            MORNING, ORDER_ROUTE, 1
        )
        self.assertIsNone(morning_report)
        morning_report = await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 1
        )

        assert morning_report is not None
        self.assertEqual(morning_report.shift_id, MORNING)
        self.assertEqual(morning_report.balance, 0)
        self.assertEqual(
            (await self.service.get_report(EVENING)).balance, 120
        )

    async def test_heavy_redelivery_on_one_shift_keeps_other_independent(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)

        async def flood_evening():
            for _ in range(25):
                await self.service.record_coverage_receipt(
                    EVENING, PAYMENT_ROUTE, 21
                )
                await self.service.record_coverage_receipt(
                    EVENING, ORDER_ROUTE, 14
                )

        async def close_night():
            await self.service.record_order("O-200", NIGHT, 30, 2)
            await self.service.record_payment("P-200", "O-200", 10, 3)
            await self.service.record_coverage_receipt(NIGHT, ORDER_ROUTE, 2)
            return await self.service.record_coverage_receipt(
                NIGHT, PAYMENT_ROUTE, 3
            )

        night_report, _ = await asyncio.gather(
            close_night(), flood_evening()
        )

        assert night_report is not None
        self.assertEqual(night_report.balance, 20)
        self.assertEqual(len(await self.service.list_versions(EVENING)), 1)
        self.assertEqual(len(await self.service.list_versions(NIGHT)), 1)

    async def test_recovery_after_crash_before_publication(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.close()

        recovered = await ReceivablesService.open(self.db)
        try:
            self.assertEqual(
                await recovered.original_counts(EVENING),
                {"orders": 1, "payments": 1, "reversals": 1},
            )
            self.assertEqual(
                await recovered.reversal_target("R-9"), "P-4"
            )
            self.assertEqual(await recovered.list_versions(EVENING), ())

            report = await recovered.record_coverage_receipt(
                EVENING, PAYMENT_ROUTE, 21
            )
            assert report is not None
            self.assertEqual(report.version, 1)
            self.assertEqual(report.balance, 120)
            self.assertEqual(len(report.entries), 1)

            await recovered.record_coverage_receipt(
                EVENING, PAYMENT_ROUTE, 21
            )
            self.assertEqual(
                len(await recovered.list_versions(EVENING)), 1
            )
        finally:
            await recovered.close()

    async def test_snapshot_and_restore_keep_versions_and_balances(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)

        await self.service.snapshot(self.backup)
        await self.service.restore_from(self.backup)

        report = await self.service.get_report(EVENING)
        self.assertEqual(report.version, 1)
        self.assertEqual(report.balance, 120)
        await self.service.record_coverage_receipt(
            EVENING, PAYMENT_ROUTE, 21
        )
        self.assertEqual(len(await self.service.list_versions(EVENING)), 1)

    async def test_restore_requires_file_backed_database(self):
        memory = await ReceivablesService.open(":memory:")
        try:
            with self.assertRaises(ValueError):
                await memory.restore_from(self.backup)
        finally:
            await memory.close()

    async def _build_morning_first_version(self):
        self.assertTrue(
            await self.service.record_order("O-8", MORNING, 200, 31)
        )
        self.assertTrue(
            await self.service.record_payment("P-5", "O-8", 80, 40)
        )
        await self.service.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
        await self.service.record_coverage_receipt(MORNING, PAYMENT_ROUTE, 40)

    async def test_conflicting_backup_claim_is_rejected(self):
        await self._build_morning_first_version()
        await self.service.record_order("O-7", EVENING, 120, 14)

        with self.assertRaises(ValueError):
            await self.service.record_payment("P-5", "O-7", 80, 40)

        # The conflicting claim rolled back; P-5 still nets against O-8.
        morning = await self.service.get_report(MORNING)
        self.assertEqual(len(morning.entries), 1)
        entry = morning.entries[0]
        self.assertEqual(entry.order_id, "O-8")
        self.assertEqual(entry.payment_amount, 80)
        self.assertEqual(entry.balance, 120)
        self.assertEqual(
            await self.service.original_counts(EVENING),
            {"orders": 1, "payments": 0, "reversals": 0},
        )

    async def test_half_reversal_publishes_new_version_with_history(self):
        await self._build_morning_first_version()
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)

        first = await self.service.get_report(MORNING)
        self.assertEqual(first.version, 1)
        self.assertEqual(first.balance, 120)

        self.assertTrue(
            await self.service.record_reversal("R-10", "P-5", 40, 42)
        )

        status = await self.service.shift_status(MORNING)
        self.assertFalse(status.closed)
        self.assertEqual(status.payment_route.frontier, 40)
        self.assertEqual(status.payment_route.required, 42)
        self.assertEqual(
            (await self.service.get_report(MORNING)).version, 1
        )

        await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 42
        )

        current = await self.service.get_report(MORNING)
        self.assertEqual(current.version, 2)
        self.assertEqual(current.balance, 160)
        entry = current.entries[0]
        self.assertEqual(entry.original_amount, 200)
        self.assertEqual(entry.payment_amount, 80)
        self.assertEqual(entry.reversal_amount, 40)
        self.assertEqual(entry.balance, 160)

        historical = await self.service.get_report(MORNING, version=1)
        self.assertEqual(historical.balance, 120)

        versions = await self.service.list_versions(MORNING)
        self.assertEqual(
            [(v.version, v.balance) for v in versions], [(1, 120), (2, 160)]
        )

        evening = await self.service.get_report(EVENING)
        self.assertEqual(evening.version, 1)
        self.assertEqual(evening.balance, 120)

    async def test_old_handoff_sheet_keeps_original_version(self):
        await self._build_morning_first_version()
        self.assertTrue(
            await self.service.record_reversal("R-10", "P-5", 40, 42)
        )
        await self.service.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
        await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 42
        )
        await self.service.record_delivery(MORNING, 1, "handoff-customer")
        await self.service.record_delivery(MORNING, 2, "handoff-customer")

        handoff = await self.service.delivery_lookup(
            MORNING, "handoff-customer"
        )
        self.assertEqual(handoff.version, 2)
        self.assertEqual(handoff.balance, 160)

        # A query pinned to the old handoff sheet always returns version 1.
        original = await self.service.get_report(MORNING, version=1)
        self.assertEqual(original.version, 1)
        self.assertEqual(original.balance, 120)

        current = await self.service.get_report(MORNING)
        self.assertEqual(current.version, 2)
        self.assertEqual(current.balance, 160)

    async def test_delivered_version_survives_restart_and_redelivery(self):
        await self._build_morning_first_version()
        self.assertTrue(
            await self.service.record_reversal("R-10", "P-5", 40, 42)
        )
        await self.service.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
        await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 42
        )
        await self.service.record_delivery(MORNING, 2, "customer-1")
        await self.service.close()

        successor = await ReceivablesService.open(self.db)
        try:
            delivered = await successor.delivery_lookup(
                MORNING, "customer-1"
            )
            self.assertEqual(delivered.version, 2)
            self.assertEqual(delivered.balance, 160)

            for seq in (40, 42):
                await successor.record_coverage_receipt(MORNING, PAYMENT_ROUTE, seq)
            await successor.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)

            self.assertEqual(
                len(await successor.list_versions(MORNING)), 2
            )
            again = await successor.delivery_lookup(MORNING, "customer-1")
            self.assertEqual(again.version, 2)
        finally:
            await successor.close()

    async def test_unsaved_signoff_still_allows_version_lookup_after_restart(self):
        await self._build_morning_first_version()
        self.assertTrue(
            await self.service.record_reversal("R-10", "P-5", 40, 42)
        )
        await self.service.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
        await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 42
        )
        # The customer received version 2 but no delivery sign-off is saved.
        await self.service.close()

        successor = await ReceivablesService.open(self.db)
        try:
            # The customer still knows the version number and can look it up.
            received = await successor.get_report(MORNING, version=2)
            self.assertEqual(received.version, 2)
            self.assertEqual(received.balance, 160)

            # Re-delivering the whole stack of receipts adds no extra version.
            await successor.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
            await successor.record_coverage_receipt(
                MORNING, PAYMENT_ROUTE, 40
            )
            await successor.record_coverage_receipt(
                MORNING, PAYMENT_ROUTE, 42
            )
            self.assertEqual(len(await successor.list_versions(MORNING)), 2)
            with self.assertRaises(KeyError):
                await successor.delivery_lookup(MORNING, "customer-1")
        finally:
            await successor.close()

    async def test_concurrent_readers_always_see_one_version(self):
        await self._build_morning_first_version()
        self.assertTrue(
            await self.service.record_reversal("R-10", "P-5", 40, 42)
        )
        await self.service.record_coverage_receipt(MORNING, ORDER_ROUTE, 31)
        await self.service.record_coverage_receipt(
            MORNING, PAYMENT_ROUTE, 42
        )

        observed = []

        async def reader():
            for _ in range(10):
                status = await self.service.shift_status(MORNING)
                report = await self.service.get_report(MORNING)
                versions = await self.service.list_versions(MORNING)
                observed.append(
                    (
                        status.closed,
                        status.current_version,
                        report.version,
                        report.balance,
                        len(versions),
                    )
                )
                await asyncio.sleep(0)

        async def redeliver():
            for _ in range(10):
                await self.service.record_coverage_receipt(
                    MORNING, PAYMENT_ROUTE, 42
                )
                await asyncio.sleep(0)

        await asyncio.gather(*[reader() for _ in range(4)], redeliver())

        self.assertTrue(observed)
        for closed, current, version, balance, count in observed:
            self.assertTrue(closed)
            self.assertEqual(current, 2)
            self.assertEqual(version, 2)
            self.assertEqual(balance, 160)
            self.assertEqual(count, 2)

    async def test_invalid_inputs_and_unknown_references(self):
        with self.assertRaises(ValueError):
            await self.service.record_order("O-X", MORNING, 0, 1)
        with self.assertRaises(ValueError):
            await self.service.record_order("O-X", MORNING, 10, 0)
        with self.assertRaises(ValueError):
            await self.service.record_payment("P-X", "O-MISSING", 10, 1)
        with self.assertRaises(ValueError):
            await self.service.record_reversal("R-X", "P-MISSING", 10, 1)
        with self.assertRaises(ValueError):
            await self.service.record_coverage_receipt(
                MORNING, "sideways", 1
            )
        with self.assertRaises(KeyError):
            await self.service.get_report(MORNING)
        with self.assertRaises(KeyError):
            await self.service.reversal_target("R-MISSING")
        with self.assertRaises(KeyError):
            await self.service.record_delivery(MORNING, 9, "customer-1")

    async def test_reversal_larger_than_payment_is_rejected(self):
        await self.service.record_order("O-9", MORNING, 100, 5)
        await self.service.record_payment("P-9", "O-9", 30, 6)
        with self.assertRaises(ValueError):
            await self.service.record_reversal("R-9b", "P-9", 31, 7)

    async def test_multiple_orders_in_one_shift_report_per_order_balances(self):
        await self.service.record_order("O-1", NIGHT, 100, 1)
        await self.service.record_order("O-2", NIGHT, 50, 2)
        await self.service.record_payment("P-1", "O-1", 40, 3)
        await self.service.record_payment("P-2", "O-2", 50, 4)
        await self.service.record_reversal("R-1", "P-1", 10, 5)

        await self.service.record_coverage_receipt(NIGHT, ORDER_ROUTE, 2)
        report = await self.service.record_coverage_receipt(
            NIGHT, PAYMENT_ROUTE, 5
        )

        assert report is not None
        self.assertEqual(len(report.entries), 2)
        by_order = {entry.order_id: entry for entry in report.entries}
        self.assertEqual(by_order["O-1"].balance, 100 - 40 + 10)
        self.assertEqual(by_order["O-2"].balance, 0)
        self.assertEqual(report.balance, 70)

    async def test_receipts_without_originals_do_not_publish_empty_report(self):
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 30)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 30)
        self.assertEqual(await self.service.list_versions(EVENING), ())
        status = await self.service.shift_status(EVENING)
        self.assertFalse(status.closed)

    async def test_receipt_with_higher_seq_without_new_original_no_version(self):
        await self._build_evening_originals()
        await self.service.record_coverage_receipt(EVENING, ORDER_ROUTE, 14)
        await self.service.record_coverage_receipt(EVENING, PAYMENT_ROUTE, 21)
        self.assertEqual(len(await self.service.list_versions(EVENING)), 1)

        await self.service.record_coverage_receipt(
            EVENING, PAYMENT_ROUTE, 25
        )
        self.assertEqual(len(await self.service.list_versions(EVENING)), 1)
        status = await self.service.shift_status(EVENING)
        self.assertTrue(status.closed)
        self.assertEqual(status.payment_route.frontier, 25)
