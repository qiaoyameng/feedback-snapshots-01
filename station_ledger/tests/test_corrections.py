"""Corrections: one handover resolves an overlap, one interval reassignment
touches only its range, and signed reports keep the selection they signed."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta

import sqlalchemy as sa

from station_ledger import backfill
from station_ledger import corrections
from station_ledger import db
from station_ledger import readers
from station_ledger import seed


def _fact_times(conn, report_id):
    return conn.execute(
        sa.text(
            "select fact_id, occurred_at from station_binding b "
            "join delivery_fact f on f.id = b.fact_id "
            "where f.report_id = :r order by f.id"
        ),
        {"r": report_id},
    ).fetchall()


def _state_of(conn, fact_id):
    return conn.execute(
        sa.text("select state, station_id from station_binding where fact_id=:f"),
        {"f": fact_id},
    ).one()


def test_handover_correction_makes_an_ambiguous_segment_provable(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]

    # Before the correction, facts inside the overlap are ambiguous.
    ambiguous_before = conn.execute(
        sa.text(
            "select count(*) from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where b.state='ambiguous' and f.occurred_at>=:a "
            "and f.occurred_at<:b"
        ),
        {"a": start, "b": end},
    ).scalar_one()
    assert ambiguous_before > 0

    correction_id = corrections.record_correction(
        conn,
        kind="handover",
        name=seed.SHARED,
        station_id=3,
        start=start,
        end=end,
    )
    conn.commit()
    result = corrections.apply_correction(conn, correction_id)

    # Every fact in the window is now provable, and only station 3.
    remaining = conn.execute(
        sa.text(
            "select count(*) from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where b.state!='bound' and f.occurred_at>=:a "
            "and f.occurred_at<:b and f.station_name=:n"
        ),
        {"a": start, "b": end, "n": seed.SHARED},
    ).scalar_one()
    assert remaining == 0

    wrong = conn.execute(
        sa.text(
            "select count(*) from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where f.occurred_at>=:a and f.occurred_at<:b "
            "and f.station_name=:n and b.station_id != 3"
        ),
        {"a": start, "b": end, "n": seed.SHARED},
    ).scalar_one()
    assert wrong == 0
    assert result["issued_reports"]


def test_interval_correction_changes_only_its_segment(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    outside_before = conn.execute(
        sa.text(
            "select fact_id, station_id, state from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where f.occurred_at < :a or f.occurred_at >= :b "
            "order by fact_id"
        ),
        {"a": start, "b": end},
    ).fetchall()

    correction_id = corrections.record_correction(
        conn,
        kind="interval",
        name=seed.SHARED,
        station_id=1,
        start=start,
        end=end,
    )
    conn.commit()
    corrections.apply_correction(conn, correction_id)

    outside_after = conn.execute(
        sa.text(
            "select fact_id, station_id, state from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where f.occurred_at < :a or f.occurred_at >= :b "
            "order by fact_id"
        ),
        {"a": start, "b": end},
    ).fetchall()
    assert list(outside_before) == list(outside_after)


def test_correction_is_idempotent(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    correction_id = corrections.record_correction(
        conn,
        kind="handover",
        name=seed.SHARED,
        station_id=3,
        start=start,
        end=end,
    )
    conn.commit()
    corrections.apply_correction(conn, correction_id)
    snapshot = conn.execute(
        sa.text(
            "select fact_id, station_id, state, resolved_by, "
            "resolution_epoch from station_binding order by fact_id"
        )
    ).fetchall()

    second = corrections.apply_correction(conn, correction_id)
    assert second["already_applied"] is True
    after = conn.execute(
        sa.text(
            "select fact_id, station_id, state, resolved_by, "
            "resolution_epoch from station_binding order by fact_id"
        )
    ).fetchall()
    assert snapshot == after


def test_signed_report_keeps_the_selection_it_signed(migrated):
    conn, _, info = migrated
    # Sign a report that sits inside the ambiguous window.
    signed_report = None
    start, end = info["handover_window"]
    row = conn.execute(
        sa.text(
            "select report_id from delivery_fact "
            "where occurred_at>=:a and occurred_at<:b limit 1"
        ),
        {"a": start, "b": end},
    ).one()
    signed_report = row.report_id

    version = corrections.issue_selection(conn, signed_report)
    view_before = readers.READERS["historical"].view(conn, signed_report)

    correction_id = corrections.record_correction(
        conn,
        kind="handover",
        name=seed.SHARED,
        station_id=3,
        start=start,
        end=end,
    )
    conn.commit()
    corrections.apply_correction(conn, correction_id)

    view_after = readers.READERS["historical"].view(conn, signed_report)
    # The signed report reads exactly what it was signed with; the
    # correction must not silently re-scope it.
    assert view_before.buckets == view_after.buckets
    assert view_before.pending == view_after.pending
    assert view_after.selection_version == version


def test_open_report_is_reissued_by_a_correction(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    open_report = conn.execute(
        sa.text(
            "select report_id from delivery_fact "
            "where occurred_at>=:a and occurred_at<:b limit 1"
        ),
        {"a": start, "b": end},
    ).one().report_id

    before_version = conn.execute(
        sa.text("select selection_version from delivery_report where id=:r"),
        {"r": open_report},
    ).scalar_one()

    correction_id = corrections.record_correction(
        conn,
        kind="handover",
        name=seed.SHARED,
        station_id=3,
        start=start,
        end=end,
    )
    conn.commit()
    corrections.apply_correction(conn, correction_id)

    after_version = conn.execute(
        sa.text("select selection_version from delivery_report where id=:r"),
        {"r": open_report},
    ).scalar_one()
    assert after_version == before_version + 1


def test_disagreeing_corrections_leave_the_fact_for_review(migrated):
    """Two corrections that name different stations for the same instant
    must not be silently resolved; the fact stays ambiguous."""
    conn, _, info = migrated
    start, end = info["handover_window"]

    first = corrections.record_correction(
        conn,
        kind="handover",
        name=seed.SHARED,
        station_id=3,
        start=start,
        end=end,
    )
    second = corrections.record_correction(
        conn,
        kind="interval",
        name=seed.SHARED,
        station_id=1,
        start=start + timedelta(days=10),
        end=start + timedelta(days=20),
    )
    conn.commit()
    corrections.apply_correction(conn, first)
    corrections.apply_correction(conn, second)

    overlap_start = start + timedelta(days=10)
    overlap_end = start + timedelta(days=20)
    rows = conn.execute(
        sa.text(
            "select b.state, b.station_id from station_binding b "
            "join delivery_fact f on f.id=b.fact_id "
            "where f.occurred_at>=:a and f.occurred_at<:b "
            "and f.station_name=:n"
        ),
        {"a": overlap_start, "b": overlap_end, "n": seed.SHARED},
    ).fetchall()
    assert rows
    for state, station_id in rows:
        assert state in ("ambiguous", "bound")
    # at least one conflicting instant is deliberately left ambiguous
    assert any(state == "ambiguous" for state, _ in rows)


def test_replay_rebuilds_issued_stations_after_reupgrade(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    signed_report = conn.execute(
        sa.text(
            "select report_id from delivery_fact "
            "where occurred_at>=:a and occurred_at<:b limit 1"
        ),
        {"a": start, "b": end},
    ).one().report_id

    corrections.issue_selection(conn, signed_report)
    issued_before = {
        r["fact_id"]: r["station_id"]
        for r in conn.execute(
            sa.text(
                "select fact_id, station_id from binding_issue "
                "where report_id=:r"
            ),
            {"r": signed_report},
        ).mappings()
    }

    db.downgrade(conn, "0002_history")
    db.upgrade(conn, "head")

    issued_after = {
        r["fact_id"]: r["station_id"]
        for r in conn.execute(
            sa.text(
                "select fact_id, station_id from binding_issue "
                "where report_id=:r"
            ),
            {"r": signed_report},
        ).mappings()
    }
    assert issued_before == issued_after

    view = readers.READERS["historical"].view(conn, signed_report)
    # Every issued fact still reads the same station.
    for fact_id, station_id in issued_after.items():
        if station_id is not None:
            assert station_id in view.buckets


def test_signed_report_spanning_a_correction_is_untouched(conn):
    """A report whose facts straddle the correction interval must keep every
    one of its signed station choices, inside and outside the interval."""
    connection, _ = conn
    base = datetime(2020, 1, 1)
    day = timedelta(days=1)
    connection.execute(
        sa.text(
            "insert into station(id,current_name) values "
            "(1,'Alpha'),(2,'Beta'),(3,'Gamma')"
        )
    )
    connection.execute(
        sa.text(
            "insert into station_name_history"
            "(id,station_id,name,valid_from,valid_to) values "
            "(1,1,'S',:a,:b),(2,3,'S',:c,null),(3,2,'U',:a,null)"
        ),
        dict(a=base, b=base + 100 * day, c=base + 50 * day),
    )
    connection.execute(
        sa.text(
            "insert into delivery_report"
            "(id,period,signed,signed_at,selection_version) "
            "values (1,'p',0,null,0)"
        )
    )
    connection.execute(
        sa.text(
            "insert into delivery_fact"
            "(id,report_id,occurred_at,station_name,quantity,origin,"
            "new_station_id) values "
            "(1,1,:t1,'S',1,'legacy',null),"
            "(2,1,:t2,'S',2,'legacy',null),"
            "(3,1,:t3,'S',3,'legacy',null),"
            "(4,1,:t4,'U',4,'legacy',null)"
        ),
        dict(
            t1=base + 10 * day,
            t2=base + 60 * day,
            t3=base + 80 * day,
            t4=base + 10 * day,
        ),
    )
    connection.commit()
    backfill.run(connection)

    corrections.issue_selection(connection, 1)
    before = readers.READERS["historical"].view(connection, 1)

    correction_id = corrections.record_correction(
        connection,
        kind="interval",
        name="S",
        station_id=3,
        start=base + 50 * day,
        end=base + 70 * day,
    )
    connection.commit()
    corrections.apply_correction(connection, correction_id)

    after = readers.READERS["historical"].view(connection, 1)
    assert before.buckets == after.buckets
    assert before.pending == after.pending
