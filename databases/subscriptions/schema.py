from sqlalchemy import (
    Boolean,
    Column,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
)

metadata = MetaData()

# Immutable event log. One row per business event (place / change / withdraw),
# keyed by a client-supplied idempotency key.
order_events = Table(
    "order_events",
    metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String, nullable=False, unique=True),
    Column("business_date", String, nullable=False, index=True),
    Column("order_ref", String, nullable=False),
    Column("op", String, nullable=False),
    Column("route", String, nullable=True),
    Column("quantity", Integer, nullable=True),
)

# Materialised per-order state, folded from the event log.
order_positions = Table(
    "order_positions",
    metadata,
    Column("business_date", String, nullable=False),
    Column("order_ref", String, nullable=False),
    PrimaryKeyConstraint("business_date", "order_ref"),
    Column("original_route", String, nullable=False),
    Column("original_quantity", Integer, nullable=False),
    Column("current_route", String, nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("status", String, nullable=False),
)

# Subscription product A: one current row per business date.
daily_totals = Table(
    "daily_totals",
    metadata,
    Column("business_date", String, primary_key=True),
    Column("total_quantity", Integer, nullable=False),
    Column("event_count", Integer, nullable=False),
    Column("version", Integer, nullable=False),
    Column("confirmed", Boolean, nullable=False),
)

# Subscription product B: one current row per (business date, route).
route_totals = Table(
    "route_totals",
    metadata,
    Column("business_date", String, nullable=False),
    Column("route", String, nullable=False),
    Column("total_quantity", Integer, nullable=False),
    Column("event_count", Integer, nullable=False),
    Column("version", Integer, nullable=False),
    Column("confirmed", Boolean, nullable=False),
    PrimaryKeyConstraint("business_date", "route"),
)

# Append-only history of every published projection version, which backs the
# "before correction / after correction / after withdrawal" report.
projection_versions = Table(
    "projection_versions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("projection", String, nullable=False),
    Column("business_date", String, nullable=False),
    Column("route", String, nullable=True),
    Column("version", Integer, nullable=False),
    Column("total_quantity", Integer, nullable=False),
    Column("event_count", Integer, nullable=False),
    Column("reason", String, nullable=False),
    Column("confirmed", Boolean, nullable=False),
)

LEDGER_TABLES = [order_events]
PROJECTION_TABLES = [
    order_positions,
    daily_totals,
    route_totals,
    projection_versions,
]
