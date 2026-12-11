# Copyright Amethyst Reese
# Licensed under the MIT license

import os
from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import aiosqlite

from finance_sampling import (
    DEFAULT_PAGE_SIZE,
    MAX_MATERIALIZED_ROWS,
    SamplingWindow,
    init_partition,
    open_sampling_window,
)

INSERT_SQL = (
    "INSERT INTO documents "
    "(doc_id, business_no, recipient_no, biz_date, amount) "
    "VALUES (?, ?, ?, ?, ?)"
)

CANONICAL_RECIPIENTS = [10, 12, 14, 18, 21]


class FinanceSamplingTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.partitions = [
            os.path.join(self.tempdir.name, f"partition_{index}.db")
            for index in range(2)
        ]

    async def asyncSetUp(self):
        for path in self.partitions:
            await init_partition(path)

    async def _insert(self, partition_index, rows):
        async with aiosqlite.connect(self.partitions[partition_index]) as conn:
            await conn.executemany(INSERT_SQL, rows)
            await conn.commit()

    async def _seed_canonical(self):
        await self._insert(
            0,
            [
                ("d10", "BIZ-1", 10, "2026-12-10", "100.00"),
                ("d12", "BIZ-2", 12, "2026-12-10", "50.00"),
                ("d18", "BIZ-1", 18, "2026-12-09", "20.00"),
            ],
        )
        await self._insert(
            1,
            [
                ("d14", "BIZ-3", 14, "2026-12-10", "7.50"),
                ("d12-resend", "BIZ-2", 12, "2026-12-10", "50.00"),
                ("d21", "BIZ-4", 21, None, "3.00"),
            ],
        )

    async def _flatten(self, pages):
        return [row.recipient_no for page in pages for row in page.rows]

    async def test_canonical_three_pages(self):
        await self._seed_canonical()
        async with SamplingWindow(
            self.partitions, CANONICAL_RECIPIENTS, page_size=2
        ) as window:
            pages = await window.fetch_all()

        self.assertEqual(
            [[row.recipient_no for row in page.rows] for page in pages],
            [[10, 12], [14, 18], [21]],
        )
        self.assertEqual([page.seq for page in pages], [1, 2, 3])
        self.assertEqual(
            [page.subtotal for page in pages],
            [Decimal("150.00"), Decimal("27.50"), Decimal("3.00")],
        )
        self.assertEqual(
            [page.materialized_rows for page in pages], [2, 2, 1]
        )
        self.assertEqual(window.materialized_by_page, [2, 2, 1])

    async def test_subtotal_recomputed_from_page_members(self):
        await self._insert(
            0,
            [
                ("a", "B1", 10, "2026-12-10", "100.00"),
                ("b", "B2", 12, "2026-12-10", "0.01"),
                ("c", "B3", 14, "2026-12-10", "9.99"),
            ],
        )
        async with SamplingWindow(
            self.partitions, [10, 12, 14], page_size=2
        ) as window:
            first = await window.fetch_page()
        self.assertEqual(first.subtotal, Decimal("100.01"))

    async def test_business_number_duplicates_are_kept(self):
        await self._insert(
            0,
            [
                ("a", "SAME-BIZ", 10, "2026-12-10", "100.00"),
                ("b", "SAME-BIZ", 18, "2026-12-09", "20.00"),
            ],
        )
        async with SamplingWindow(
            self.partitions, [10, 18], page_size=10
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(await self._flatten(pages), [10, 18])
        self.assertEqual(
            {row.business_no for page in pages for row in page.rows},
            {"SAME-BIZ"},
        )

    async def test_true_resend_same_recipient_collapsed_once(self):
        await self._insert(0, [("first", "B2", 12, "2026-12-10", "50.00")])
        await self._insert(1, [("resend", "B2", 12, "2026-12-10", "50.00")])
        async with SamplingWindow(
            self.partitions, [12], page_size=2
        ) as window:
            pages = await window.fetch_all()
        flat = [row for page in pages for row in page.rows]
        self.assertEqual([row.recipient_no for row in flat], [12])
        self.assertEqual(flat[0].doc_id, "first")

    async def test_resend_across_dated_and_undated_collapses_globally(self):
        await self._insert(0, [("dated-copy", "B2", 12, "2026-12-10", "50.00")])
        await self._insert(1, [("undated-copy", "B2", 12, None, "50.00")])
        async with SamplingWindow(
            self.partitions, [12], page_size=2
        ) as window:
            pages = await window.fetch_all()
        flat = [row for page in pages for row in page.rows]
        self.assertEqual(len(flat), 1)
        self.assertEqual(flat[0].doc_id, "dated-copy")
        self.assertEqual(flat[0].biz_date, "2026-12-10")

    async def test_undated_group_comes_last_sorted_ascending(self):
        await self._insert(
            0,
            [
                ("n30", "B", 30, None, "1.00"),
                ("n22", "B", 22, None, "2.00"),
                ("d10", "B", 10, "2026-12-10", "3.00"),
            ],
        )
        await self._insert(1, [("n25", "B", 25, None, "4.00")])
        async with SamplingWindow(
            self.partitions, [10, 22, 25, 30], page_size=2
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(
            await self._flatten(pages), [10, 22, 25, 30]
        )

    async def test_only_undated_documents(self):
        await self._insert(
            0, [("n9", "B", 9, None, "1.00"), ("n3", "B", 3, None, "2.00")]
        )
        async with SamplingWindow(
            self.partitions, [3, 9], page_size=1
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(await self._flatten(pages), [3, 9])

    async def test_same_date_tie_uses_recipient_ascending(self):
        rows = [
            (f"d{r}", f"B{r}", r, "2026-12-10", "1.00")
            for r in (31, 32, 33, 34, 35, 36, 37)
        ]
        await self._insert(0, rows[:4])
        await self._insert(1, rows[4:])
        async with SamplingWindow(
            self.partitions, [31, 32, 33, 34, 35, 36, 37], page_size=2
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(
            await self._flatten(pages), [31, 32, 33, 34, 35, 36, 37]
        )

    async def test_dates_ordered_newest_first_across_pages(self):
        await self._insert(
            0,
            [
                ("old", "B", 40, "2026-01-01", "1.00"),
                ("new", "B", 41, "2026-12-31", "1.00"),
                ("mid", "B", 42, "2026-06-15", "1.00"),
            ],
        )
        async with SamplingWindow(
            self.partitions, [40, 41, 42], page_size=2
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(
            [
                (row.recipient_no, row.biz_date)
                for page in pages
                for row in page.rows
            ],
            [
                (41, "2026-12-31"),
                (42, "2026-06-15"),
                (40, "2026-01-01"),
            ],
        )

    async def test_no_rows_lost_or_repeated_for_various_page_sizes(self):
        recipients = list(range(100, 120))
        dated = [
            (f"d{r}", f"B{r}", r, f"2026-12-{(r % 28) + 1:02d}", "1.00")
            for r in recipients[:15]
        ]
        undated = [
            (f"u{r}", f"B{r}", r, None, "1.00") for r in recipients[15:]
        ]
        await self._insert(0, dated[:8] + undated[:3])
        await self._insert(1, dated[8:] + undated[3:])

        expected_dated = sorted(
            dated, key=lambda row: (row[3], -row[2]), reverse=True
        )
        expected = [row[2] for row in expected_dated] + sorted(
            row[2] for row in undated
        )

        for page_size in (1, 2, 3, 5, 7, 20):
            with self.subTest(page_size=page_size):
                async with SamplingWindow(
                    self.partitions, recipients, page_size=page_size
                ) as window:
                    pages = await window.fetch_all()
                flattened = await self._flatten(pages)
                self.assertEqual(flattened, expected)
                self.assertEqual(len(flattened), len(set(flattened)))
                self.assertTrue(
                    all(
                        page.materialized_rows <= page_size
                        for page in pages
                    )
                )

    async def test_out_of_window_rows_never_materialized(self):
        outside = [
            (f"x{i}", "B9", 100000 + i, "2026-11-01", "1.00")
            for i in range(250000)
        ]
        await self._insert(0, outside)
        outside_second = [
            (f"y{i}", "B9", 400000 + i, "2026-11-02", "1.00")
            for i in range(250000)
        ]
        await self._insert(1, outside_second)
        await self._seed_canonical()

        traced = []
        async with SamplingWindow(
            self.partitions,
            CANONICAL_RECIPIENTS,
            page_size=2,
            trace_callback=traced.append,
        ) as window:
            first = await window.fetch_page()
            pages = [first] + await window.fetch_all()

        sampling_sql = [
            statement
            for statement in traced
            if statement.lstrip().startswith("WITH")
        ]
        self.assertTrue(sampling_sql)
        for statement in sampling_sql:
            self.assertIn("recipient_no IN", statement)
            self.assertIn("LIMIT", statement)
        self.assertEqual(
            [row.recipient_no for row in first.rows], [10, 12]
        )
        self.assertEqual(first.materialized_rows, 2)
        self.assertEqual(
            await self._flatten(pages), [10, 12, 14, 18, 21]
        )
        self.assertEqual(
            sum(page.materialized_rows for page in pages), 5
        )

    async def test_materialized_cap_never_exceeds_32(self):
        recipients = list(range(500, 540))
        await self._insert(
            0,
            [
                (f"d{r}", f"B{r}", r, "2026-12-10", "1.00")
                for r in recipients[:20]
            ],
        )
        await self._insert(
            1,
            [
                (f"d{r}", f"B{r}", r, "2026-12-10", "1.00")
                for r in recipients[20:]
            ],
        )
        async with SamplingWindow(
            self.partitions,
            recipients,
            page_size=MAX_MATERIALIZED_ROWS,
            max_materialized=MAX_MATERIALIZED_ROWS,
        ) as window:
            pages = await window.fetch_all()
        self.assertTrue(
            all(
                page.materialized_rows <= MAX_MATERIALIZED_ROWS
                for page in pages
            )
        )

    async def test_snapshot_ignores_concurrent_same_day_arrival(self):
        await self._seed_canonical()
        registered = CANONICAL_RECIPIENTS + [11]
        async with SamplingWindow(
            self.partitions, registered, page_size=2
        ) as window:
            first = await window.fetch_page()
            self.assertEqual(
                [row.recipient_no for row in first.rows], [10, 12]
            )

            async with aiosqlite.connect(self.partitions[0]) as writer:
                await writer.execute(
                    INSERT_SQL,
                    ("d11", "BIZ-5", 11, "2026-12-10", "9.00"),
                )
                await writer.commit()

            rest = await window.fetch_all()
            self.assertEqual(
                [10, 12] + await self._flatten(rest),
                [10, 12, 14, 18, 21],
            )

            window.reset()
            refetched = await window.fetch_all()
            self.assertEqual(
                await self._flatten(refetched), [10, 12, 14, 18, 21]
            )

        async with SamplingWindow(
            self.partitions, registered, page_size=2
        ) as fresh:
            self.assertEqual(
                await self._flatten(await fresh.fetch_all()),
                [10, 11, 12, 14, 18, 21],
            )

    async def test_reset_allows_full_sequence_refetch(self):
        await self._seed_canonical()
        async with SamplingWindow(
            self.partitions, CANONICAL_RECIPIENTS, page_size=2
        ) as window:
            first_run = await self._flatten(await window.fetch_all())
            window.reset()
            second_run = await self._flatten(await window.fetch_all())
        self.assertEqual(first_run, [10, 12, 14, 18, 21])
        self.assertEqual(second_run, first_run)

    async def test_exhausted_window_keeps_returning_none(self):
        await self._seed_canonical()
        async with SamplingWindow(
            self.partitions, CANONICAL_RECIPIENTS, page_size=2
        ) as window:
            await window.fetch_all()
            self.assertIsNone(await window.fetch_page())
            self.assertIsNone(await window.fetch_page())

    async def test_empty_result_for_unknown_recipients(self):
        await self._seed_canonical()
        async with SamplingWindow(
            self.partitions, [999], page_size=2
        ) as window:
            self.assertIsNone(await window.fetch_page())
            self.assertEqual(window.seq, 0)

    async def test_single_partition(self):
        await self._insert(
            0,
            [
                ("d10", "B1", 10, "2026-12-10", "100.00"),
                ("d21", "B2", 21, None, "3.00"),
            ],
        )
        async with SamplingWindow(
            [self.partitions[0]], [10, 21], page_size=1
        ) as window:
            pages = await window.fetch_all()
        self.assertEqual(await self._flatten(pages), [10, 21])

    async def test_three_partitions_with_resends(self):
        third = os.path.join(self.tempdir.name, "partition_2.db")
        await init_partition(third)
        partitions = self.partitions + [third]
        await self._insert(0, [("a", "B", 10, "2026-12-10", "1.00")])
        await self._insert(1, [("b", "B", 10, "2026-12-10", "1.00")])
        async with aiosqlite.connect(third) as conn:
            await conn.execute(
                INSERT_SQL, ("c", "B", 10, "2026-12-10", "1.00")
            )
            await conn.commit()
        async with SamplingWindow(
            partitions, [10], page_size=2
        ) as window:
            pages = await window.fetch_all()
        flat = [row for page in pages for row in page.rows]
        self.assertEqual(len(flat), 1)
        self.assertEqual(flat[0].doc_id, "a")

    async def test_duplicate_recipient_registration_is_deduped(self):
        await self._seed_canonical()
        async with SamplingWindow(
            self.partitions, [10, 10, 12, 12, 14, 18, 21], page_size=2
        ) as window:
            self.assertEqual(
                window.registered_recipient_numbers,
                (10, 12, 14, 18, 21),
            )
            pages = await window.fetch_all()
        self.assertEqual(
            await self._flatten(pages), [10, 12, 14, 18, 21]
        )

    async def test_default_page_size_constant(self):
        self.assertEqual(DEFAULT_PAGE_SIZE, 2)
        self.assertEqual(MAX_MATERIALIZED_ROWS, 32)
        window = SamplingWindow(self.partitions, [10])
        self.assertEqual(window.page_size, 2)

    async def test_validation_errors(self):
        with self.assertRaises(ValueError):
            SamplingWindow([], [10])
        with self.assertRaises(ValueError):
            SamplingWindow(self.partitions, [])
        with self.assertRaises(ValueError):
            SamplingWindow(self.partitions, [10], page_size=0)
        with self.assertRaises(ValueError):
            SamplingWindow(self.partitions, [10], page_size=33)
        with self.assertRaises(ValueError):
            SamplingWindow(
                self.partitions, [10], page_size=5, max_materialized=4
            )

    async def test_operations_before_open_and_after_close(self):
        window = SamplingWindow(self.partitions, [10])
        with self.assertRaises(ValueError):
            await window.fetch_page()
        with self.assertRaises(ValueError):
            window.reset()

        await window.open()
        await window.aclose()
        self.assertTrue(window.closed)
        with self.assertRaises(ValueError):
            await window.fetch_page()

    async def test_context_manager_lifecycle(self):
        window = SamplingWindow(self.partitions, [10])
        async with window:
            self.assertIsNotNone(window._conn)
            self.assertIsNone(await window.fetch_page())
        self.assertTrue(window.closed)
        self.assertIsNone(window._conn)

    async def test_coroutine_factory_opens_window(self):
        await self._seed_canonical()
        window = await open_sampling_window(
            self.partitions, CANONICAL_RECIPIENTS, page_size=2
        )
        try:
            self.assertIsNotNone(window._conn)
            pages = await window.fetch_all()
            self.assertEqual(
                await self._flatten(pages), [10, 12, 14, 18, 21]
            )
        finally:
            await window.aclose()
        self.assertTrue(window.closed)

    async def test_decimal_amounts_and_row_fields(self):
        await self._insert(
            0, [("d10", "B1", 10, "2026-12-10", "12.345")]
        )
        async with SamplingWindow(
            self.partitions, [10], page_size=2
        ) as window:
            page = await window.fetch_page()
        row = page.rows[0]
        self.assertEqual(row.amount, Decimal("12.345"))
        self.assertEqual(row.biz_date, "2026-12-10")
        self.assertEqual(row.business_no, "B1")
        self.assertEqual(row.doc_id, "d10")
