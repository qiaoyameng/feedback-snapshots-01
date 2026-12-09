"""Read-volume comparison: incremental correction vs full rebuild.

The requirement is concrete: on a ledger of 200,000 multi-station facts, a
correction touching one segment must read fewer than 10% of the rows a
rebuild from the retired source reads.

The comparison is measured with :class:`~station_ledger.db.RowMeter`, which
counts every row a cursor returns.  A full rebuild scans every legacy fact
(``200_000`` rows).  A segment correction resolves only the facts inside its
interval (plus a bounded set of name-evidence rows).  The result is reported
as a ratio so the threshold is explicit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta

import sqlalchemy as sa

from . import backfill
from .constants import ORIGIN_LEGACY
from .constants import ORIGIN_NEW
from .db import connect
from .db import upgrade


@dataclass
class ReadVolume:
    facts: int
    rebuild_rows: int
    segment_rows: int

    @property
    def ratio(self) -> float:
        if not self.rebuild_rows:
            return 0.0
        return self.segment_rows / self.rebuild_rows

    def as_dict(self) -> dict:
        return {
            "facts": self.facts,
            "rebuild_rows": self.rebuild_rows,
            "segment_rows": self.segment_rows,
            "ratio": self.ratio,
            "under_ten_percent": self.ratio < 0.10,
        }


def _build_facts(conn, facts: int, reports: int) -> dict:
    """Write ``facts`` business facts spread across ``reports`` reports."""
    base = datetime(2021, 1, 1)
    span = timedelta(days=365)

    conn.execute(
        sa.text("insert into station(id,current_name) values (1,'North Yard'),(2,'West Depot'),(3,'East Gate')")
    )
    conn.execute(
        sa.text(
            "insert into station_name_history"
            "(id,station_id,name,valid_from,valid_to) values "
            "(1,1,'North Yard',:a,:b),(2,3,'North Yard',:c,null),"
            "(3,2,'West Depot',:a,null)"
        ),
        dict(a=base, b=base + timedelta(days=240), c=base + timedelta(days=120)),
    )

    report_rows = []
    fact_rows = []
    per_report = max(1, facts // reports)
    for report_index in range(reports):
        report_id = report_index + 1
        report_rows.append(
            {
                "id": report_id,
                "period": f"2021-{report_index % 12 + 1:02d}",
                "signed": False,
                "signed_at": None,
                "selection_version": 0,
            }
        )
    conn.execute(
        sa.text(
            "insert into delivery_report"
            "(id,period,signed,signed_at,selection_version) "
            "values (:id,:period,0,null,0)"
        ),
        report_rows,
    )

    counter = 1
    for report_index in range(reports):
        for _ in range(per_report):
            offset = span.total_seconds() * counter / facts
            occurred = base + timedelta(seconds=offset)
            payload = {
                "id": counter,
                "report_id": report_index + 1,
                "occurred_at": occurred,
                "station_name": "North Yard",
                "quantity": 1,
                "origin": ORIGIN_LEGACY,
                "new_station_id": None,
            }
            if counter % 20 == 0:
                payload["origin"] = ORIGIN_NEW
                payload["station_name"] = "West Depot"
                payload["new_station_id"] = 2
            fact_rows.append(payload)
            counter += 1

    conn.execute(
        sa.text(
            "insert into delivery_fact"
            "(id,report_id,occurred_at,station_name,quantity,origin,"
            "new_station_id) values "
            "(:id,:report_id,:occurred_at,:station_name,:quantity,:origin,"
            ":new_station_id)"
        ),
        fact_rows,
    )
    conn.commit()
    return {"base": base, "span": span}


def measure(facts: int = 200_000, reports: int = 1_000) -> ReadVolume:
    """Measure rebuild reads against a one-segment correction's reads."""
    with connect(metered=True) as (conn, meter):
        upgrade(conn, "0002_history")
        layout = _build_facts(conn, facts, reports)
        upgrade(conn, "head")

        conn.commit()
        meter.reset()
        backfill.rebuild_all(conn, batch_size=2_000)
        rebuild_rows = meter.rows

        # A correction over a single month of the year, i.e. one segment.
        start = layout["base"] + layout["span"] / 12
        end = layout["base"] + 2 * layout["span"] / 12

        conn.commit()
        meter.reset()
        backfill.backfill_segment(
            conn, start=start, end=end, batch_size=2_000
        )
        segment_rows = meter.rows

    return ReadVolume(
        facts=facts,
        rebuild_rows=rebuild_rows,
        segment_rows=segment_rows,
    )
