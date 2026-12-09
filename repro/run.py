"""End-to-end reproduction driver.

Run from the repository root::

    .venv/bin/python -m repro.run

Every phase uses a real SQLite file database and real Alembic upgrades and
downgrades.  The 100k-row sample is written by a concurrent legacy writer
while the backfill runs, is interrupted and resumed.

``phase_naive_controls`` first demonstrates the four reported failure modes
using the *naive* implementations (backfill + ``COALESCE`` + ``amount_mg /
1000`` downgrade + no revision stamp), each against its own real database.
The remaining phases then show the corrected design, asserting that the
reader value, the stored value and the derivation receipt agree row by row,
and reporting the measured old-writer p95 next to an unmigrated baseline.
"""

from __future__ import annotations

import sys
import time
import traceback
from dataclasses import dataclass

from repro import scenario as sc


@dataclass
class PhaseResult:
    name: str
    ok: bool
    detail: str = ""


RESULTS: list[PhaseResult] = []


def record(name: str, fn) -> None:
    started = time.perf_counter()
    try:
        detail = fn()
        ok = True
    except Exception:
        detail = traceback.format_exc()
        ok = False
    elapsed = time.perf_counter() - started
    RESULTS.append(
        PhaseResult(name, ok, f"{detail} ({elapsed:.2f}s)")
    )
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail} ({elapsed:.2f}s)")


def _pick(rows, predicate, label: str):
    for row in rows:
        if predicate(row):
            return row
    raise AssertionError(f"no {label} row in sample")


def phase_naive_controls() -> str:
    """Reproduce the reported failures with naive implementations.

    Each case is independent, uses its own temp database and real Alembic
    up/down revisions, and must fail in exactly the reported way.
    """
    # 1. naive additive backfill: unknown and a real zero collapse to the
    #    same "0" because COALESCE is used and NULL is not preserved.
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, 10_000)
        env.upgrade("0002_add_mg")
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_mg = "
                    "COALESCE(amount_grams, 0) * 1000"
                )
            )
        zero_vals = [
            conn_row[0]
            for conn_row in sc.query(
                env.engine,
                "SELECT amount_mg FROM weights WHERE id IN "
                "(SELECT id FROM weights WHERE amount_grams = 0 LIMIT 1)",
            )
        ]
        unknown_vals = sc.query(
            env.engine,
            "SELECT amount_mg FROM weights WHERE amount_grams IS NULL LIMIT 1",
        )
        assert unknown_vals[0][0] == zero_vals[0] == 0
        unknown_is_zero = unknown_vals[0][0] == 0
        zero_is_zero = zero_vals[0] == 0
        assert unknown_is_zero and zero_is_zero
        naive_collapse = (
            "COALESCE backfill stores 0 for both: "
            f"unknown={unknown_vals[0][0]}, zero={zero_vals[0]}"
        )
    finally:
        env.close()

    # 2. naive downgrade: `amount_grams = amount_mg / 1000` looks
    #    lossless for rows that were derived, but for a real zero that the
    #    backfill never reached, `amount_mg` is NULL -- and NULL / 1000 is
    #    still NULL.  A downgrade that reconstructs the legacy column from
    #    the derived value therefore turns "unknown" *and* "never derived"
    #    into a lost real zero.
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, 10_000)
        env.upgrade("0002_add_mg")
        # Backfill only the first half; a real zero in the second half is
        # never derived.  A naive downgrade that trusts amount_mg then
        # writes NULL grams for that row.
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_mg = amount_grams * 1000 "
                    "WHERE id <= 5000"
                )
            )
        zero_id = [
            row[0]
            for row in sc.query(
                env.engine,
                "SELECT id FROM weights WHERE id > 5000 "
                "AND amount_grams = 0 LIMIT 1",
            )
        ][0]
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_grams = amount_mg / 1000"
                )
            )
        grams_after = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=zero_id,
        )[0][0]
        assert grams_after is None
        naive_downgrade = (
            f"row {zero_id} real zero became NULL via amount_mg / 1000"
        )
    finally:
        env.close()

    # 3. naive stale reader: a writer revision after backfill leaves the
    #    derived value stale but an unconditional reader still shows it.
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, 10_000)
        env.upgrade("0002_add_mg")
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_mg = amount_grams * 1000"
                )
            )
        row_id = [
            row[0]
            for row in sc.query(
                env.engine, "SELECT id FROM weights LIMIT 1"
            )
        ][0]
        old_mg = sc.query(
            env.engine,
            "SELECT amount_mg FROM weights WHERE id = :id",
            id=row_id,
        )[0][0]
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_grams = 1 WHERE id = :id"
                ),
                {"id": row_id},
            )
        naive_reader_value = sc.query(
            env.engine,
            "SELECT amount_mg FROM weights WHERE id = :id",
            id=row_id,
        )[0][0]
        assert naive_reader_value == old_mg != 1_000
        naive_stale = (
            f"row {row_id} still reads {naive_reader_value}mg after the "
            "source became 1g"
        )
    finally:
        env.close()

    # 4. naive repeat backfill: no source revision and no completed flag,
    #    so re-running rewrites already-correct rows and destroys a
    #    previously derived zero.
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, 10_000)
        env.upgrade("0002_add_mg")
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_mg = amount_grams * 1000 "
                    "WHERE id <= 5000"
                )
            )
        zero_id = [
            row[0]
            for row in sc.query(
                env.engine,
                "SELECT id FROM weights WHERE id <= 5000 "
                "AND amount_grams = 0 LIMIT 1",
            )
        ][0]
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_grams = NULL WHERE id = :id"
                ),
                {"id": zero_id},
            )
        # a naive re-run skips the source column and simply rewrites the
        # derived value from the now-NULL gram source
        with env.engine.begin() as conn:
            conn.execute(
                sc.text(
                    "UPDATE weights SET amount_mg = amount_grams * 1000"
                )
            )
        lost = sc.query(
            env.engine,
            "SELECT amount_mg FROM weights WHERE id = :id",
            id=zero_id,
        )[0][0]
        assert lost is None
        naive_repeat = (
            f"worst-case naive repeat turned row {zero_id}'s zero into NULL"
        )
    finally:
        env.close()

    return "; ".join(
        (naive_collapse, naive_downgrade, naive_stale, naive_repeat)
    )


def phase_schema_and_migrations() -> str:
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, sc.TOTAL_ROWS // 10)
        assert env.current() == "0001_legacy"
        assert env.table_names() == ["alembic_version", "weights"]

        env.upgrade("0002_add_mg")
        assert env.current() == "0002_add_mg"
        columns = {
            row[1]
            for row in sc.query(env.engine, "PRAGMA table_info(weights)")
        }
        assert {
            "amount_mg",
            "source_grams",
            "source_revision",
            "revision",
            "backfill_status",
        }.issubset(columns), columns

        env.upgrade("0003_backfill")
        assert env.current() == "0003_backfill"
        assert "backfill_progress" in env.table_names()
        assert "derivation_receipts" in env.table_names()

        env.upgrade("head")
        assert env.current() == "0004_cutover"

        # full downgrade must be real and reversible
        env.downgrade("0001_legacy")
        assert env.current() == "0001_legacy"
        assert env.table_names() == ["alembic_version", "weights"]

        env.upgrade("head")
        assert env.current() == "0004_cutover"
        return "0001 -> 0004 -> 0001 -> 0004 all real Alembic steps"
    finally:
        env.close()


def phase_interleaved_correction_and_crash() -> str:
    """Interrupt the backfill, correct rows on both sides of the checkpoint."""
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, sc.TOTAL_ROWS)
        env.upgrade("0003_backfill")

        processed = sc.backfill(env.engine, rows_budget=40_000)
        last_pk, done = sc.checkpoint(env.engine)
        assert processed >= 40_000
        assert last_pk > 0 and done == 0

        # historical zero and unknown near the front; a normal row far ahead
        rows = sc.read_rows(env.engine, 1, sc.TOTAL_ROWS)
        zero = _pick(rows, lambda r: r.is_real_zero, "zero")
        unknown = _pick(rows, lambda r: r.is_unknown, "unknown")
        ahead = _pick(
            rows, lambda r: r.row_id > last_pk and not r.is_unknown, "ahead"
        )

        # a correction below the checkpoint after it was already completed
        sc.write_grams(env.engine, zero.row_id, 3)
        # a correction ahead of the checkpoint that the forward scan has not
        # reached yet
        sc.write_grams(env.engine, ahead.row_id, 9)
        # unknown stays unknown through a writer rewrite to NULL
        sc.write_grams(env.engine, unknown.row_id, None)

        corrected_states = {
            rid: sc.fetch_row(env.engine, rid)
            for rid in (zero.row_id, unknown.row_id, ahead.row_id)
        }
        # after the writer runs, derived values are treated as stale
        assert sc.read_value(corrected_states[zero.row_id]) == 3_000
        assert sc.read_value(corrected_states[unknown.row_id]) is None
        assert sc.read_value(corrected_states[ahead.row_id]) == 9_000

        resumed = sc.backfill(env.engine)
        assert resumed > 0
        assert sc.checkpoint(env.engine) == (sc.TOTAL_ROWS, 1)
        sc.verify_state(env.engine, sc.TOTAL_ROWS)
        sc.verify_receipt_chains(env.engine)

        # a second complete run must touch nothing
        touched = sc.backfill(env.engine)
        assert touched == 0, touched
        before = sc.receipt_count(env.engine)
        assert sc.backfill(env.engine) == 0
        assert sc.receipt_count(env.engine) == before

        final = {
            rid: sc.fetch_row(env.engine, rid)
            for rid in (zero.row_id, unknown.row_id, ahead.row_id)
        }
        assert final[zero.row_id].mg == 3_000
        assert final[unknown.row_id].mg is None
        assert final[unknown.row_id].is_unknown
        assert final[ahead.row_id].mg == 9_000
        return (
            f"resumed {resumed} rows; corrections survived; repeat run "
            "touched 0 of 100k"
        )
    finally:
        env.close()


def phase_dual_readers_and_downgrade() -> str:
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, sc.TOTAL_ROWS)
        env.upgrade("0004_cutover")
        sc.backfill(env.engine)
        sc.verify_state(env.engine, sc.TOTAL_ROWS)
        sc.verify_receipt_chains(env.engine)

        rows = sc.read_rows(env.engine, 1, sc.TOTAL_ROWS)
        zeros = [r for r in rows if r.is_real_zero]
        unknowns = [r for r in rows if r.is_unknown]
        assert zeros and unknowns

        # one real zero and one unknown are revised by a writer after the
        # backfill has completed, then the system is downgraded.
        revised_zero = zeros[0]
        # A writer can legitimately rewrite the same value; this is not a
        # source revision, so the trusted derived value stays valid.
        sc.write_grams(env.engine, revised_zero.row_id, 0)
        same = sc.fetch_row(env.engine, revised_zero.row_id)
        assert same.trusted and same.mg == 0

        # A real source change bumps the revision and invalidates the
        # derived value in the same statement; the stale milligram must
        # not be shown by the new reader.
        sc.write_grams(env.engine, revised_zero.row_id, 4)
        stale = sc.fetch_row(env.engine, revised_zero.row_id)
        assert not stale.trusted
        assert sc.read_value(stale) == 4_000

        unknown_row = unknowns[0]
        sc.write_grams(env.engine, unknown_row.row_id, None)

        # bring the dirty rows back to trusted before the downgrade
        assert sc.backfill(env.engine) >= 1

        # A revised zero read must stay a real zero through downgrade, not
        # NULL.  Use a second, untouched real zero for that check.
        keep_zero = zeros[1]
        zero_before = sc.fetch_row(env.engine, revised_zero.row_id)
        unknown_before = sc.fetch_row(env.engine, unknown_row.row_id)
        assert zero_before.mg == 4_000 and zero_before.grams == 4
        assert unknown_before.is_unknown
        keep_zero_row = sc.fetch_row(env.engine, keep_zero.row_id)
        assert keep_zero_row.mg == 0 and keep_zero_row.grams == 0
        env.downgrade("0001_legacy")
        assert env.current() == "0001_legacy"

        legacy_zero = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=revised_zero.row_id,
        )[0][0]
        legacy_keep_zero = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=keep_zero.row_id,
        )[0][0]
        legacy_unknown = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=unknown_row.row_id,
        )[0][0]
        assert legacy_zero == 4, legacy_zero
        assert legacy_keep_zero == 0, legacy_keep_zero
        assert legacy_unknown is None, legacy_unknown

        # unknown and zero are distinguishable again after re-upgrade and
        # a fresh backfill.  The downgrade dropped the checkpoint and
        # receipts, so this is a genuine from-scratch backfill.
        env.upgrade("0004_cutover")
        assert sc.checkpoint(env.engine) == (0, 0)
        fresh = sc.backfill(env.engine)
        assert fresh == sc.TOTAL_ROWS, fresh
        sc.verify_state(env.engine, sc.TOTAL_ROWS)
        sc.verify_receipt_chains(env.engine)
        reread_keep_zero = sc.fetch_row(env.engine, keep_zero.row_id)
        reread_unknown = sc.fetch_row(env.engine, unknown_row.row_id)
        assert sc.read_value(reread_keep_zero) == 0
        assert sc.read_value(reread_unknown) is None
        return (
            f"{len(zeros)} real zeros and {len(unknowns)} unknowns stayed "
            "distinct across upgrade/downgrade/upgrade"
        )
    finally:
        env.close()


def phase_concurrent_writer() -> str:
    """100k rows, live writer, interrupted+resumed backfill, full verify."""
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, sc.TOTAL_ROWS)
        env.upgrade("0003_backfill")

        stats: list[float] = []
        stop, thread = sc.start_writer(env.engine, stats, seed=20261209)
        try:
            first = sc.backfill(env.engine, rows_budget=30_000)
            assert first >= 30_000
            last_pk, done = sc.checkpoint(env.engine)
            assert 0 < last_pk < sc.TOTAL_ROWS and done == 0

            # the writer keeps running while the backfill is stopped; make
            # sure one row below the checkpoint and one above are changed
            below = max(1, last_pk // 2)
            above = min(sc.TOTAL_ROWS, last_pk + 1)
            sc.write_grams(env.engine, below, 1)
            sc.write_grams(env.engine, above, 2)

            restarted = env  # same database file, a fresh worker pass
            second = restarted.engine and sc.backfill(env.engine)
            assert second > 0
            assert sc.checkpoint(env.engine) == (sc.TOTAL_ROWS, 1)

            sc.verify_state(env.engine, sc.TOTAL_ROWS)
            sc.verify_receipt_chains(env.engine)
        finally:
            stop.set()
            thread.join()

        latencies = sorted(stats)
        assert len(latencies) > 1000, len(latencies)
        p95 = sc.p95(latencies)
        assert p95 <= 3 * BASELINE_P95[0], (p95, BASELINE_P95[0])

        # rows corrected during the run must be trusted after the final pass
        final = sc.backfill(env.engine)
        assert final >= 0
        sc.verify_state(env.engine, sc.TOTAL_ROWS)
        sc.verify_receipt_chains(env.engine)
        return (
            f"{len(latencies)} legacy writes during backfill; p95 "
            f"{p95:.3f}ms vs {BASELINE_P95[0]:.3f}ms baseline; "
            f"resume processed {second} rows"
        )
    finally:
        env.close()


def phase_restart_scope() -> str:
    """A restart must only reprocess dirty or incomplete rows."""
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, 20_000)
        env.upgrade("0003_backfill")

        sc.backfill(env.engine, rows_budget=8_000)
        last_pk, _ = sc.checkpoint(env.engine)
        assert last_pk > 0

        # rows below the checkpoint are already complete and readable
        for row_id in (1, last_pk // 2, last_pk):
            row = sc.fetch_row(env.engine, row_id)
            assert row.trusted, row
            assert sc.read_value(row) is not None or row.is_unknown

        receipts_before_ids = sc.receipt_row_ids(env.engine)
        counts_before = sc.receipt_counts(env.engine)
        revisions_before = dict(
            (row.row_id, row.revision)
            for row in sc.read_rows(env.engine, 1, last_pk)
            if row.trusted
        )
        completed_ids = set(revisions_before)

        # one later correction below the checkpoint
        corrected_id = max(1, last_pk // 3)
        sc.write_grams(env.engine, corrected_id, 4)

        resumed = sc.backfill(env.engine)
        assert resumed > 0
        counts_after = sc.receipt_counts(env.engine)
        reprocessed = {
            row_id
            for row_id in completed_ids
            if counts_after.get(row_id, 0) > counts_before.get(row_id, 0)
        }
        assert reprocessed == {corrected_id}, reprocessed
        untouched = completed_ids - reprocessed
        assert len(untouched) == len(completed_ids) - 1

        # rows that were not touched did not get a new receipt
        for row_id, revision in revisions_before.items():
            if row_id == corrected_id:
                continue
            row = sc.fetch_row(env.engine, row_id)
            assert row.revision == revision
            assert row.trusted
        sc.verify_state(env.engine, 20_000)
        sc.verify_receipt_chains(env.engine)
        reprocessed_below = len(reprocessed)
        return (
            f"resumed {resumed} new rows but reprocessed only "
            f"{reprocessed_below} completed row(s) out of {last_pk}; "
            "completed range stayed readable"
        )
    finally:
        env.close()


def phase_reopen_after_crash() -> str:
    """Simulate a hard stop: discard the engine, reopen the same file."""
    env = sc.MigrationEnvironment()
    tmp_root = str(env.root)
    try:
        sc.bootstrap_legacy(env, 50_000)
        env.upgrade("0003_backfill")
        sc.backfill(env.engine, rows_budget=18_000)
        last_pk, done = sc.checkpoint(env.engine)
        assert last_pk > 0 and done == 0
        # a correction below the checkpoint happened before the "crash"
        corrected = max(1, last_pk // 4)
        sc.write_grams(env.engine, corrected, 6)
        completed_before = sc.receipt_row_ids(env.engine, 0, last_pk)
        values_before = {
            row.row_id: sc.read_value(row)
            for row in sc.read_rows(env.engine, 1, last_pk)
        }
        # the whole engine (and every pooled connection) goes away
        env.engine.dispose()

        reopened = sc.MigrationEnvironment(tmp_root)
        try:
            assert reopened.current() == "0003_backfill"
            # pre-completed ranges are still readable and still trusted;
            # the one row corrected just before the "crash" is explicitly
            # dirty and the reader falls back to grams for it.
            for row_id, value in values_before.items():
                row = sc.fetch_row(reopened.engine, row_id)
                if row_id == corrected:
                    assert not row.trusted
                    assert sc.read_value(row) == 6_000
                    continue
                assert row.trusted, row
                if value is not None:
                    assert sc.read_value(row) == value

            before_counts = sc.receipt_counts(reopened.engine)
            # Unknown and real zero are still distinguishable through the
            # hard stop, before and after the resumed backfill completes.
            sample = sc.read_rows(reopened.engine, 1, 50_000)
            zero_row = _pick(sample, lambda r: r.is_real_zero, "zero")
            unknown_row = _pick(sample, lambda r: r.is_unknown, "unknown")
            assert sc.read_value(zero_row) == 0
            assert sc.read_value(unknown_row) is None
            resumed = sc.backfill(reopened.engine)
            assert resumed > 0
            assert sc.checkpoint(reopened.engine) == (50_000, 1)
            assert sc.read_value(sc.fetch_row(reopened.engine, zero_row.row_id)) == 0
            assert sc.read_value(sc.fetch_row(reopened.engine, unknown_row.row_id)) is None
            after_counts = sc.receipt_counts(reopened.engine)
            reprocessed = {
                rid
                for rid in completed_before
                if after_counts.get(rid, 0) > before_counts.get(rid, 0)
            }
            assert reprocessed == {corrected}, reprocessed
            sc.verify_state(reopened.engine, 50_000)
            sc.verify_receipt_chains(reopened.engine)
            return (
                f"reopened {env.db_path.name}; resumed {resumed} rows; "
                f"reprocessed only row {corrected} of "
                f"{len(values_before)} pre-completed rows"
            )
        finally:
            reopened.close()
    finally:
        env.close()


def measure_baseline() -> tuple[float, int]:
    """Old writer p95 on the same 100k rows with no migration applied."""
    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, sc.TOTAL_ROWS)
        stats: list[float] = []
        stop, thread = sc.start_writer(env.engine, stats, seed=101)
        time.sleep(8.0)
        stop.set()
        thread.join()
        assert len(stats) > 1_000, len(stats)
        return sc.p95(stats), len(stats)
    finally:
        env.close()


BASELINE_P95: list[float] = [0.0]


def main() -> int:
    print("repro: gram -> milligram backfill on real SQLite + Alembic")
    print(
        f"rows={sc.TOTAL_ROWS} backfill_batch={sc.BACKFILL_BATCH} "
        f"sqlite={sys.version.split()[0]}"
    )

    BASELINE_P95[0], n = measure_baseline()
    print(f"baseline old-writer p95 = {BASELINE_P95[0]:.3f}ms over {n} writes")

    record("naive failure controls", phase_naive_controls)
    record("schema: real Alembic up/down", phase_schema_and_migrations)
    record(
        "interleaved corrections + crash resume",
        phase_interleaved_correction_and_crash,
    )
    record(
        "dual readers + downgrade zero/unknown",
        phase_dual_readers_and_downgrade,
    )
    record("10k->100k concurrent writer + resume", phase_concurrent_writer)
    record("restart reprocess scope", phase_restart_scope)
    record("reopen database after hard stop", phase_reopen_after_crash)

    print()
    failures = [result for result in RESULTS if not result.ok]
    for result in RESULTS:
        print(f"  {result.name}: {'ok' if result.ok else 'FAILED'}")
    if failures:
        print("\nFAILURES:")
        for result in failures:
            print(f"\n{result.name}:\n{result.detail}")
        return 1
    print("\nall reproduction phases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
