"""Real Alembic revisions: ordering, resumability, idempotency, determinism."""

from __future__ import annotations

import sqlalchemy as sa

from station_ledger import backfill
from station_ledger import db
from station_ledger.constants import RUN_COMPLETE
from station_ledger.constants import RUN_INTERRUPTED
from station_ledger.invariants import contradictions
from station_ledger.invariants import settled_fact_stations
from station_ledger.invariants import snapshot
from station_ledger.tables import backfill_run


def _binding_state(conn):
    return tuple(
        conn.execute(
            sa.text(
                "select fact_id, station_id, state, resolved_by, "
                "evidence_count from station_binding order by fact_id"
            )
        ).fetchall()
    )


def _reset_bindings(conn):
    conn.execute(sa.text("delete from station_binding"))
    conn.execute(sa.text("delete from backfill_run"))
    conn.commit()


def test_migrations_are_ordered_and_reach_head(migrated):
    conn, _, _ = migrated
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(db.alembic_config(conn))
    revision = script.get_revision("0005_replay")
    seen = []
    while revision is not None:
        seen.append(revision.revision)
        revision = (
            script.get_revision(revision.down_revision)
            if revision.down_revision
            else None
        )
    assert seen == [
        "0005_replay",
        "0004_corrections",
        "0003_backfill",
        "0002_history",
        "0001_original",
    ]


def test_backfill_binds_only_provable_facts(migrated):
    conn, _, info = migrated
    states = dict(
        conn.execute(
            sa.text(
                "select state, count(*) from station_binding group by state"
            )
        ).fetchall()
    )
    # every fact has exactly one binding row
    assert sum(states.values()) == info["facts"]
    # the ambiguous window leaves real facts pending, never guessed
    assert states.get("ambiguous", 0) > 0
    # and nothing bound is unjustified
    assert contradictions(conn) == []


def test_backfill_is_deterministic_across_runs(migrated):
    conn, _, _ = migrated
    first = _binding_state(conn)

    _reset_bindings(conn)
    backfill.run(conn, batch_size=7)
    second = _binding_state(conn)
    assert first == second


def test_backfill_is_idempotent_on_write(migrated):
    conn, _, _ = migrated
    before = _binding_state(conn)
    backfill.run(conn, batch_size=7)
    after = _binding_state(conn)
    assert before == after


def test_interrupted_backfill_resumes_to_the_same_result(migrated):
    conn, _, _ = migrated
    baseline = _binding_state(conn)

    _reset_bindings(conn)
    run_id, stats = backfill.run(conn, batch_size=5, interrupt_after=17)
    assert stats.interrupted is True
    journal = conn.execute(
        sa.select(backfill_run).where(backfill_run.c.id == run_id)
    ).mappings().one()
    assert journal["status"] == RUN_INTERRUPTED
    assert journal["last_fact_id"] == 17

    backfill.resume_run(conn, run_id, batch_size=5)
    assert _binding_state(conn) == baseline

    final = conn.execute(
        sa.select(backfill_run).where(backfill_run.c.id == run_id)
    ).mappings().one()
    assert final["status"] == RUN_COMPLETE
    assert final["processed"] == len(baseline)


def test_settled_records_never_read_two_stations_across_an_interrupt(migrated):
    conn, _, _ = migrated
    _reset_bindings(conn)

    run_id, _ = backfill.run(conn, batch_size=5, interrupt_after=11)
    before = settled_fact_stations(conn)
    assert contradictions(conn) == []

    backfill.resume_run(conn, run_id, batch_size=5)
    after = settled_fact_stations(conn)

    for fact_id, station_id in before.items():
        assert after[fact_id] == station_id
    assert contradictions(conn) == []


def test_downgrade_then_upgrade_keeps_bindings_identical(migrated):
    conn, _, _ = migrated
    before = snapshot(conn)
    db.downgrade(conn, "0002_history")
    db.upgrade(conn, "head")
    after = snapshot(conn)
    assert before["bindings"] == after["bindings"]


def test_fact_ids_are_never_duplicated(migrated):
    conn, _, _ = migrated
    duplicates = conn.execute(
        sa.text(
            "select fact_id, count(*) from station_binding "
            "group by fact_id having count(*) > 1"
        )
    ).fetchall()
    assert duplicates == []


def test_no_fact_is_bound_without_evidence(migrated):
    conn, _, _ = migrated
    from station_ledger.invariants import current_name_never_used

    # Every bound fact is backed by dated evidence, never by the current
    # station name.
    assert current_name_never_used(conn) == []
