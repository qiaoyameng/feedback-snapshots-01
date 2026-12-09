"""The two write sides that ran in parallel during the transition.

``legacy_write`` records a fact the way the retired writer did: only the
station name and a date.  ``new_write`` records a fact with the historical
station already known.  The backfill must treat the two identically in one
respect -- a fact is never assigned two stations -- while trusting the new
writer's station when it supplies one.
"""

from __future__ import annotations

from datetime import datetime

from .constants import ORIGIN_LEGACY
from .constants import ORIGIN_NEW
from .tables import delivery_fact


def legacy_write(
    conn,
    *,
    report_id: int,
    occurred_at: datetime,
    station_name: str,
    quantity: int = 1,
    fact_id: int | None = None,
) -> int:
    values = {
        "report_id": report_id,
        "occurred_at": occurred_at,
        "station_name": station_name,
        "quantity": quantity,
        "origin": ORIGIN_LEGACY,
        "new_station_id": None,
    }
    if fact_id is not None:
        values["id"] = fact_id
    return conn.execute(delivery_fact.insert().values(**values)).inserted_primary_key[0]


def new_write(
    conn,
    *,
    report_id: int,
    occurred_at: datetime,
    station_name: str,
    station_id: int,
    quantity: int = 1,
    fact_id: int | None = None,
) -> int:
    values = {
        "report_id": report_id,
        "occurred_at": occurred_at,
        "station_name": station_name,
        "quantity": quantity,
        "origin": ORIGIN_NEW,
        "new_station_id": station_id,
    }
    if fact_id is not None:
        values["id"] = fact_id
    return conn.execute(delivery_fact.insert().values(**values)).inserted_primary_key[0]
