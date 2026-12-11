"""End-to-end scenario for the transfer-order reconciliation narrative.

Runnable with the baseline environment (no pytest needed)::

    .venv/bin/python -m unittest transfer_reconcile.test_scenario -v
"""

from unittest import IsolatedAsyncioTestCase

from tortoise import Tortoise

from transfer_reconcile.models import InboundReceipt, LedgerEvent, ReportArchive, TransferRecord
from transfer_reconcile.service import LedgerService

DB_URL = "sqlite://:memory:"


class ReconciliationScenarioTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.service = LedgerService(DB_URL)
        await self.service.init()

    async def asyncTearDown(self) -> None:
        await Tortoise.close_connections()

    async def _record(self, order_code: str) -> dict:
        record = await TransferRecord.get(order_code=order_code)
        return {
            "is_active": record.is_active,
            "current_region": record.current_region,
            "status": record.status,
            "destination_warehouse": record.destination_warehouse,
            "pending_destination_review": record.pending_destination_review,
            "counted_in_inventory": record.counted_in_inventory,
            "inventory_region": record.inventory_region,
            "covered_by_snapshot": record.covered_by_snapshot,
        }

    async def test_full_narrative(self) -> None:
        service = self.service

        # --- Baseline: A/B/C originally belong to East, D sits in South. ---
        await service.ingest_revision(
            "seed-A", "A", seq=1, region="east",
            status="in_transit", destination="WH-E1",
        )
        await service.ingest_revision(
            "seed-B", "B", seq=1, region="east",
            status="original-B-status", destination="WH-E2",
        )
        await service.ingest_revision(
            "seed-C", "C", seq=1, region="east",
            status="active", destination="WH-E3",
        )
        await service.ingest_revision(
            "seed-D", "D", seq=1, region="south",
            status="active", destination="WH-S1",
        )

        # Dispatch confirms transfer order A moves East -> West.
        await service.ingest_revision(
            "move-A-west", "A", seq=5, region="west",
        )
        state_a = await self._record("A")
        self.assertEqual(state_a["current_region"], "west")
        self.assertEqual(state_a["destination_warehouse"], "WH-E1")
        self.assertTrue(state_a["counted_in_inventory"])
        self.assertEqual(state_a["inventory_region"], "west")

        # Report frozen BEFORE the historical East dump arrives.
        report_before = await service.freeze_report(
            "before-historical-dump", report_uid="rpt-before",
        )

        # --- Historical East full-coverage dump arrives (late). ------------
        # A is listed but has no destination column; B has no status column;
        # C is absent from the complete East coverage.
        await service.ingest_snapshot(
            "east-hist-dump",
            region="east",
            seq=10,
            rows=[
                {"order_code": "A"},  # no destination column at all
                {"order_code": "B", "destination": "WH-E2"},  # status missing
            ],
            complete=True,
        )

        # Missing destination column must NOT clear A's destination, and the
        # East dump cannot pull A back to East.
        state_a = await self._record("A")
        self.assertEqual(state_a["current_region"], "west")
        self.assertEqual(state_a["destination_warehouse"], "WH-E1")
        self.assertTrue(state_a["counted_in_inventory"])
        self.assertEqual(state_a["inventory_region"], "west")

        # B keeps its original status ("status not provided" is not a value).
        state_b = await self._record("B")
        self.assertEqual(state_b["status"], "original-B-status")
        self.assertTrue(state_b["is_active"])

        # C is absent from the complete East coverage -> leaves current account.
        state_c = await self._record("C")
        self.assertFalse(state_c["is_active"])
        self.assertFalse(state_c["counted_in_inventory"])

        # South has no coverage proof: D is untouched by the East full dump.
        state_d = await self._record("D")
        self.assertTrue(state_d["is_active"])
        self.assertEqual(state_d["current_region"], "south")

        # West's own complete version still lists A (with destination).
        await service.ingest_snapshot(
            "west-full",
            region="west",
            seq=20,
            rows=[{"order_code": "A", "status": "in_transit", "destination": "WH-E1"}],
            complete=True,
        )
        state_a = await self._record("A")
        self.assertEqual(state_a["current_region"], "west")
        self.assertEqual(state_a["destination_warehouse"], "WH-E1")
        self.assertTrue(state_a["covered_by_snapshot"])

        # Report frozen AFTER the dumps.
        report_after = await service.freeze_report(
            "after-historical-dump", report_uid="rpt-after",
        )
        self.assertNotEqual(
            report_before["orders"], report_after["orders"],
            "the two reports must capture different material",
        )

        # --- New mail that merely forgets the destination column. ----------
        await service.ingest_revision(
            "new-mail-A-no-dest", "A", seq=30, region="west", status="in_transit",
        )
        state_a = await self._record("A")
        self.assertEqual(state_a["current_region"], "west")
        self.assertEqual(state_a["destination_warehouse"], "WH-E1")
        self.assertTrue(state_a["counted_in_inventory"])

        # --- Only a named, authorised revision may clear the destination. --
        clear_receipt = await service.ingest_revision(
            "clear-A-dest", "A", seq=40, region="west",
            clear_destination=True, can_clear_destination=True,
        )
        self.assertTrue(clear_receipt.accepted)
        state_a = await self._record("A")
        self.assertIsNone(state_a["destination_warehouse"])
        self.assertTrue(state_a["pending_destination_review"])
        self.assertFalse(state_a["counted_in_inventory"])
        self.assertIsNone(state_a["inventory_region"])
        self.assertEqual(state_a["current_region"], "west")

        # The original document is retained as evidence, never overwritten.
        events_a = await LedgerEvent.filter(order_code="A").order_by("seq", "arrival_seq")
        event_uids = [event.event_uid for event in events_a]
        self.assertIn("seed-A", event_uids)
        self.assertIn("clear-A-dest", event_uids)

        # Retransmissions of the receipt: clearance takes effect only once.
        for attempt in range(2):
            resent = await service.ingest_revision(
                "clear-A-dest", "A", seq=40, region="west",
                clear_destination=True, can_clear_destination=True,
            )
            self.assertTrue(resent.duplicate)
            self.assertFalse(resent.accepted)
        clear_events = await LedgerEvent.filter(event_uid="clear-A-dest").count()
        self.assertEqual(clear_events, 1)
        state_a_again = await self._record("A")
        self.assertEqual(state_a_again, state_a)

        # An unauthorised clear attempt must be ignored.
        await service.ingest_revision(
            "rogue-clear-A", "A", seq=45,
            clear_destination=True, can_clear_destination=False,
        )
        state_a = await self._record("A")
        self.assertTrue(state_a["pending_destination_review"])
        self.assertIsNone(state_a["destination_warehouse"])

        # --- Late old mail must not swap the two archived reports. ---------
        late_event_count = await LedgerEvent.all().count()
        await service.ingest_revision(
            "late-old-east-doc", "C", seq=2, region="east",
            status="active", destination="WH-E3",
        )
        self.assertEqual(await LedgerEvent.all().count(), late_event_count + 1)

        archived_before = await service.read_report("rpt-before")
        archived_after = await service.read_report("rpt-after")
        self.assertEqual(archived_before, report_before)
        self.assertEqual(archived_after, report_after)
        self.assertNotEqual(archived_before, archived_after)

        # C stays retired: the late document predates the coverage decision.
        state_c = await self._record("C")
        self.assertFalse(state_c["is_active"])

        # Every ingestion attempt, duplicates included, is auditable.
        receipts = await InboundReceipt.all()
        self.assertGreaterEqual(
            await InboundReceipt.filter(event_uid="clear-A-dest").count(), 3,
        )
        self.assertTrue(any(receipt.duplicate for receipt in receipts))
        self.assertEqual(await ReportArchive.all().count(), 2)

    async def test_repair_rebuilds_cleared_destination(self) -> None:
        """The runnable repair: replay events to undo a bad NULL overwrite."""
        service = self.service
        await service.ingest_revision(
            "seed-A", "A", seq=1, region="east",
            status="in_transit", destination="WH-E1",
        )
        await service.ingest_revision("move-A-west", "A", seq=5, region="west")
        await service.ingest_snapshot(
            "east-hist-dump", region="east", seq=10,
            rows=[{"order_code": "A"}], complete=True,
        )

        # Simulate the legacy application wrongly clearing the destination.
        record = await TransferRecord.get(order_code="A")
        record.destination_warehouse = None
        await record.save(update_fields=["destination_warehouse"])
        corrupted = await service.current_account()
        self.assertIsNone(
            next(row for row in corrupted if row["order_code"] == "A")["destination_warehouse"]
        )

        # Repair = rebuild the projection from the immutable event stream.
        await service.rebuild_projection()
        repaired = await service.current_account()
        row_a = next(row for row in repaired if row["order_code"] == "A")
        self.assertEqual(row_a["destination_warehouse"], "WH-E1")
        self.assertEqual(row_a["current_region"], "west")
        self.assertTrue(row_a["counted_in_inventory"])
