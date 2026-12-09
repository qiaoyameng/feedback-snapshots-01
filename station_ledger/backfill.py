"""Resumable, idempotent backfill of historical station bindings.

The engine reopens facts that were written when only the station name was
known, resolves them against historical evidence, and records each decision
in ``station_binding`` together with ``resolved_by`` and ``evidence_count``.

Safety properties:

* **Only provable facts bind.**  A fact whose evidence is missing or
  contradictory is written as ``no_evidence`` / ``ambiguous``, never guessed.
  The current station name is never consulted.
* **Idempotent.**  Re-running a range produces the same bindings and the
  same audit values.
* **Resumable.**  Each batch is committed together with its cursor position
  in ``backfill_run``.  After an interruption ``resume_run`` continues from
  ``last_fact_id``.
* **Bounded reads.**  A segment run selects facts through the
  ``occurred_at`` index, so its read volume is proportional to the corrected
  interval rather than to the whole ledger.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa

from .constants import (
    BOUND,
    NO_EVIDENCE,
    ORIGIN_NEW,
    RESOLVED_BY_BACKFILL,
    RESOLVED_BY_SOURCE,
    RUN_COMPLETE,
    RUN_INTERRUPTED,
    RUN_RUNNING,
)
from .resolver import load_evidence_any
from .resolver import resolve_in_memory
from .tables import backfill_run
from .tables import delivery_fact
from .tables import station_binding

_FAR_FUTURE = datetime(9999, 1, 1)


@dataclass
class BackfillStats:
    processed: int = 0
    bound: int = 0
    pending: int = 0
    skipped: int = 0
    batches: int = 0
    interrupted: bool = False

    def __repr__(self) -> str:
        return (
            "BackfillStats("
            f"processed={self.processed}, bound={self.bound}, "
            f"pending={self.pending}, skipped={self.skipped}, "
            f"batches={self.batches}, interrupted={self.interrupted})"
        )


_BINDING_SQL = sa.text(
    """
    INSERT INTO station_binding
        (fact_id, station_id, state, resolved_by, evidence_count,
         resolution_epoch, updated_at)
    VALUES
        (:fact_id, :station_id, :state, :resolved_by, :evidence_count,
         :resolution_epoch, :updated_at)
    ON CONFLICT(fact_id) DO UPDATE SET
        station_id = excluded.station_id,
        state = excluded.state,
        resolved_by = excluded.resolved_by,
        evidence_count = excluded.evidence_count,
        resolution_epoch = excluded.resolution_epoch,
        updated_at = excluded.updated_at
    """
)


def _current_epoch(conn) -> int:
    return (
        conn.execute(
            sa.select(sa.func.max(station_binding.c.resolution_epoch))
        ).scalar_one()
        or 0
    )


def _resolve_fact(fact, evidence) -> tuple[int | None, str, int, str]:
    """Return ``(station_id, state, evidence_count, resolved_by)``."""
    if fact["origin"] == ORIGIN_NEW:
        if fact["new_station_id"] is not None:
            return fact["new_station_id"], BOUND, 1, RESOLVED_BY_SOURCE
        return None, NO_EVIDENCE, 0, RESOLVED_BY_SOURCE

    resolution = resolve_in_memory(fact["occurred_at"], evidence)
    return (
        resolution.station_id,
        resolution.state,
        resolution.evidence_count,
        RESOLVED_BY_BACKFILL,
    )


def _start_run(
    conn,
    mode: str,
    now: datetime,
    resume_run_id,
    bounds: dict,
):
    if resume_run_id is not None:
        row = conn.execute(
            sa.select(backfill_run).where(
                backfill_run.c.id == resume_run_id
            )
        ).mappings().one()
        epoch = row["resolution_epoch"] or (_current_epoch(conn) + 1)
        conn.execute(
            sa.update(backfill_run)
            .where(backfill_run.c.id == resume_run_id)
            .values(status=RUN_RUNNING, finished_at=None)
        )
        return (
            resume_run_id,
            row["last_fact_id"] or 0,
            epoch,
            row["processed"],
            {
                "report_id": row["report_id"],
                "occurred_start": row["occurred_start"],
                "occurred_end": row["occurred_end"],
            },
        )
    epoch = _current_epoch(conn) + 1
    run_id = conn.execute(
        backfill_run.insert().values(
            mode=mode,
            status=RUN_RUNNING,
            started_at=now,
            last_fact_id=0,
            processed=0,
            total=0,
            resolution_epoch=epoch,
            report_id=bounds.get("report_id"),
            occurred_start=bounds.get("occurred_start"),
            occurred_end=bounds.get("occurred_end"),
        )
    ).inserted_primary_key[0]
    return run_id, 0, epoch, 0, bounds


def _cursor_occurred_at(conn, fact_id: int):
    if not fact_id:
        return datetime.min
    return conn.execute(
        sa.select(delivery_fact.c.occurred_at).where(
            delivery_fact.c.id == fact_id
        )
    ).scalar_one()


def _next_batch(conn, where, after_id, after_occurred, batch_size, time_ordered):
    """Fetch one batch.

    Time-segment runs walk the ``(occurred_at, id)`` covering index so reads
    stay proportional to the interval.  Whole-ledger runs walk the primary
    key, which is the cheapest full scan.
    """
    base = sa.select(
        delivery_fact.c.id,
        delivery_fact.c.report_id,
        delivery_fact.c.station_name,
        delivery_fact.c.occurred_at,
        delivery_fact.c.origin,
        delivery_fact.c.new_station_id,
    ).where(*where)

    if time_ordered:
        base = base.where(
            sa.or_(
                delivery_fact.c.occurred_at > after_occurred,
                sa.and_(
                    delivery_fact.c.occurred_at == after_occurred,
                    delivery_fact.c.id > after_id,
                ),
            )
        ).order_by(
            delivery_fact.c.occurred_at, delivery_fact.c.id
        )
    else:
        base = base.where(delivery_fact.c.id > after_id).order_by(
            delivery_fact.c.id
        )

    return conn.execute(base.limit(batch_size)).mappings().all()


def run(
    conn,
    *,
    batch_size: int = 500,
    report_id: int | None = None,
    occurred_start: datetime | None = None,
    occurred_end: datetime | None = None,
    interrupt_after: int | None = None,
    resume_run_id: int | None = None,
    mode: str = "backfill",
    now: datetime | None = None,
):
    """Backfill bindings, optionally bounded to a report or time segment."""
    now = now or datetime.utcnow()
    stats = BackfillStats()

    supplied = {
        "report_id": report_id,
        "occurred_start": occurred_start,
        "occurred_end": occurred_end,
    }

    run_id, cursor, epoch, processed, bounds = _start_run(
        conn, mode, now, resume_run_id, supplied
    )
    report_id = bounds["report_id"]
    occurred_start = bounds["occurred_start"]
    occurred_end = bounds["occurred_end"]

    where = []
    if report_id is not None:
        where.append(delivery_fact.c.report_id == report_id)
    if occurred_start is not None:
        where.append(delivery_fact.c.occurred_at >= occurred_start)
    if occurred_end is not None:
        where.append(delivery_fact.c.occurred_at < occurred_end)

    time_ordered = occurred_start is not None

    total = conn.execute(
        sa.select(sa.func.count())
        .select_from(delivery_fact)
        .where(*where)
    ).scalar_one()

    stats.processed = processed
    if resume_run_id is not None:
        # Carry the already-processed bound/pending tally forward so the
        # resumed report matches an uninterrupted run.
        existing = conn.execute(
            sa.select(
                sa.func.count(),
            )
            .select_from(station_binding)
            .join(
                delivery_fact,
                delivery_fact.c.id == station_binding.c.fact_id,
            )
            .where(*where, delivery_fact.c.id <= cursor)
            .where(station_binding.c.state == "bound")
        ).scalar_one()
        stats.bound = existing
        stats.pending = processed - existing
    conn.execute(
        sa.update(backfill_run)
        .where(backfill_run.c.id == run_id)
        .values(total=total)
    )
    conn.commit()

    # For a time segment the cursor is the last ``(occurred_at, id)`` seen;
    # for a whole-ledger run it is just the last id.  When resuming, look the
    # cursor's timestamp up once.
    after_occurred = _cursor_occurred_at(conn, cursor) if time_ordered else None

    while True:
        facts = _next_batch(
            conn,
            where,
            cursor,
            after_occurred,
            batch_size,
            time_ordered,
        )
        if not facts:
            break

        evidence_by_name = {
            name: load_evidence_any(conn, name)
            for name in {fact["station_name"] for fact in facts}
        }

        rows = []
        for fact in facts:
            station_id, state, evidence_count, resolved_by = _resolve_fact(
                fact, evidence_by_name[fact["station_name"]]
            )
            rows.append(
                {
                    "fact_id": fact["id"],
                    "station_id": station_id,
                    "state": state,
                    "resolved_by": resolved_by,
                    "evidence_count": evidence_count,
                    "resolution_epoch": epoch,
                    "updated_at": now,
                }
            )

        if interrupt_after is not None:
            remaining = interrupt_after - stats.processed
            if remaining <= 0:
                raise AssertionError("interrupt_after already satisfied")
            rows = rows[:remaining]
            facts = facts[:remaining]

        conn.execute(_BINDING_SQL, rows)
        stats.processed += len(rows)
        stats.bound += sum(1 for r in rows if r["station_id"] is not None)
        stats.pending += sum(1 for r in rows if r["station_id"] is None)
        cursor = facts[-1]["id"]
        if time_ordered:
            after_occurred = facts[-1]["occurred_at"]
        stats.batches += 1

        interrupted = (
            interrupt_after is not None and stats.processed >= interrupt_after
        )
        conn.execute(
            sa.update(backfill_run)
            .where(backfill_run.c.id == run_id)
            .values(
                last_fact_id=cursor,
                processed=stats.processed,
                status=RUN_INTERRUPTED if interrupted else RUN_RUNNING,
            )
        )
        conn.commit()
        if interrupted:
            stats.interrupted = True
            return run_id, stats

    conn.execute(
        sa.update(backfill_run)
        .where(backfill_run.c.id == run_id)
        .values(
            status=RUN_COMPLETE,
            last_fact_id=cursor,
            processed=stats.processed,
            total=total,
            finished_at=datetime.utcnow(),
        )
    )
    conn.commit()
    return run_id, stats


def rebuild_all(conn, *, batch_size: int = 1000):
    """Rebuild every report from the retired source.

    This is the deliberately expensive baseline the incremental requirement
    is measured against: it scans all legacy facts unconditionally.
    """
    return run(conn, batch_size=batch_size, mode="rebuild_all")


def backfill_segment(
    conn,
    *,
    start: datetime,
    end: datetime | None,
    batch_size: int = 1000,
    interrupt_after: int | None = None,
    resume_run_id=None,
    report_id=None,
):
    """Backfill only facts whose ``occurred_at`` falls in ``[start, end)``."""
    return run(
        conn,
        batch_size=batch_size,
        report_id=report_id,
        occurred_start=start,
        occurred_end=end if end is not None else _FAR_FUTURE,
        interrupt_after=interrupt_after,
        resume_run_id=resume_run_id,
        mode="segment",
    )


def resume_run(conn, run_id: int, **kwargs):
    """Continue an interrupted run from its recorded cursor.

    The run's original bounds are read back from the journal, so callers do
    not need to repeat them.
    """
    kwargs.pop("start", None)
    kwargs.pop("end", None)
    return run(conn, resume_run_id=run_id, **kwargs)
