"""Deterministic fixture builder used by the tests and the demo.

The builder writes a period of multi-station delivery business facts through
the *retired* write side: every fact carries only ``station_name`` and a
date, and two stations share a name for part of the period.  Some facts are
written through the *current* write side, which already knows the historical
station, so both writers exist side by side as they did in production during
the transition.

Layout:

* ``reports`` monthly reports, ``facts_per_report`` facts each;
* station 1 held the shared name for months ``[0, handover_month)``;
* station 3 took the shared name over at ``handover_month`` and keeps it;
* the ambiguous window is ``[handover_month, retire_month)`` -- months in
  which both stations carried the name, so a bare name cannot settle a fact.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from .constants import ORIGIN_LEGACY
from .constants import ORIGIN_NEW
from .tables import delivery_fact
from .tables import delivery_report
from .tables import station
from .tables import station_name_history

# Two stations both called "North Yard" for an overlapping stretch.  West
# Depot is unambiguous throughout.
SHARED = "North Yard"
UNAMBIGUOUS = "West Depot"


def seed(
    conn,
    *,
    reports: int = 24,
    facts_per_report: int = 10,
    handover_month: int = 6,
    retire_month: int = 12,
    seed_value: int = 42,
) -> dict:
    rng = random.Random(seed_value)
    base = datetime(2021, 1, 1)
    month = timedelta(days=30)

    station_rows = [
        {"id": 1, "current_name": SHARED},
        {"id": 2, "current_name": UNAMBIGUOUS},
        {"id": 3, "current_name": "East Gate"},
    ]
    conn.execute(station.insert(), station_rows)

    history_rows = [
        {
            "id": 1,
            "station_id": 1,
            "name": SHARED,
            "valid_from": base,
            "valid_to": base + retire_month * month,
        },
        {
            "id": 2,
            "station_id": 3,
            "name": SHARED,
            "valid_from": base + handover_month * month,
            "valid_to": None,
        },
        {
            "id": 3,
            "station_id": 2,
            "name": UNAMBIGUOUS,
            "valid_from": base,
            "valid_to": None,
        },
    ]
    conn.execute(station_name_history.insert(), history_rows)

    report_rows = []
    fact_rows = []
    fact_counter = 1

    for report_index in range(reports):
        report_id = report_index + 1
        report_rows.append(
            {
                "id": report_id,
                "period": f"2021-{(report_index % 12) + 1:02d}",
                "signed": False,
                "signed_at": None,
                "selection_version": 0,
            }
        )
        for _ in range(facts_per_report):
            occurred = base + report_index * month + timedelta(
                days=rng.randrange(30), hours=rng.randrange(24)
            )
            is_shared = rng.random() < 0.7
            name = SHARED if is_shared else UNAMBIGUOUS
            if rng.random() < 0.12:
                origin = ORIGIN_NEW
                station_id = 3 if is_shared else 2
            else:
                origin = ORIGIN_LEGACY
                station_id = None
            fact_rows.append(
                {
                    "id": fact_counter,
                    "report_id": report_id,
                    "occurred_at": occurred,
                    "station_name": name,
                    "quantity": rng.randrange(1, 20),
                    "origin": origin,
                    "new_station_id": station_id,
                }
            )
            fact_counter += 1

    conn.execute(delivery_report.insert(), report_rows)
    conn.execute(delivery_fact.insert(), fact_rows)
    conn.commit()

    shared_window = (base, base + retire_month * month)
    handover_window = (
        base + handover_month * month,
        base + retire_month * month,
    )
    return {
        "reports": reports,
        "facts": len(fact_rows),
        "base": base,
        "month": month,
        "shared_window": shared_window,
        "handover_window": handover_window,
        "report_count": reports,
    }
