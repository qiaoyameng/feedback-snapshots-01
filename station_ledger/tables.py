"""SQLAlchemy Core table handles for the station-history ledger.

The authoritative schema is created by the Alembic revisions in
``station_ledger/migrations/versions``.  These :class:`~sqlalchemy.Table`
objects mirror that schema so the runtime helpers, the backfill runner and
the two generations of readers can express queries without hand-written
SQL strings.
"""

from __future__ import annotations

import sqlalchemy as sa

metadata = sa.MetaData()

station = sa.Table(
    "station",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("current_name", sa.String(120), nullable=False),
)

station_name_history = sa.Table(
    "station_name_history",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column(
        "station_id",
        sa.Integer,
        sa.ForeignKey("station.id"),
        nullable=False,
    ),
    sa.Column("name", sa.String(120), nullable=False),
    sa.Column("valid_from", sa.DateTime, nullable=False),
    sa.Column("valid_to", sa.DateTime, nullable=True),
)

correction = sa.Table(
    "correction",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("kind", sa.String(16), nullable=False),
    sa.Column("name", sa.String(120), nullable=False),
    sa.Column(
        "station_id",
        sa.Integer,
        sa.ForeignKey("station.id"),
        nullable=False,
    ),
    sa.Column("interval_start", sa.DateTime, nullable=False),
    sa.Column("interval_end", sa.DateTime, nullable=True),
    sa.Column("created_at", sa.DateTime, nullable=False),
    sa.Column("applied", sa.Boolean, nullable=False, default=False),
)

delivery_report = sa.Table(
    "delivery_report",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("period", sa.String(40), nullable=False),
    sa.Column("signed", sa.Boolean, nullable=False, default=False),
    sa.Column("signed_at", sa.DateTime, nullable=True),
    sa.Column("selection_version", sa.Integer, nullable=False, default=0),
)

delivery_fact = sa.Table(
    "delivery_fact",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column(
        "report_id",
        sa.Integer,
        sa.ForeignKey("delivery_report.id"),
        nullable=False,
    ),
    sa.Column("occurred_at", sa.DateTime, nullable=False),
    sa.Column("station_name", sa.String(120), nullable=False),
    sa.Column("quantity", sa.Integer, nullable=False, default=0),
    sa.Column("origin", sa.String(16), nullable=False),
    sa.Column(
        "new_station_id",
        sa.Integer,
        sa.ForeignKey("station.id"),
        nullable=True,
    ),
)

binding_issue = sa.Table(
    "binding_issue",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("report_id", sa.Integer, nullable=False),
    sa.Column("fact_id", sa.Integer, nullable=False),
    sa.Column("station_id", sa.Integer, nullable=True),
    sa.Column("selection_version", sa.Integer, nullable=False),
    sa.Column("issued_at", sa.DateTime, nullable=False),
    sa.UniqueConstraint(
        "report_id", "fact_id", name="uq_binding_issue_report_fact"
    ),
)

station_binding = sa.Table(
    "station_binding",
    metadata,
    sa.Column("fact_id", sa.Integer, primary_key=True),
    sa.Column(
        "station_id",
        sa.Integer,
        sa.ForeignKey("station.id"),
        nullable=True,
    ),
    sa.Column("state", sa.String(16), nullable=False),
    sa.Column("resolved_by", sa.String(16), nullable=False),
    sa.Column("evidence_count", sa.Integer, nullable=False, default=0),
    sa.Column("resolution_epoch", sa.Integer, nullable=False, default=0),
    sa.Column("updated_at", sa.DateTime, nullable=False),
)

backfill_run = sa.Table(
    "backfill_run",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("mode", sa.String(24), nullable=False),
    sa.Column("status", sa.String(16), nullable=False),
    sa.Column("started_at", sa.DateTime, nullable=False),
    sa.Column("finished_at", sa.DateTime, nullable=True),
    sa.Column("last_fact_id", sa.Integer, nullable=True),
    sa.Column("processed", sa.Integer, nullable=False, default=0),
    sa.Column("total", sa.Integer, nullable=False, default=0),
    sa.Column("resolution_epoch", sa.Integer, nullable=False, default=0),
    sa.Column("occurred_start", sa.DateTime, nullable=True),
    sa.Column("occurred_end", sa.DateTime, nullable=True),
    sa.Column("report_id", sa.Integer, nullable=True),
)
