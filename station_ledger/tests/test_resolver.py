"""Resolution rules: only provable facts bind; the rest stay for review."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa

from station_ledger import backfill
from station_ledger.constants import AMBIGUOUS
from station_ledger.constants import BOUND
from station_ledger.constants import NO_EVIDENCE
from station_ledger.resolver import load_evidence_any
from station_ledger.resolver import resolve_in_memory
from station_ledger.tables import delivery_fact
from station_ledger.tables import delivery_report
from station_ledger.tables import station
from station_ledger.tables import station_name_history

BASE = datetime(2020, 1, 1)
DAY = timedelta(days=1)


@pytest.fixture
def world(conn):
    connection, _ = conn
    connection.execute(
        station.insert(),
        [
            {"id": 1, "current_name": "Shared"},
            {"id": 2, "current_name": "Other"},
            {"id": 3, "current_name": "Shared"},
        ],
    )
    connection.execute(
        station_name_history.insert(),
        [
            {
                "id": 1,
                "station_id": 1,
                "name": "Shared",
                "valid_from": BASE,
                "valid_to": BASE + 100 * DAY,
            },
            {
                "id": 2,
                "station_id": 3,
                "name": "Shared",
                "valid_from": BASE + 50 * DAY,
                "valid_to": None,
            },
            {
                "id": 3,
                "station_id": 2,
                "name": "Other",
                "valid_from": BASE,
                "valid_to": None,
            },
        ],
    )
    connection.execute(
        delivery_report.insert(),
        [{"id": 1, "period": "p", "signed": False}],
    )
    connection.execute(
        delivery_fact.insert(),
        [
            # unambiguous: only station 1 held the name on day 10
            {
                "id": 1,
                "report_id": 1,
                "occurred_at": BASE + 10 * DAY,
                "station_name": "Shared",
                "quantity": 1,
                "origin": "legacy",
            },
            # ambiguous: stations 1 and 3 both hold the name on day 70
            {
                "id": 2,
                "report_id": 1,
                "occurred_at": BASE + 70 * DAY,
                "station_name": "Shared",
                "quantity": 2,
                "origin": "legacy",
            },
            # no evidence at all: name never recorded
            {
                "id": 3,
                "report_id": 1,
                "occurred_at": BASE + 10 * DAY,
                "station_name": "Unknown",
                "quantity": 3,
                "origin": "legacy",
            },
        ],
    )
    connection.commit()
    return connection


def test_provable_fact_binds_exactly_one_station(world):
    backfill.run(world)
    row = world.execute(
        sa.text(
            "select station_id, state from station_binding where fact_id = 1"
        )
    ).one()
    assert row == (1, BOUND)


def test_overlapping_names_stay_ambiguous(world):
    backfill.run(world)
    row = world.execute(
        sa.text(
            "select station_id, state, evidence_count from station_binding "
            "where fact_id = 2"
        )
    ).one()
    assert row.station_id is None
    assert row.state == AMBIGUOUS
    # two history rows cover the date
    assert row.evidence_count == 2


def test_no_evidence_stays_for_review(world):
    backfill.run(world)
    row = world.execute(
        sa.text(
            "select station_id, state, evidence_count from station_binding "
            "where fact_id = 3"
        )
    ).one()
    assert row.station_id is None
    assert row.state == NO_EVIDENCE
    assert row.evidence_count == 0


def test_current_station_name_is_never_consulted(world):
    """Station 3 currently holds 'Shared'; the day-10 fact must not follow it."""
    backfill.run(world)
    station_id = world.execute(
        sa.text(
            "select station_id from station_binding where fact_id = 1"
        )
    ).scalar_one()
    assert station_id == 1


def test_single_name_resolves_from_history(world):
    resolution = resolve_in_memory(
        BASE + 10 * DAY, load_evidence_any(world, "Other")
    )
    assert resolution.station_id == 2
    assert resolution.state == BOUND


def test_resolution_of_exactly_boundary_is_half_open(world):
    # valid_to is exclusive, so day 100 belongs to station 3 only
    resolution = resolve_in_memory(
        BASE + 100 * DAY, load_evidence_any(world, "Shared")
    )
    assert resolution.station_id == 3
