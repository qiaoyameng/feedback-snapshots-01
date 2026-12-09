"""Rollback safety: downgrade, then re-upgrade, must replay what was signed."""

from __future__ import annotations

import sqlalchemy as sa

from station_ledger import corrections
from station_ledger import db
from station_ledger import readers
from station_ledger import seed


def _signed_report_in_window(conn, window):
    start, end = window
    return conn.execute(
        sa.text(
            "select distinct report_id from delivery_fact "
            "where occurred_at >= :a and occurred_at < :b "
            "order by report_id limit 1"
        ),
        {"a": start, "b": end},
    ).scalar_one()


def test_rollback_to_base_is_lossless_for_written_facts(migrated):
    """Downgrading to 0001 keeps the business facts written by both sides."""
    conn, _, info = migrated
    counts_before = conn.execute(
        sa.text("select count(*) from delivery_fact")
    ).scalar_one()
    db.downgrade(conn, "0001_original")
    counts_after = conn.execute(
        sa.text("select count(*) from delivery_fact")
    ).scalar_one()
    assert counts_before == counts_after
    assert info["facts"] == counts_after


def test_signed_selection_replays_exactly_after_reupgrade(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    report_id = _signed_report_in_window(conn, (start, end))

    corrections.issue_selection(conn, report_id)

    issued = {
        r["fact_id"]: r["station_id"]
        for r in conn.execute(
            sa.text(
                "select fact_id, station_id from binding_issue "
                "where report_id=:r"
            ),
            {"r": report_id},
        ).mappings()
    }

    db.downgrade(conn, "0002_history")
    db.upgrade(conn, "head")

    # The freshly rebuilt bindings for signed facts equal the issued choice,
    # byte for byte -- the replay is what makes a round trip reproducible.
    replayed = {
        r["fact_id"]: r["station_id"]
        for r in conn.execute(
            sa.text(
                "select b.fact_id, b.station_id from station_binding b "
                "join delivery_fact f on f.id=b.fact_id "
                "where f.report_id=:r"
            ),
            {"r": report_id},
        ).mappings()
    }
    for fact_id, station_id in issued.items():
        assert replayed[fact_id] == station_id


def test_rollback_to_base_preserves_issued_selection(migrated):
    """Even a rollback to the original schema must not lose what was signed.

    ``binding_issue`` is retained by design; re-upgrading replays it, so the
    signed report reads the same station selection after the round trip.
    """
    conn, _, info = migrated
    start, end = info["handover_window"]
    report_id = _signed_report_in_window(conn, (start, end))
    corrections.issue_selection(conn, report_id)
    view_before = readers.READERS["historical"].view(conn, report_id)

    db.downgrade(conn, "0001_original")
    assert sa.inspect(conn).has_table("binding_issue")

    db.upgrade(conn, "head")
    view_after = readers.READERS["historical"].view(conn, report_id)
    assert view_before.buckets == view_after.buckets
    assert view_before.pending == view_after.pending
    assert view_before.selection_version == view_after.selection_version


def test_multiple_downgrade_upgrade_cycles_are_stable(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    report_id = _signed_report_in_window(conn, (start, end))
    corrections.issue_selection(conn, report_id)

    reference = {
        r["fact_id"]: r["station_id"]
        for r in conn.execute(
            sa.text("select fact_id, station_id from binding_issue")
        ).mappings()
    }

    for _ in range(3):
        db.downgrade(conn, "0002_history")
        db.upgrade(conn, "head")
        current = {
            r["fact_id"]: r["station_id"]
            for r in conn.execute(
                sa.text("select fact_id, station_id from binding_issue")
            ).mappings()
        }
        assert current == reference


def test_issued_selections_table_survives_downgrade(migrated):
    conn, _, info = migrated
    start, end = info["handover_window"]
    report_id = _signed_report_in_window(conn, (start, end))
    corrections.issue_selection(conn, report_id)

    db.downgrade(conn, "0002_history")
    assert sa.inspect(conn).has_table("binding_issue")
    rows = conn.execute(
        sa.text("select count(*) from binding_issue where report_id=:r"),
        {"r": report_id},
    ).scalar_one()
    assert rows > 0


def test_unsigned_selection_is_not_forced_by_replay(migrated):
    """An open report must reflect the latest correction, not a stale issue."""
    conn, _, info = migrated
    start, end = info["handover_window"]
    open_report = _signed_report_in_window(conn, (start, end))

    # issue without signing, then correct, then round-trip.
    corrections.issue_selection(conn, open_report)
    conn.execute(
        sa.text(
            "update delivery_report set signed=0 where id=:r"
        ),
        {"r": open_report},
    )
    conn.commit()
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

    db.downgrade(conn, "0002_history")
    db.upgrade(conn, "head")

    # The open report reads the corrected station, since replay ignores
    # unsigned issues.
    view = readers.READERS["historical"].view(conn, open_report)
    assert 3 in view.buckets
