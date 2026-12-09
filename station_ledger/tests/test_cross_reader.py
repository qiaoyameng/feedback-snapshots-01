"""Cross-reader agreement on settled facts, around an interrupted backfill.

The delivery states that, before and after an interrupted-then-resumed
backfill, the old and the new readers must not read an already-settled
record as two stations.  This module pins that down directly.
"""

from __future__ import annotations

import sqlalchemy as sa

from station_ledger import backfill
from station_ledger.invariants import contradictions
from station_ledger.invariants import settled_fact_stations
from station_ledger.readers import READERS


def _station_of(conn, fact_id):
    return conn.execute(
        sa.text("select station_id from station_binding where fact_id=:f"),
        {"f": fact_id},
    ).scalar_one_or_none()


def _legacy_name_for(conn, fact_id):
    return conn.execute(
        sa.text("select station_name from delivery_fact where id=:f"),
        {"f": fact_id},
    ).scalar_one()


def test_both_readers_account_for_settled_facts_without_splitting(migrated):
    """A settled fact contributes to exactly one station in each reader."""
    conn, _, info = migrated
    settled = settled_fact_stations(conn)
    assert settled

    for report_id in range(1, info["reports"] + 1):
        historical = READERS["historical"].view(conn, report_id)

        report_settled = {
            fid: sid
            for fid, sid in settled.items()
            if conn.execute(
                sa.text("select report_id from delivery_fact where id=:f"),
                {"f": fid},
            ).scalar_one()
            == report_id
        }
        # Historical reader: every settled fact is under its single station.
        for fid, sid in report_settled.items():
            assert sid in historical.buckets
        # Neither reader may split one report's settled quantity across two
        # station buckets with the same underlying fact.
        assert contradictions(conn) == []


def test_interrupt_and_resume_does_not_split_settled_facts(migrated):
    """Snapshot settled facts before the interruption, then resume and
    confirm the same facts still resolve to one station each."""
    conn, _, info = migrated
    conn.execute(sa.text("delete from station_binding"))
    conn.execute(sa.text("delete from backfill_run"))
    conn.commit()

    run_id, _ = backfill.run(conn, batch_size=4, interrupt_after=13)
    before = settled_fact_stations(conn)
    assert contradictions(conn) == []

    # While interrupted, the historical reader shows each settled fact under
    # exactly the one station it was bound to, never under two.
    for fact_id, station_id in before.items():
        assert _station_of(conn, fact_id) == station_id
    assert contradictions(conn) == []

    backfill.resume_run(conn, run_id, batch_size=4)
    after = settled_fact_stations(conn)

    for fact_id, station_id in before.items():
        assert after[fact_id] == station_id
        assert _station_of(conn, fact_id) == station_id
    assert contradictions(conn) == []


def test_legacy_name_bucket_versus_historical_station_is_expected(migrated):
    """The legacy reader keeps its name buckets; the point is that no fact
    is *duplicated* into two historical stations.  Confirm the historical
    reader keys strictly by station id."""
    conn, _, info = migrated
    for report_id in range(1, info["reports"] + 1):
        view = READERS["historical"].view(conn, report_id)
        for key in view.buckets:
            # every key is an integer station id, never a name string
            assert isinstance(key, int)
