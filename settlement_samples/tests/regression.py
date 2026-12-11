"""Regression tests for the settlement export samples."""

import inspect
import json
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import aiosqlite

from .. import exports, ledger, store
from ..demo import run_demo
from ..model import (
    KIND_INTEGER,
    KIND_TEXT,
    UNIT_FEN,
    UNIT_YUAN,
    format_milli,
    validate_text_amount,
)


class SettlementTestCase(IsolatedAsyncioTestCase):
    def setUp(self):
        td = TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        self.db_path = self.dir / "test.db"

    async def seed_standard_rows(self, db):
        """Row 1: id "007" (string), text amount "1.230" yuan, note "".
        Row 2: id 7 (integer), integer amount 123 fen, note SQL NULL."""
        await store.add_contract(db, KIND_TEXT, "007", KIND_TEXT, "1.230", note="")
        await store.add_contract(db, KIND_INTEGER, 7, KIND_INTEGER, 123, note=None)


class PlainDisplayTest(SettlementTestCase):
    async def test_legacy_two_column_reopen(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await self.seed_standard_rows(db)
            rev = await store.publish_revision(db)
            rows = []
            async for segment in store.iter_segments(db, rev, 100):
                rows.extend(segment.rows)
            text = exports.render_plain(rows)
        self.assertEqual(text, "id,amount\n007,1.230\n7,1.23\n")
        self.assertEqual(text.encode("utf-8").decode("utf-8"), text)


class SettlementRawValueTest(SettlementTestCase):
    async def test_source_types_units_and_posting(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await self.seed_standard_rows(db)
            rev = await store.publish_revision(db)
            segments = [s async for s in store.iter_segments(db, rev, 100)]
            self.assertEqual(len(segments), 1)
            first, second = segments[0].rows
            self.assertEqual((first.id_kind, first.id_value), (KIND_TEXT, "007"))
            self.assertEqual((first.amount, first.unit), ("1.230", UNIT_YUAN))
            self.assertEqual((second.id_kind, second.id_value), (KIND_INTEGER, "7"))
            self.assertEqual((second.amount, second.unit), (123, UNIT_FEN))

            posted, skipped = await ledger.post_report(db, rev)
            self.assertEqual((posted, skipped), (2, 0))
            entries = await ledger.ledger_entries(db)
            self.assertEqual(len(entries), 2)
            for entry in entries:
                self.assertEqual(entry[5], 1230)  # both post 1.23 yuan
                self.assertEqual(format_milli(entry[5]), "1.23")

    async def test_segment_json_roundtrip_preserves_types(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await self.seed_standard_rows(db)
            rev = await store.publish_revision(db)
            segment = [s async for s in store.iter_segments(db, rev, 100)][0]
        payload = json.loads(exports.render_segment(segment))
        self.assertIsInstance(payload["rows"][0]["id"], str)
        self.assertEqual(payload["rows"][0]["id"], "007")
        self.assertIsInstance(payload["rows"][1]["id"], int)
        self.assertEqual(payload["rows"][1]["id"], 7)
        reopened = exports.parse_segment(json.dumps(payload))
        self.assertEqual(reopened.rows[0].id_kind, KIND_TEXT)
        self.assertEqual(reopened.rows[0].id_value, "007")
        self.assertEqual(reopened.rows[1].id_kind, KIND_INTEGER)
        self.assertEqual(reopened.rows[1].amount, 123)


class DisplayContractTest(SettlementTestCase):
    async def test_concurrent_two_and_three_column_readers(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await self.seed_standard_rows(db)
            await store.add_contract(
                db, KIND_TEXT, "9", KIND_TEXT, "2.500", note="已核对"
            )
            rev = await store.publish_revision(db)

        async with aiosqlite.connect(self.db_path) as legacy_db:
            # Legacy reader opens the two-column report and holds it open.
            legacy_segments = store.iter_segments(legacy_db, rev, 1)
            first = await legacy_segments.__anext__()
            self.assertEqual(
                exports.render_plain(first.rows), "id,amount\n007,1.230\n"
            )

            # New display reader opens the three-column report concurrently.
            async with aiosqlite.connect(self.db_path) as new_db:
                rows = []
                async for segment in store.iter_segments(new_db, rev, 100):
                    rows.extend(segment.rows)
                display_text = exports.render_display(rows)

            self.assertEqual(
                display_text,
                "id,amount,note\n"
                "007,1.230,\n"
                "7,1.23,(NULL)\n"
                "9,2.500,已核对\n",
            )
            # UTF-8 file roundtrip of the three-column report.
            path = self.dir / "display.csv"
            path.write_text(display_text, encoding="utf-8")
            self.assertEqual(path.read_text(encoding="utf-8"), display_text)

            # The legacy report has no note column and still finishes.
            rest = [s async for s in legacy_segments]
            legacy_text = exports.render_plain(
                first.rows + [r for s in rest for r in s.rows]
            )
            self.assertEqual(legacy_text.splitlines()[0], "id,amount")
            self.assertEqual(
                legacy_text.splitlines()[1:], ["007,1.230", "7,1.23", "9,2.500"]
            )


class AmountLimitTest(SettlementTestCase):
    async def test_text_amount_boundaries(self):
        self.assertTrue(validate_text_amount("12345678.0"))
        self.assertTrue(validate_text_amount("12345678.999"))
        self.assertFalse(validate_text_amount("123456789.00"))
        self.assertFalse(validate_text_amount("1.2345"))

    async def test_max_text_amount_keeps_decimals_and_posts(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await store.add_contract(
                db, KIND_TEXT, "007", KIND_TEXT, "12345678.0", note=""
            )
            rev = await store.publish_revision(db)
            rows = []
            async for segment in store.iter_segments(db, rev, 100):
                rows.extend(segment.rows)
            # one fraction digit is preserved in the display product
            self.assertIn("007,12345678.0\n", exports.render_plain(rows))
            posted, _ = await ledger.post_report(db, rev)
            self.assertEqual(posted, 1)
            entries = await ledger.ledger_entries(db)
            self.assertEqual(entries[0][5], 12345678000)
            self.assertEqual(format_milli(entries[0][5]), "12345678")

    async def test_oversize_text_amount_rejects_posting_but_recalculates(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await store.add_contract(db, KIND_TEXT, "007", KIND_TEXT, "1.230", note="")
            await store.add_contract(
                db, KIND_TEXT, "9", KIND_TEXT, "123456789.00", note=None
            )
            rev = await store.publish_revision(db)
            with self.assertRaises(ledger.ReportRejected):
                await ledger.post_report(db, rev)
            self.assertEqual(await ledger.ledger_entries(db), [])

            # historical settlement pages can still recalculate the report
            recalc = await ledger.recalculate(db, rev)
            self.assertFalse(recalc.valid)
            self.assertTrue(recalc.rows[0].ok)
            self.assertFalse(recalc.rows[1].ok)
            self.assertIn("123456789.00", recalc.rows[1].error)
            self.assertEqual(recalc.total_milli, 1230)


class SegmentedRecoveryTest(SettlementTestCase):
    async def test_revisions_keep_their_own_segments(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            await self.seed_standard_rows(db)
            rev1 = await store.publish_revision(db)

            # revision 1, first segment exported, then the connection aborts
            first_segment = [s async for s in store.iter_segments(db, rev1, 1)][:1]
            self.assertEqual(len(first_segment), 1)

            # while disconnected: 123 -> 125 fen, revision 2 published
            await store.update_contract_amount(db, 2, 125)
            rev2 = await store.publish_revision(db)

            # reopening revision 1 still shows 123 fen, revision 2 shows 125
            rev1_rows = [
                r async for s in store.iter_segments(db, rev1, 1) for r in s.rows
            ]
            rev2_rows = [
                r async for s in store.iter_segments(db, rev2, 1) for r in s.rows
            ]
            self.assertEqual((rev1_rows[1].amount, rev1_rows[1].unit), (123, UNIT_FEN))
            self.assertEqual((rev2_rows[1].amount, rev2_rows[1].unit), (125, UNIT_FEN))
            for rows in (rev1_rows, rev2_rows):
                self.assertEqual(rows[1].id_kind, KIND_INTEGER)
                self.assertEqual(rows[1].id_value, "7")

            # plain two-column product opens per revision too
            self.assertIn("7,1.23\n", exports.render_plain(rev1_rows))
            self.assertIn("7,1.25\n", exports.render_plain(rev2_rows))

    async def test_duplicate_segment_posts_once_independent_items_post_each(self):
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            # two originally independent items with the same amount
            await store.add_contract(db, KIND_INTEGER, 7, KIND_INTEGER, 123)
            await store.add_contract(db, KIND_INTEGER, 8, KIND_INTEGER, 123)
            rev = await store.publish_revision(db)
            segments = [s async for s in store.iter_segments(db, rev, 1)]
            self.assertEqual(len(segments), 2)

            # the same segment of revision 1 delivered twice posts once
            self.assertEqual(await ledger.post_segment(db, segments[0]), (1, 0))
            self.assertEqual(await ledger.post_segment(db, segments[0]), (0, 1))
            # the independent equal-amount item posts its own entry
            self.assertEqual(await ledger.post_segment(db, segments[1]), (1, 0))

            entries = await ledger.ledger_entries(db)
            self.assertEqual(len(entries), 2)
            self.assertEqual({e[2] for e in entries}, {1, 2})
            self.assertTrue(all(e[5] == 1230 for e in entries))


class StreamingTest(SettlementTestCase):
    async def test_segmented_reread_of_100k_rows_streams(self):
        note = "已核对" * 30
        async with aiosqlite.connect(self.db_path) as db:
            await store.init_db(db)
            for start in range(0, 100_000, 5_000):
                await db.executemany(
                    "INSERT INTO contracts (id_kind, id_value, amount_kind, "
                    "amount_text, amount_fen, note) VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (KIND_TEXT, f"{i:06d}", KIND_TEXT, "1.230", None, note)
                        for i in range(start, start + 5_000)
                    ],
                )
            await db.commit()
            rev = await store.publish_revision(db)
            self.assertEqual(await store.count_revision_rows(db, rev), 100_000)

            segments = store.iter_segments(db, rev, 1000)
            self.assertTrue(inspect.isasyncgen(segments))
            tracemalloc.start()
            count = 0
            max_segment = 0
            segment_count = 0
            async for segment in segments:
                segment_count += 1
                max_segment = max(max_segment, len(segment.rows))
                count += len(segment.rows)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            self.assertEqual(count, 100_000)
            self.assertEqual(segment_count, 100)
            self.assertLessEqual(max_segment, 1000)
            # the whole table is never materialized in Python memory
            self.assertLess(peak, 16 * 1024 * 1024)


class DemoArtifactsTest(SettlementTestCase):
    async def test_demo_produces_openable_artifacts(self):
        outdir = self.dir / "out"
        outdir.mkdir()
        manifest = await run_demo(outdir)
        self.assertEqual(manifest["revisions"], [1, 2])
        self.assertEqual(manifest["ledger"], {"posted": 2, "skipped": 1, "entries": 2})

        plain1 = (outdir / "plain" / "rev1.csv").read_text(encoding="utf-8")
        plain2 = (outdir / "plain" / "rev2.csv").read_text(encoding="utf-8")
        self.assertEqual(plain1, "id,amount\n007,1.230\n7,1.23\n")
        self.assertEqual(plain2, "id,amount\n007,1.230\n7,1.25\n")

        seg1 = exports.parse_segment(
            (outdir / "settlement" / "rev1" / "segment-001.json").read_text(
                encoding="utf-8"
            )
        )
        seg2 = exports.parse_segment(
            (outdir / "settlement" / "rev2" / "segment-001.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(seg1.rows[0].amount, 123)
        self.assertEqual(seg2.rows[0].amount, 125)
        self.assertEqual(seg1.rows[0].id_kind, KIND_INTEGER)

        display = (outdir / "display" / "rev2.csv").read_text(encoding="utf-8")
        self.assertEqual(
            display, "id,amount,note\n007,1.230,\n7,1.25,(NULL)\n"
        )

        ledger_csv = (outdir / "ledger.csv").read_text(encoding="utf-8")
        self.assertEqual(
            ledger_csv,
            "revision,segment,row_seq,id,amount_yuan\n"
            "1,0,1,007,1.23\n"
            "1,1,2,7,1.23\n",
        )
