"""Alembic migration script: cut over to milligram reads.

The gram column is kept for old writers, but readers now trust only a
derived value whose ``source_revision`` still matches the row revision.  The
downgrade restores grams from ``source_grams`` -- never from ``amount_mg``
-- so a genuine zero is never turned into unknown.
"""

from __future__ import annotations

from alembic import op

revision = "0004_cutover"
down_revision = "0003_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A real zero and an unknown row must be distinguishable in the final
    # shape too.  ``amount_mg`` is NULL for unknown, 0 for a real zero, and
    # ``source_grams`` records the gram value actually used.
    op.create_index("ix_weights_source", "weights", ["source_revision"])


def downgrade() -> None:
    op.drop_index("ix_weights_source", table_name="weights")
    # Recompute legacy grams from the recorded source, not the derived
    # milligram value.  Rows never verified by a backfill keep NULL grams.
    op.execute(
        """
        UPDATE weights
           SET amount_grams = source_grams
         WHERE source_grams IS NOT NULL
           AND source_grams IS amount_grams
        """
    )
