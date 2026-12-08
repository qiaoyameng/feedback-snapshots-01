"""Large-scale, real upgrade+rollback checks for disk peak and latency.

Each legacy path is genuinely upgraded to the new revision and rolled back
once on a 100,000-row archive.  Two budgets are enforced:

* extra peak disk usage must stay within two full table+index rebuilds;
* a concurrent legacy reader's single-query wait must stay under five seconds.
"""

from __future__ import annotations

import threading
import time

from legacy_entries import checks
from legacy_entries import engine
from legacy_entries import schema

from ._base import TempDatabaseCase

ROWS = 100_000
READER_WAIT_BUDGET_SECONDS = 5.0
REBUILD_BUDGET_MULTIPLIER = 2


def _rebuild_bytes(con) -> int:
    """Logical bytes of the entries table and its two indexes."""
    names = (
        schema.TABLE,
        schema.PLAIN_INDEX,
        schema.EXPRESSION_INDEX,
    )
    placeholders = ",".join("?" for _ in names)
    return con.execute(
        f"SELECT COALESCE(sum(pgsize),0) FROM dbstat WHERE name IN "
        f"({placeholders})",
        names,
    ).fetchone()[0]


class LargeScaleCase(TempDatabaseCase):
    variant = "a"

    def _run_one_direction(self, path, direction, reader_samples, peak):
        stop = threading.Event()

        def sampler() -> None:
            while not stop.is_set():
                peak["physical"] = max(peak["physical"],
                                       engine.physical_bytes(path))
                time.sleep(0.0002)

        sample_thread = threading.Thread(target=sampler, daemon=True)
        sample_thread.start()

        def reader_loop() -> None:
            reader = engine.connect(path)
            try:
                while not stop.is_set():
                    start = time.perf_counter()
                    reader.execute(
                        f"SELECT count(*) FROM {schema.TABLE}"
                    ).fetchone()
                    reader.execute(
                        "EXPLAIN QUERY PLAN " + checks.EXPRESSION_QUERY,
                        ("cd1",),
                    ).fetchall()
                    reader_samples.append(time.perf_counter() - start)
                    time.sleep(0.0005)
            finally:
                reader.close()

        reader_thread = threading.Thread(target=reader_loop, daemon=True)
        reader_thread.start()

        writer = engine.connect(path)
        try:
            def on_progress(_phase, writer_con):
                peak["logical"] = max(
                    peak["logical"], engine.logical_bytes(writer_con))

            if direction == "upgrade":
                # Logical peak is observed on the writer while old and new
                # tables coexist, via the 'copied'/'indexed' progress hooks.
                engine.upgrade(
                    writer,
                    fail_index_once=True,
                    progress=on_progress,
                )
            else:
                engine.downgrade(
                    writer,
                    fail_index_once=True,
                    progress=on_progress,
                )
        finally:
            writer.close()
            stop.set()
            sample_thread.join(timeout=5)
            reader_thread.join(timeout=5)

    def test_full_round_trip_within_budgets(self) -> None:
        path = self.seed(self.variant, rows=ROWS)
        total_rows = ROWS + 2  # seeded rows + archived duplicate fixtures

        baseline_con = engine.connect(path)
        baseline_logical = engine.logical_bytes(baseline_con)
        baseline_con.close()
        baseline_physical = engine.physical_bytes(path)

        peak = {"physical": baseline_physical, "logical": baseline_logical}
        reader_samples: list[float] = []

        started = time.perf_counter()
        self._run_one_direction(path, "upgrade", reader_samples, peak)
        upgraded = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(upgraded), "new")
            self.assertEqual(checks.row_count(upgraded), total_rows)
            rebuild_bytes = _rebuild_bytes(upgraded)
            self.assertGreater(rebuild_bytes, 0)
        finally:
            upgraded.close()

        self._run_one_direction(path, "downgrade", reader_samples, peak)
        elapsed = time.perf_counter() - started

        rolled_back = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(rolled_back), self.variant)
            self.assertEqual(checks.row_count(rolled_back), total_rows)
            self.assertEqual(
                checks.master_sql(rolled_back, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            self.assert_no_temp_objects(rolled_back)
        finally:
            rolled_back.close()

        budget = REBUILD_BUDGET_MULTIPLIER * rebuild_bytes
        extra_logical = peak["logical"] - baseline_logical
        extra_physical = peak["physical"] - baseline_physical

        # Deterministic, page-accounted extra data must fit the budget.
        self.assertLessEqual(
            extra_logical, budget,
            f"logical extra {extra_logical} exceeds 2x rebuild {budget}",
        )
        # On-disk footprint (main file + WAL + SHM) must fit the same budget.
        self.assertLessEqual(
            extra_physical, budget,
            f"physical extra {extra_physical} exceeds 2x rebuild {budget}",
        )
        self.assertLess(
            max(reader_samples), READER_WAIT_BUDGET_SECONDS,
            "legacy reader wait exceeded the five-second maintenance budget",
        )

        # Surface the measurements for visibility.
        print(
            f"\n[{self.variant}] rows={ROWS} elapsed={elapsed:.3f}s "
            f"rebuild={rebuild_bytes} extra_logical={extra_logical} "
            f"extra_physical={extra_physical} "
            f"max_reader_wait={max(reader_samples):.4f}s"
        )


class VariantALargeScaleTest(LargeScaleCase):
    variant = "a"


class VariantBLargeScaleTest(LargeScaleCase):
    variant = "b"
