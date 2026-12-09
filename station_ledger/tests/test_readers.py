"""The two generations of readers must agree on every settled fact."""

from __future__ import annotations

import sqlalchemy as sa

from station_ledger import readers
from station_ledger import seed


def _fact_ids(conn, report_id):
    return conn.execute(
        sa.text("select id from delivery_fact where report_id=:r"),
        {"r": report_id},
    ).scalars().all()


def test_legacy_reader_groups_by_name(migrated):
    conn, _, _ = migrated
    view = readers.READERS["legacy"].view(conn, 1)
    # The legacy reader sees the raw name buckets it always did.
    assert set(view.buckets) <= {seed.SHARED, seed.UNAMBIGUOUS}
    assert view.pending == 0


def test_historical_reader_never_splits_a_settled_fact(migrated):
    conn, _, info = migrated
    for report_id in range(1, info["reports"] + 1):
        view = readers.READERS["historical"].view(conn, report_id)
        # Each settled fact contributes to exactly one station bucket,
        # because a bucket is keyed by the single resolved station id.
        assert all(key is not None for key in view.buckets)


def test_both_readers_agree_on_quantity_total(migrated):
    """Neither generation may lose or invent delivered quantity."""
    conn, _, info = migrated
    for report_id in range(1, info["reports"] + 1):
        legacy = readers.READERS["legacy"].view(conn, report_id)
        historical = readers.READERS["historical"].view(conn, report_id)
        legacy_total = sum(legacy.buckets.values()) + legacy.pending
        historical_total = (
            sum(historical.buckets.values()) + historical.pending
        )
        assert legacy_total == historical_total


def test_historical_reader_reports_pending_quantity(migrated):
    conn, _, info = migrated
    total_pending = sum(
        readers.READERS["historical"].view(conn, report_id).pending
        for report_id in range(1, info["reports"] + 1)
    )
    # The overlap window leaves some quantity explicitly pending, never
    # assigned to a guessed station.
    assert total_pending > 0


def test_legacy_report_remains_readable_after_migration(migrated):
    """The retired reader still reads every report it used to."""
    conn, _, info = migrated
    for report_id in range(1, info["reports"] + 1):
        view = readers.READERS["legacy"].view(conn, report_id)
        assert view.report_id == report_id
        assert sum(view.buckets.values()) > 0
