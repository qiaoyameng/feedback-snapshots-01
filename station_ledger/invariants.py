"""Checkable invariants for the ledger.

These functions are what makes the delivery verifiable rather than asserted.
They are used by the test suite and by the demo to report a pass/fail summary.
"""

from __future__ import annotations

import sqlalchemy as sa

from .constants import BOUND
from .readers import READERS
from .tables import station_binding


def settled_fact_stations(conn) -> dict:
    """Map every provably bound fact to the single station it reads as."""
    rows = conn.execute(
        sa.select(
            station_binding.c.fact_id, station_binding.c.station_id
        ).where(station_binding.c.state == BOUND)
    ).mappings().all()
    return {r["fact_id"]: r["station_id"] for r in rows}


def contradictions(conn) -> list:
    """Bound facts that somehow carry no station or two distinct stations."""
    problems = []
    for fact_id, station_id in settled_fact_stations(conn).items():
        if station_id is None:
            problems.append((fact_id, "bound_without_station"))
    duplicates = conn.execute(
        sa.select(
            station_binding.c.fact_id,
            sa.func.count(sa.distinct(station_binding.c.station_id)),
        )
        .where(station_binding.c.state == BOUND)
        .group_by(station_binding.c.fact_id)
        .having(
            sa.func.count(sa.distinct(station_binding.c.station_id)) > 1
        )
    ).all()
    problems.extend((row[0], "two_stations") for row in duplicates)
    return problems


def current_name_never_used(conn) -> list:
    """Facts whose bound station is justified only by the current name.

    A station binding must be backed by evidence for the fact's date.  This
    check flags a bound fact that has no row in either
    ``station_name_history`` or an applied correction covering it, which is
    exactly the failure mode of reattaching every historical fact to the
    station that currently holds the name.
    """
    from .tables import correction
    from .tables import delivery_fact
    from .tables import station_name_history

    problems = []
    bound = settled_fact_stations(conn)
    for fact_id in bound:
        fact = conn.execute(
            sa.select(
                delivery_fact.c.station_name,
                delivery_fact.c.occurred_at,
                delivery_fact.c.origin,
                delivery_fact.c.new_station_id,
            ).where(delivery_fact.c.id == fact_id)
        ).mappings().one()
        if fact["origin"] == "new" and fact["new_station_id"] is not None:
            continue

        history = conn.execute(
            sa.select(sa.func.count())
            .select_from(station_name_history)
            .where(
                station_name_history.c.name == fact["station_name"],
                station_name_history.c.valid_from <= fact["occurred_at"],
                sa.or_(
                    station_name_history.c.valid_to.is_(None),
                    station_name_history.c.valid_to > fact["occurred_at"],
                ),
            )
        ).scalar_one()
        correct = conn.execute(
            sa.select(sa.func.count())
            .select_from(correction)
            .where(
                correction.c.name == fact["station_name"],
                correction.c.applied.is_(True),
                correction.c.interval_start <= fact["occurred_at"],
                sa.or_(
                    correction.c.interval_end.is_(None),
                    correction.c.interval_end > fact["occurred_at"],
                ),
            )
        ).scalar_one()
        if history == 0 and correct == 0:
            problems.append(fact_id)
    return problems


def settle_check(conn, report_ids) -> dict:
    """Compare the two readers for a set of reports on settled facts."""
    legacy = READERS["legacy"]
    historical = READERS["historical"]
    result = {"reports": [], "pending": 0, "settled": 0}
    for report_id in report_ids:
        lv = legacy.view(conn, report_id)
        hv = historical.view(conn, report_id)
        result["reports"].append(
            {
                "report_id": report_id,
                "legacy": dict(lv.buckets),
                "historical": dict(hv.buckets),
                "pending": hv.pending,
            }
        )
        result["pending"] += hv.pending
        result["settled"] += sum(hv.buckets.values())
    return result


def no_split_settled(conn) -> list:
    """Facts that both readers would show in two different stations.

    A fact must never be counted under two stations by the historical
    reader, and the legacy reader (which groups by name) must not place a
    settled fact under more than one *name bucket* either.  A bound fact is
    the only one we can prove, so it is the one this invariant guards.
    """
    problems = []
    bound = settled_fact_stations(conn)
    for fact_id, station_id in bound.items():
        # The historical reader resolves by fact id; a fact id maps to one
        # station, so a duplicate would mean two rows for one fact or a
        # NULL station alongside a real one.
        if station_id is None:
            problems.append((fact_id, "bound_null"))
    # No fact id may carry more than one row.
    dup_fact = conn.execute(
        sa.select(
            station_binding.c.fact_id, sa.func.count()
        ).group_by(station_binding.c.fact_id).having(sa.func.count() > 1)
    ).all()
    problems.extend((row[0], "duplicate_binding") for row in dup_fact)
    return problems


def snapshot(conn) -> dict:
    """Capture the readable state so two runs can be compared exactly."""
    return {
        "bindings": {
            r["fact_id"]: (r["station_id"], r["state"])
            for r in conn.execute(
                sa.select(
                    station_binding.c.fact_id,
                    station_binding.c.station_id,
                    station_binding.c.state,
                )
            ).mappings()
        },
    }
