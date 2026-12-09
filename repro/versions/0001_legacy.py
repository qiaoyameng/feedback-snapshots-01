"""Alembic migration scripts for the reproduction.

Revision 0001 is the legacy schema plus the first additive migration.  The
backfill itself lives in 0002 and deliberately does not touch rows that
already carry a trusted source revision.  0003 finalizes the derived
columns.  Downgrades are real Alembic downgrades, not ``DROP TABLE``.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_legacy"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "weights",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("amount_grams", sa.Integer, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("weights")
