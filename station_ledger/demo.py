"""End-to-end demonstration and verification report.

Run it with::

    python -m station_ledger.demo

It builds a small ledger, runs the real migrations, applies a handover
correction and an interval correction, signs a report, interrupts and
resumes a backfill, rolls back and replays, and finally measures the
read-volume ratio on 200,000 facts.  Every line is a check that either
passes or fails; a non-zero exit means the delivery is not sound.
"""

from __future__ import annotations

import sys
from datetime import timedelta

import sqlalchemy as sa

from . import backfill
from . import corrections
from . import db
from . import invariants
from . import readers
from . import readvolume
from . import seed


def _line(ok: bool, text: str) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {text}")
    return ok


def run() -> int:
    failures = 0
    with db.connect() as (conn, meter):
        print("1. build history and run the real migrations")
        db.upgrade(conn, "0002_history")
        info = seed.seed(conn, reports=24, facts_per_report=10)
        start, end = info["handover_window"]

        db.upgrade(conn, "head")
        failures += not _line(
            db.current(conn) == "0005_replay",
            "migrated to head",
        )
        failures += not _line(
            invariants.contradictions(conn) == [],
            "no bound fact carries two stations",
        )
        failures += not _line(
            invariants.current_name_never_used(conn) == [],
            "no fact was bound by the current station name alone",
        )

        ambiguous = conn.execute(
            sa.text(
                "select count(*) from station_binding b "
                "join delivery_fact f on f.id=b.fact_id "
                "where b.state='ambiguous' and f.occurred_at>=:a "
                "and f.occurred_at<:b"
            ),
            {"a": start, "b": end},
        ).scalar_one()
        failures += not _line(
            ambiguous > 0,
            "the overlapping name window stays unresolved before the handover",
        )

        print("2. sign a report, then apply the handover correction")
        report_id = conn.execute(
            sa.text(
                "select report_id from delivery_fact "
                "where occurred_at>=:a and occurred_at<:b limit 1"
            ),
            {"a": start, "b": end},
        ).scalar_one()
        corrections.issue_selection(conn, report_id)
        signed_view = readers.READERS["historical"].view(conn, report_id)

        handover = corrections.record_correction(
            conn,
            kind="handover",
            name=seed.SHARED,
            station_id=3,
            start=start,
            end=end,
        )
        conn.commit()
        result = corrections.apply_correction(conn, handover)
        failures += not _line(
            result["changed_facts"],
            "the handover correction changed previously ambiguous facts",
        )
        after_handover = readers.READERS["historical"].view(conn, report_id)
        failures += not _line(
            signed_view.buckets == after_handover.buckets,
            "the signed report kept the selection it signed",
        )
        failures += not _line(
            invariants.contradictions(conn) == [],
            "still no bound fact carries two stations",
        )

        print("3. apply a segment-only interval correction")
        # A bounded reassignment that contradicts the name history but is
        # backed by an applied correction, so it is provable.
        interval_start = info["shared_window"][0] + timedelta(days=30)
        interval = corrections.record_correction(
            conn,
            kind="interval",
            name=seed.SHARED,
            station_id=3,
            start=interval_start,
            end=interval_start + timedelta(days=30),
        )
        conn.commit()
        result = corrections.apply_correction(conn, interval)
        failures += not _line(
            result["changed_facts"],
            "the interval correction changed facts in its range",
        )

        print("4. interrupt and resume a backfill")
        conn.execute(sa.text("delete from station_binding"))
        conn.execute(sa.text("delete from backfill_run"))
        conn.commit()
        run_id, stats = backfill.run(
            conn, batch_size=5, interrupt_after=25
        )
        failures += not _line(stats.interrupted, "the run was interrupted")
        settled_before = invariants.settled_fact_stations(conn)
        backfill.resume_run(conn, run_id, batch_size=5)
        settled_after = invariants.settled_fact_stations(conn)
        stable = all(
            settled_after.get(fid) == sid
            for fid, sid in settled_before.items()
        )
        failures += not _line(
            stable, "settled facts read the same station after resuming"
        )
        failures += not _line(
            invariants.contradictions(conn) == [],
            "no fact carries two stations after resume",
        )

        print("5. roll back and replay the signed selection")
        db.downgrade(conn, "0002_history")
        db.upgrade(conn, "head")
        failures += not _line(
            invariants.contradictions(conn) == [],
            "the rollback/replay cycle left no contradictory binding",
        )
        replayed = readers.READERS["historical"].view(conn, report_id)
        failures += not _line(
            replayed.buckets == signed_view.buckets,
            "the signed report reproduces its selection after replay",
        )

        print("6. legacy reader still reads every report")
        ok = True
        for rid in range(1, info["reports"] + 1):
            legacy = readers.READERS["legacy"].view(conn, rid)
            historical = readers.READERS["historical"].view(conn, rid)
            if sum(legacy.buckets.values()) != (
                sum(historical.buckets.values()) + historical.pending
            ):
                ok = False
                break
        failures += not _line(ok, "both readers account for the same quantity")

    print("7. measure read volume on 200,000 facts")
    result = readvolume.measure(facts=200_000, reports=1_000)
    print(
        f"  rebuild reads {result.rebuild_rows:,} rows; "
        f"one-segment correction reads {result.segment_rows:,} "
        f"({result.ratio:.1%})"
    )
    failures += not _line(
        result.ratio < 0.10,
        "one-segment correction reads under a tenth of a full rebuild",
    )

    print()
    if failures:
        print(f"{failures} check(s) FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(run())
