"""Applying corrections, issuing a selection, and replaying it on rollback.

A correction arrives after the first backfill.  It tightens evidence for one
name over one interval.  Applying it:

1. backfills only that interval (bounded reads), rewriting bindings the new
   evidence now settles differently and leaving everything else alone;
2. re-issues the station selection of every *open* (unsigned) report that
   owns an affected fact, bumping its selection version;
3. leaves signed reports untouched -- their issued selection is the record
   of what was signed.

Corrections are idempotent: an already-applied correction is a no-op, so a
downgrade followed by an upgrade does not re-issue anything.

Replay is the inverse of a downgrade: ``binding_issue`` survives the
downgrade, and ``replay_issued`` rebuilds bindings from it without ever
consulting the current station name.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa

from .backfill import backfill_segment
from .constants import BOUND
from .constants import NO_EVIDENCE
from .constants import ORIGIN_LEGACY
from .constants import RESOLVED_BY_REPLAY
from .tables import binding_issue
from .tables import correction
from .tables import delivery_fact
from .tables import delivery_report
from .tables import station_binding


def record_correction(
    conn,
    *,
    kind: str,
    name: str,
    station_id: int,
    start: datetime,
    end: datetime | None,
    now: datetime | None = None,
) -> int:
    now = now or datetime.utcnow()
    return conn.execute(
        correction.insert().values(
            kind=kind,
            name=name,
            station_id=station_id,
            interval_start=start,
            interval_end=end,
            created_at=now,
            applied=False,
        )
    ).inserted_primary_key[0]


def _facts_in_interval(conn, name, start, end):
    q = sa.select(
        delivery_fact.c.id,
        delivery_fact.c.report_id,
        delivery_fact.c.occurred_at,
    ).where(
        delivery_fact.c.station_name == name,
        delivery_fact.c.origin == ORIGIN_LEGACY,
        delivery_fact.c.occurred_at >= start,
    )
    if end is not None:
        q = q.where(delivery_fact.c.occurred_at < end)
    return conn.execute(q).mappings().all()


def _bindings_for_facts(conn, fact_ids):
    if not fact_ids:
        return {}
    rows = conn.execute(
        sa.select(
            station_binding.c.fact_id, station_binding.c.station_id
        ).where(station_binding.c.fact_id.in_(fact_ids))
    ).mappings().all()
    return {r["fact_id"]: r["station_id"] for r in rows}


def apply_correction(
    conn,
    correction_id: int,
    *,
    now: datetime | None = None,
    interrupt_after: int | None = None,
) -> dict:
    """Apply one recorded correction and re-issue open reports."""
    now = now or datetime.utcnow()
    row = conn.execute(
        sa.select(correction).where(correction.c.id == correction_id)
    ).mappings().one()

    if row["applied"]:
        return {
            "correction_id": correction_id,
            "already_applied": True,
            "changed_facts": [],
            "issued_reports": [],
        }

    start = row["interval_start"]
    end = row["interval_end"]

    # Mark the correction applied first: the resolver only trusts applied
    # corrections, and this one is now part of the evidence set.
    conn.execute(
        sa.update(correction)
        .where(correction.c.id == correction_id)
        .values(applied=True)
    )
    conn.commit()

    affected = _facts_in_interval(conn, row["name"], start, end)
    fact_ids = [f["id"] for f in affected]
    before = _bindings_for_facts(conn, fact_ids)

    _, stats = backfill_segment(
        conn,
        start=start,
        end=end,
        interrupt_after=interrupt_after,
    )

    after = _bindings_for_facts(conn, fact_ids)
    changed = [
        fact_id for fact_id in fact_ids if before.get(fact_id) != after.get(fact_id)
    ]

    reports = sorted({f["report_id"] for f in affected})
    issued = _issue_open_reports(conn, reports, now)
    conn.commit()
    return {
        "correction_id": correction_id,
        "already_applied": False,
        "stats": stats,
        "changed_facts": changed,
        "issued_reports": issued,
    }


def _issue_open_reports(conn, report_ids, now: datetime) -> list:
    """Re-issue the station selection of open (unsigned) reports only.

    Every fact of the report is issued from its current binding, so facts
    outside the corrected segment keep the station they already had.
    """
    issued = []
    for report_id in report_ids:
        report = conn.execute(
            sa.select(delivery_report).where(
                delivery_report.c.id == report_id
            )
        ).mappings().one()
        if report["signed"]:
            continue
        version = report["selection_version"] + 1
        facts = conn.execute(
            sa.select(delivery_fact.c.id).where(
                delivery_fact.c.report_id == report_id
            )
        ).scalars().all()
        bindings = _bindings_for_facts(conn, list(facts))
        for fact_id in facts:
            conn.execute(
                binding_issue.delete().where(
                    binding_issue.c.report_id == report_id,
                    binding_issue.c.fact_id == fact_id,
                )
            )
            conn.execute(
                binding_issue.insert().values(
                    report_id=report_id,
                    fact_id=fact_id,
                    station_id=bindings.get(fact_id),
                    selection_version=version,
                    issued_at=now,
                )
            )
        conn.execute(
            sa.update(delivery_report)
            .where(delivery_report.c.id == report_id)
            .values(selection_version=version)
        )
        issued.append(report_id)
    return issued


def issue_selection(
    conn,
    report_id: int,
    *,
    now: datetime | None = None,
) -> int:
    """Freeze the current station selection of a report when it is signed."""
    now = now or datetime.utcnow()
    report = conn.execute(
        sa.select(delivery_report).where(
            delivery_report.c.id == report_id
        )
    ).mappings().one()
    version = report["selection_version"] + 1
    facts = conn.execute(
        sa.select(
            delivery_fact.c.id, delivery_fact.c.report_id
        ).where(delivery_fact.c.report_id == report_id)
    ).mappings().all()
    bindings = _bindings_for_facts(conn, [f["id"] for f in facts])
    for fact in facts:
        conn.execute(
            binding_issue.delete().where(
                binding_issue.c.report_id == report_id,
                binding_issue.c.fact_id == fact["id"],
            )
        )
        conn.execute(
            binding_issue.insert().values(
                report_id=report_id,
                fact_id=fact["id"],
                station_id=bindings.get(fact["id"]),
                selection_version=version,
                issued_at=now,
            )
        )
    conn.execute(
        sa.update(delivery_report)
        .where(delivery_report.c.id == report_id)
        .values(selection_version=version, signed=True, signed_at=now)
    )
    conn.commit()
    return version


def replay_issued(conn) -> int:
    """Rebuild bindings from issued selections after a re-upgrade.

    Only **signed** reports are replayed.  An open report's issued selection
    is provisional and may have been superseded by a later correction; the
    fresh backfill that ``0003`` performs is the correct source for it.  The
    signed report's issued selection is the durable record and must win.
    """
    issued = conn.execute(
        sa.select(binding_issue).where(
            binding_issue.c.report_id.in_(
                sa.select(delivery_report.c.id).where(
                    delivery_report.c.signed.is_(True)
                )
            )
        ).order_by(
            binding_issue.c.report_id, binding_issue.c.fact_id
        )
    ).mappings().all()
    for row in issued:
        conn.execute(
            sa.update(station_binding)
            .where(station_binding.c.fact_id == row["fact_id"])
            .values(
                station_id=row["station_id"],
                state=BOUND
                if row["station_id"] is not None
                else NO_EVIDENCE,
                resolved_by=RESOLVED_BY_REPLAY,
                resolution_epoch=0,
                updated_at=row["issued_at"],
            )
        )
    conn.commit()
    return len(issued)
