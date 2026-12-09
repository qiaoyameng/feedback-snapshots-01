"""introduce historical station identity, evidence and durable bindings

Revision ID: 0002_history
Revises: 0001_original
Create Date: 2026-12-09

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_history"
down_revision: Union[str, Sequence[str], None] = "0001_original"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(conn, name: str) -> bool:
    return sa.inspect(conn).has_table(name)


def upgrade() -> None:
    op.create_table(
        "station_name_history",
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
    op.create_index(
        "ix_station_name_history_name",
        "station_name_history",
        ["name", "valid_from", "valid_to"],
    )

    op.create_table(
        "correction",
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
        sa.Column(
            "applied", sa.Boolean, nullable=False, server_default="0"
        ),
    )
    op.create_index(
        "ix_correction_name",
        "correction",
        ["name", "applied", "interval_start"],
    )

    op.add_column(
        "delivery_fact",
        sa.Column("origin", sa.String(16), nullable=False, server_default="legacy"),
    )
    # SQLite cannot ALTER in a foreign key.  The column references
    # ``station.id`` logically; the reader-facing schema is documented in
    # ``station_ledger/tables.py``.
    op.add_column(
        "delivery_fact",
        sa.Column("new_station_id", sa.Integer, nullable=True),
    )
    # Drives segment-only backfills: a correction over one interval reads
    # only the facts in that interval.
    op.create_index(
        "ix_delivery_fact_occurred_at",
        "delivery_fact",
        ["occurred_at", "id"],
    )

    # ``binding_issue`` is an append-only record of the station selection
    # that each report was issued with.  It survives a downgrade to
    # ``0002_history`` so that a re-upgrade can replay what was signed.
    # The guard makes the re-upgrade idempotent when the table was retained.
    if not _has_table(op.get_bind(), "binding_issue"):
        op.create_table(
            "binding_issue",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("report_id", sa.Integer, nullable=False),
            sa.Column("fact_id", sa.Integer, nullable=False),
            sa.Column("station_id", sa.Integer, nullable=True),
            sa.Column(
                "selection_version",
                sa.Integer,
                nullable=False,
                server_default="0",
            ),
            sa.Column("issued_at", sa.DateTime, nullable=False),
            sa.UniqueConstraint(
                "report_id", "fact_id", name="uq_binding_issue_report_fact"
            ),
        )

    op.create_table(
        "station_binding",
        sa.Column("fact_id", sa.Integer, primary_key=True),
        sa.Column(
            "station_id",
            sa.Integer,
            sa.ForeignKey("station.id"),
            nullable=True,
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("resolved_by", sa.String(16), nullable=False),
        sa.Column(
            "evidence_count", sa.Integer, nullable=False, server_default="0"
        ),
        sa.Column(
            "resolution_epoch",
            sa.Integer,
            nullable=False,
            server_default="0",
        ),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_index(
        "ix_station_binding_state", "station_binding", ["state"]
    )

    op.create_table(
        "backfill_run",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.String(24), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime, nullable=False),
        sa.Column("finished_at", sa.DateTime, nullable=True),
        sa.Column("last_fact_id", sa.Integer, nullable=True),
        sa.Column(
            "processed", sa.Integer, nullable=False, server_default="0"
        ),
        sa.Column("total", sa.Integer, nullable=False, server_default="0"),
        sa.Column(
            "resolution_epoch",
            sa.Integer,
            nullable=False,
            server_default="0",
        ),
        sa.Column("occurred_start", sa.DateTime, nullable=True),
        sa.Column("occurred_end", sa.DateTime, nullable=True),
        sa.Column("report_id", sa.Integer, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("backfill_run")
    # Deliberately retained: the issued selection of a signed report is the
    # durable record of what was signed.  ``0005_replay`` rebuilds bindings
    # from it after a re-upgrade, so a downgrade followed by an upgrade
    # reproduces the station choices exactly.
    op.drop_index("ix_station_binding_state", "station_binding")
    op.drop_table("station_binding")
    op.drop_index(
        "ix_delivery_fact_occurred_at", "delivery_fact"
    )
    op.drop_column("delivery_fact", "new_station_id")
    op.drop_column("delivery_fact", "origin")
    op.drop_index("ix_correction_name", "correction")
    op.drop_table("correction")
    op.drop_index(
        "ix_station_name_history_name", "station_name_history"
    )
    op.drop_table("station_name_history")
