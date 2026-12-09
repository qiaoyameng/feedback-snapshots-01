"""Alembic migration script: add derived milligram columns.

The additive migration is intentionally idempotent-ish: the legacy table is
created by 0001, and this revision only adds the nullable derived columns plus
the trigger that invalidates derived state when a legacy writer changes the
gram source.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_add_mg"
down_revision = "0001_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("weights", sa.Column("amount_mg", sa.Integer))
    op.add_column("weights", sa.Column("source_grams", sa.Integer))
    op.add_column("weights", sa.Column("source_revision", sa.Integer))
    op.add_column(
        "weights",
        sa.Column("revision", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "weights",
        sa.Column(
            "backfill_status",
            sa.Text,
            nullable=False,
            server_default="none",
        ),
    )

    # A legacy writer that changes grams bumps the revision and marks the
    # row dirty in the same statement, so a concurrent backfill cannot
    # mistake a stale source for a fresh one.
    op.execute(
        """
        CREATE TRIGGER weights_grams_bump
        BEFORE UPDATE OF amount_grams ON weights
        FOR EACH ROW
        WHEN NEW.amount_grams IS NOT OLD.amount_grams
        BEGIN
            UPDATE weights
               SET revision = OLD.revision + 1,
                   backfill_status = 'dirty'
             WHERE id = NEW.id;
        END
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS weights_grams_bump")
    op.drop_column("weights", "backfill_status")
    op.drop_column("weights", "revision")
    op.drop_column("weights", "source_revision")
    op.drop_column("weights", "source_grams")
    op.drop_column("weights", "amount_mg")
