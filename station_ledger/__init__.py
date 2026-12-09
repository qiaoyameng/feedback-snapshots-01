"""Station-history delivery ledger.

The package models the transition of delivery reports from accounting by
station *name* to accounting by a *historical station* identity.  It ships
with real Alembic revisions under ``station_ledger/migrations`` plus the
runtime helpers that the data revisions and the two generations of readers
share.
"""

__version__ = "1.0.0"
