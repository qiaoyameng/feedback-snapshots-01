# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Harness instrumentation tables (revision 0003).

Separate from the production control plane so a deployment can omit them
and so the downgrade drill exercises a second, independent structural
change.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "harness_control",
        sa.Column("name", sa.String(length=64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
    )
    op.create_table(
        "harness_reader_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("worker", sa.String(length=64), nullable=False),
        sa.Column("observed_tag", sa.String(length=128)),
        sa.Column("observed_rows", sa.Integer()),
        sa.Column("at", sa.Float(), nullable=False),
    )
    op.create_index(
        "ix_harness_reader_log_worker",
        "harness_reader_log",
        ["worker"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_harness_reader_log_worker", table_name="harness_reader_log"
    )
    op.drop_table("harness_reader_log")
    op.drop_table("harness_control")
