"""original delivery schema written by the retired, name-only write side

Revision ID: 0001_original
Revises:
Create Date: 2026-12-09

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_original"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "station",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("current_name", sa.String(120), nullable=False),
    )
    op.create_table(
        "delivery_report",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("period", sa.String(40), nullable=False),
        sa.Column("signed", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("signed_at", sa.DateTime, nullable=True),
        sa.Column(
            "selection_version",
            sa.Integer,
            nullable=False,
            server_default="0",
        ),
    )
    op.create_table(
        "delivery_fact",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "report_id",
            sa.Integer,
            sa.ForeignKey("delivery_report.id"),
            nullable=False,
        ),
        sa.Column("occurred_at", sa.DateTime, nullable=False),
        sa.Column("station_name", sa.String(120), nullable=False),
        sa.Column(
            "quantity", sa.Integer, nullable=False, server_default="0"
        ),
    )
    op.create_index(
        "ix_delivery_fact_report_id", "delivery_fact", ["report_id"]
    )
    op.create_index(
        "ix_delivery_fact_station_name",
        "delivery_fact",
        ["station_name", "occurred_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_delivery_fact_station_name", "delivery_fact")
    op.drop_index("ix_delivery_fact_report_id", "delivery_fact")
    op.drop_table("delivery_fact")
    op.drop_table("delivery_report")
    op.drop_table("station")
