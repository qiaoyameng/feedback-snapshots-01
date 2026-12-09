"""Test configuration for the station-history ledger.

The ledger tests favour exact, auditable assertions over broad smoke tests:
each test pins one of the delivery requirements.  They run against an
in-memory SQLite database and never touch the network.

Two fixtures matter:

* ``empty`` / ``conn`` stop at ``0002_history`` so a test can write business
  facts *before* the data migration runs, exactly as production did.
* ``migrated`` seeds a small ledger before the data migration and then
  upgrades to ``head``, so the backfill and corrections actually run.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from station_ledger import db  # noqa: E402
from station_ledger import seed  # noqa: E402


@pytest.fixture
def conn():
    """A migrated, metered in-memory database at ``0002_history``."""
    with db.connect(metered=True) as (connection, meter):
        db.upgrade(connection, "0002_history")
        yield connection, meter


@pytest.fixture
def empty():
    """An in-memory database before any revision is applied."""
    with db.connect(metered=True) as (connection, meter):
        yield connection, meter


@pytest.fixture
def migrated():
    """Seed facts first, then run the real data migration to ``head``."""
    with db.connect(metered=True) as (connection, meter):
        db.upgrade(connection, "0002_history")
        info = seed.seed(connection, reports=12)
        db.upgrade(connection, "head")
        yield connection, meter, info
