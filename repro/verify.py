"""Framework-free self-check for the reproduction.

Run with ``.venv/bin/python -m repro.verify``.  It is a compact version of
the driver phases and needs no test runner.
"""

from __future__ import annotations

from repro import scenario as sc


def main() -> int:
    failures = 0
    print("self-check: schema, crash resume, zero/unknown, receipts")

    env = sc.MigrationEnvironment()
    try:
        sc.bootstrap_legacy(env, rows=20_000)
        env.upgrade("0002_add_mg")
        env.upgrade("0003_backfill")

        first = sc.backfill(env.engine, rows_budget=8_000)
        assert first > 0
        last_pk, done = sc.checkpoint(env.engine)
        assert last_pk > 0 and done == 0

        rows = sc.read_rows(env.engine, 1, 20_000)
        zero = next(r for r in rows if r.is_real_zero)
        unknown = next(r for r in rows if r.is_unknown)
        sc.write_grams(env.engine, zero.row_id, 5)
        sc.write_grams(env.engine, unknown.row_id, None)
        assert sc.read_value(sc.fetch_row(env.engine, zero.row_id)) == 5_000
        assert sc.read_value(sc.fetch_row(env.engine, unknown.row_id)) is None

        second = sc.backfill(env.engine)
        assert second > 0
        assert sc.checkpoint(env.engine) == (20_000, 1)
        sc.verify_state(env.engine, 20_000)
        chains = sc.verify_receipt_chains(env.engine)
        print(
            f"  backfill {first}+{second} rows, {chains} receipt chains, "
            f"{len(rows)} rows verified"
        )

        # repeat is a no-op
        counts = sc.receipt_counts(env.engine)
        assert sc.backfill(env.engine) == 0
        assert sc.receipt_counts(env.engine) == counts
        print("  repeat backfill touched 0 rows")

        env.downgrade("0001_legacy")
        assert env.current() == "0001_legacy"
        zero_grams = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=zero.row_id,
        )[0][0]
        unknown_grams = sc.query(
            env.engine,
            "SELECT amount_grams FROM weights WHERE id = :id",
            id=unknown.row_id,
        )[0][0]
        assert zero_grams == 5, zero_grams
        assert unknown_grams is None, unknown_grams
        print("  downgrade preserved real value and unknown as NULL")
    except Exception as exc:  # noqa: BLE001 - self-check reports, not raises
        failures += 1
        print(f"  FAILED: {exc!r}")
    finally:
        env.close()

    if failures:
        print("self-check failed")
        return 1
    print("self-check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
