"""Read-volume proof and parallel-writer safety."""

from __future__ import annotations

import threading
from datetime import timedelta

import sqlalchemy as sa

from station_ledger import backfill
from station_ledger import db
from station_ledger import readvolume
from station_ledger import seed
from station_ledger import writers
from station_ledger.constants import BOUND
from station_ledger.invariants import contradictions


def test_incremental_segment_reads_under_a_tenth_of_a_rebuild():
    """The requirement, measured on 200k facts."""
    result = readvolume.measure(facts=200_000, reports=1_000)
    assert result.rebuild_rows >= 200_000
    assert result.ratio < 0.10, result.as_dict()
    assert result.as_dict()["under_ten_percent"] is True


def test_segment_scan_uses_the_occurred_at_index(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    plan = conn.execute(
        sa.text(
            "explain query plan select id from delivery_fact "
            "where occurred_at >= :a and occurred_at < :b "
            "order by occurred_at, id limit 10"
        ),
        {"a": start, "b": end},
    ).fetchall()
    plan_text = " ".join(str(row) for row in plan)
    assert "ix_delivery_fact_occurred_at" in plan_text


def test_new_writer_fact_binds_to_its_own_station(migrated):
    conn, _, info = migrated
    fact_id = writers.new_write(
        conn,
        report_id=1,
        occurred_at=info["handover_window"][0] + timedelta(days=1),
        station_name=seed.SHARED,
        station_id=3,
        quantity=5,
    )
    conn.commit()
    backfill.run(conn, batch_size=10)
    row = conn.execute(
        sa.text("select station_id, state, resolved_by from station_binding where fact_id=:f"),
        {"f": fact_id},
    ).one()
    assert row.station_id == 3
    assert row.state == BOUND
    assert row.resolved_by == "source"


def test_legacy_writer_fact_is_resolved_from_history(migrated):
    conn, _, info = migrated
    start, _ = info["shared_window"]
    fact_id = writers.legacy_write(
        conn,
        report_id=1,
        occurred_at=start + timedelta(days=10),
        station_name=seed.SHARED,
        quantity=2,
    )
    conn.commit()
    backfill.run(conn, batch_size=10)
    row = conn.execute(
        sa.text("select station_id, resolved_by from station_binding where fact_id=:f"),
        {"f": fact_id},
    ).one()
    assert row.resolved_by == "backfill"
    assert row.station_id == 1


def test_new_writer_never_uses_the_current_name(migrated):
    """A new-writer fact with a known station but an ambiguous name keeps
    the new writer's station, not the current holder of the name."""
    conn, _, info = migrated
    fact_id = writers.new_write(
        conn,
        report_id=2,
        occurred_at=info["handover_window"][0] + timedelta(days=2),
        station_name=seed.SHARED,
        station_id=3,
        quantity=3,
    )
    conn.commit()
    backfill.run(conn, batch_size=10)
    station_id = conn.execute(
        sa.text("select station_id from station_binding where fact_id=:f"),
        {"f": fact_id},
    ).scalar_one()
    assert station_id == 3
    assert contradictions(conn) == []


def test_parallel_writers_do_not_produce_two_stations_for_a_fact(tmp_path):
    """Run both write sides concurrently, then resolve and check the
    invariant.  Facts written while the backfill runs are either untouched
    by the current batch or bound once; never twice."""
    import pathlib

    db_file = pathlib.Path(tmp_path) / "parallel.db"
    engine = sa.create_engine(f"sqlite:///{db_file}")
    with engine.connect() as conn:
        db.upgrade(conn, "0002_history")
        info = seed.seed(conn, reports=8)

        stop = threading.Event()
        errors = []

        def new_writer():
            try:
                with engine.connect() as writer_conn:
                    for offset in range(500):
                        writers.new_write(
                            writer_conn,
                            report_id=1,
                            occurred_at=info["shared_window"][0]
                            + timedelta(days=offset % 400),
                            station_name=seed.SHARED,
                            station_id=3,
                            quantity=1,
                        )
                        writer_conn.commit()
                    stop.set()
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(exc)

        thread = threading.Thread(target=new_writer)
        thread.start()
        try:
            db.upgrade(conn, "head")
        finally:
            thread.join()

        assert errors == []
        assert contradictions(conn) == []

        # Settle any facts the migrating batch did not reach, then check
        # again: no fact ever resolves to two stations, before or after.
        from station_ledger import backfill

        backfill.run(conn, batch_size=200)
        assert contradictions(conn) == []

        # every new-writer fact carries the station it was written with
        new_facts = conn.execute(
            sa.text(
                "select count(*) from delivery_fact "
                "where origin='new' and new_station_id=3"
            )
        ).scalar_one()
        bound_new = conn.execute(
            sa.text(
                "select count(*) from station_binding b "
                "join delivery_fact f on f.id=b.fact_id "
                "where f.origin='new' and f.new_station_id=3 "
                "and b.station_id=3 and b.state='bound'"
            )
        ).scalar_one()
        assert bound_new == new_facts
