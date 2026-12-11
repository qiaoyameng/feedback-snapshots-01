"""Regression tests for the quality-confirmation provenance sample."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from examples.quality_confirmation import scenario
from examples.quality_confirmation.ledger import (
    ArtifactMismatch,
    ConfirmationLedger,
    ReceiptConflict,
)


class QualityConfirmationTest(IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()

    async def build(self) -> dict[str, Path]:
        return await scenario.build_sample(self.base)

    async def test_old_period_resolves_to_measurement_detail(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            row = await ledger.official_row(scenario.PRODUCT, scenario.OLD_PERIOD)
            receipt = await ledger.get_receipt(row["receipt_id"])

        self.assertEqual(row["value"], 7)
        self.assertEqual(row["issuer"], "db:measurement-worker")
        self.assertEqual(row["kind"], "measurement")
        self.assertEqual(row["receipt_id"], scenario.OLD_MEASUREMENT_RECEIPT)
        self.assertEqual(
            receipt["source"]["lines"],
            [{"line_no": 1, "metric": "calibrated_length", "amount": 7}],
        )
        self.assertEqual(receipt["status"], "posted")

    async def test_new_period_same_value_resolves_to_manual_ticket(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            row = await ledger.official_row(scenario.PRODUCT, scenario.NEW_PERIOD)
            receipt = await ledger.get_receipt(row["receipt_id"])

        self.assertEqual(row["value"], 7)
        self.assertEqual(row["issuer"], "human:reviewer-zhang")
        self.assertEqual(row["kind"], "manual")
        self.assertEqual(row["receipt_id"], scenario.NEW_MANUAL_RECEIPT)
        self.assertEqual(
            receipt["source"]["ticket"],
            {
                "ticket_no": "QA-2026-11-0042",
                "reviewer": "reviewer-zhang",
                "reason": "visual re-inspection confirmed the measured quantity",
                "approved_value": 7,
            },
        )

    async def test_rolled_back_nine_never_occupies_official_source(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            official = await ledger.official_row(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            history = await ledger.official_history(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            rolled_back = await ledger.get_receipt(scenario.ROLLED_BACK_RECEIPT)
            attempts = await ledger.posting_attempts(scenario.ROLLED_BACK_RECEIPT)

        self.assertEqual(official["value"], 7)
        self.assertEqual(official["receipt_id"], scenario.NEW_MANUAL_RECEIPT)
        self.assertEqual(
            [row["receipt_id"] for row in history],
            [scenario.NEW_MANUAL_RECEIPT],
        )
        self.assertEqual(rolled_back["value"], 9)
        self.assertEqual(rolled_back["status"], "not_posted")
        self.assertIsNone(rolled_back["posted_period"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["internal_result"], "applied")
        self.assertEqual(attempts[0]["outer_result"], "rolled_back")

    async def test_savepoint_source_survives_cancelled_outer_transaction(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            receipt = await ledger.get_receipt(scenario.SAVEPOINT_RECEIPT)
            official = await ledger.official_row(
                scenario.PRODUCT, scenario.SAVEPOINT_PERIOD
            )
            attempts = await ledger.posting_attempts(scenario.SAVEPOINT_RECEIPT)
            rows = await ledger.receipts(
                product=scenario.PRODUCT, period=scenario.SAVEPOINT_PERIOD
            )

        self.assertEqual(receipt["status"], "not_posted")
        self.assertEqual(receipt["value"], 11)
        self.assertEqual(receipt["source"]["kind"], "manual")
        self.assertIsNone(official)
        self.assertEqual(
            [row["receipt_id"] for row in rows],
            [scenario.SAVEPOINT_RECEIPT],
        )
        self.assertEqual(attempts[0]["internal_result"], "applied")
        self.assertEqual(attempts[0]["outer_result"], "rolled_back")

    async def test_reopen_reconciles_totals_and_artifact(self):
        paths = await self.build()
        report = await scenario.reopen_and_verify(paths)

        self.assertTrue(report["verification"]["ok"])
        self.assertEqual(report["verification"]["confirmed_total"], 14)
        self.assertEqual(report["verification"]["used_input_total"], 14)
        self.assertEqual(report["verification"]["queryable_input_total"], 34)
        self.assertTrue(all(report["verification"]["checks"].values()))
        self.assertEqual(
            report["totals"],
            {"statement": 14, "used": 14, "queryable": 34},
        )
        self.assertEqual(report["integrity"]["statement_total"], 14)
        self.assertEqual(report["integrity"]["receipt_total"], 34)
        self.assertEqual(report["integrity"]["receipt_values"], [7, 7, 9, 11])

        artifact = json.loads(paths["artifact"].read_text(encoding="utf-8"))
        self.assertEqual(artifact["statement"]["total"], 14)
        self.assertEqual(artifact["inputs"]["used_total"], 14)
        self.assertEqual(artifact["inputs"]["queryable_total"], 34)
        self.assertEqual(
            [row["value"] for row in artifact["statement"]["rows"]], [7, 7]
        )
        self.assertEqual(
            [row["issuer"] for row in artifact["statement"]["rows"]],
            ["db:measurement-worker", "human:reviewer-zhang"],
        )

    async def test_artifact_is_checked_against_plain_sqlite_rows(self):
        paths = await self.build()
        with sqlite3.connect(paths["database"]) as conn:
            rows = conn.execute(
                """
                SELECT o.product, o.period, o.value, r.kind, r.issuer
                FROM official_confirmation AS o
                JOIN source_receipt AS r ON r.receipt_id = o.receipt_id
                WHERE o.superseded_at IS NULL
                ORDER BY o.product, o.period
                """
            ).fetchall()
            receipt_values = conn.execute(
                "SELECT value FROM source_receipt ORDER BY received_at, receipt_id"
            ).fetchall()

        self.assertEqual(
            rows,
            [
                ("A", scenario.OLD_PERIOD, 7, "measurement", "db:measurement-worker"),
                ("A", scenario.NEW_PERIOD, 7, "manual", "human:reviewer-zhang"),
            ],
        )
        self.assertEqual(
            [value for (value,) in receipt_values], [7, 7, 9, 11]
        )

    async def test_artifact_tampering_is_detected(self):
        paths = await self.build()
        artifact = json.loads(paths["artifact"].read_text(encoding="utf-8"))
        artifact["statement"]["total"] = 16
        paths["artifact"].write_text(json.dumps(artifact), encoding="utf-8")

        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            with self.assertRaises(ArtifactMismatch):
                await ledger.verify_artifact(paths["artifact"])

    async def test_duplicate_request_with_different_value_is_rejected(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            with self.assertRaises(ReceiptConflict):
                await ledger.record_manual(
                    request_id=scenario.MANUAL_SAME_VALUE_REQUEST,
                    product=scenario.PRODUCT,
                    period=scenario.NEW_PERIOD,
                    issuer="human:reviewer-zhang",
                    value=8,
                    ticket_no="QA-2026-11-9999",
                    reviewer="reviewer-zhang",
                    reason="mutated replay",
                )

    async def test_duplicate_request_with_different_detail_is_rejected(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            with self.assertRaises(ReceiptConflict):
                await ledger.record_measurement(
                    request_id=scenario.MEASUREMENT_REQUEST,
                    product=scenario.PRODUCT,
                    period=scenario.OLD_PERIOD,
                    issuer="db:measurement-worker",
                    lines=[("calibrated_length", 3), ("extra", 4)],
                )

    async def test_committed_replacement_supersedes_earlier_version(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            replacement_id = await ledger.record_manual(
                request_id="req-manual-8-replacement",
                product=scenario.PRODUCT,
                period=scenario.NEW_PERIOD,
                issuer="human:reviewer-chen",
                value=8,
                ticket_no="QA-2026-11-0060",
                reviewer="reviewer-chen",
                reason="approved rework quantity",
            )
            result = await ledger.post(replacement_id, replace_existing=True)
            current = await ledger.official_row(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            history = await ledger.official_history(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            superseded = await ledger.get_receipt(scenario.NEW_MANUAL_RECEIPT)

        self.assertTrue(result.committed)
        self.assertEqual(current["value"], 8)
        self.assertEqual(current["issuer"], "human:reviewer-chen")
        self.assertEqual(len(history), 2)
        self.assertEqual(
            [row["value"] for row in history],
            [7, 8],
        )
        self.assertIsNotNone(history[0]["superseded_at"])
        self.assertIsNone(history[1]["superseded_at"])
        self.assertEqual(superseded["status"], "superseded")

    async def test_rolled_back_replacement_keeps_earlier_version_current(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            replacement_id = await ledger.record_manual(
                request_id="req-manual-8-rollback",
                product=scenario.PRODUCT,
                period=scenario.NEW_PERIOD,
                issuer="human:reviewer-chen",
                value=8,
                ticket_no="QA-2026-11-0061",
                reviewer="reviewer-chen",
                reason="unapproved rework quantity",
            )
            result = await ledger.post(
                replacement_id,
                replace_existing=True,
                simulate_outer_rollback=True,
            )
            current = await ledger.official_row(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            history = await ledger.official_history(
                scenario.PRODUCT, scenario.NEW_PERIOD
            )
            retained = await ledger.get_receipt(scenario.NEW_MANUAL_RECEIPT)

        self.assertTrue(result.applied)
        self.assertFalse(result.committed)
        self.assertEqual(current["value"], 7)
        self.assertEqual(current["issuer"], "human:reviewer-zhang")
        self.assertEqual(len(history), 1)
        self.assertIsNone(history[0]["superseded_at"])
        self.assertEqual(retained["status"], "posted")

    async def test_no_op_post_does_not_create_an_attempt(self):
        paths = await self.build()
        async with await ConfirmationLedger.open(paths["database"]) as ledger:
            result = await ledger.post(scenario.OLD_MEASUREMENT_RECEIPT)
            attempts = await ledger.posting_attempts(
                scenario.OLD_MEASUREMENT_RECEIPT
            )
            history = await ledger.official_history(
                scenario.PRODUCT, scenario.OLD_PERIOD
            )

        self.assertTrue(result.committed)
        self.assertEqual(result.attempt_id, "")
        self.assertEqual(attempts[0]["outer_result"], "committed")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(history), 1)

    async def test_sample_runs_in_a_fresh_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = await scenario.main(tmp)
            self.assertTrue(report["verification"]["ok"])
            self.assertTrue(Path(tmp, "quality-confirmation.sqlite").exists())
            self.assertTrue(
                Path(tmp, "quality-confirmation.statement.json").exists()
            )
