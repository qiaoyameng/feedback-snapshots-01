# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Legacy control plane (revision 0001).

Only the tables that older deployments already had.  The upgrade in
revision 0002 extends this schema in place; the downgrade there restores
exactly this shape.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "batches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("tag", sa.String(length=128), nullable=False),
    )
    op.create_table(
        "volumes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
        sa.Column("output_rows", sa.Integer(), nullable=False),
    )
    op.create_table(
        "volume_rows",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("volume_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_volume_rows_volume_id", "volume_rows", ["volume_id"])
    op.create_index(
        "ix_volumes_batch_source", "volumes", ["batch_id", "source", "volume"]
    )


def downgrade() -> None:
    op.drop_index("ix_volumes_batch_source", table_name="volumes")
    op.drop_index("ix_volume_rows_volume_id", table_name="volume_rows")
    op.drop_table("volume_rows")
    op.drop_table("volumes")
    op.drop_table("batches")
