"""Alembic migration script: resumable backfill scaffolding.

Creates the durable progress checkpoint and the per-row derivation receipts
that let a reader prove which source revision a derived milligram value came
from.  The data backfill itself is a separate, restartable operation.
"""

from __future__ import annotations

from alembic import op

revision = "0003_backfill"
down_revision = "0002_add_mg"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE backfill_progress (
            task TEXT NOT NULL PRIMARY KEY,
            cutoff_revision INTEGER NOT NULL,
            last_pk INTEGER NOT NULL,
            done INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE derivation_receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            row_id INTEGER NOT NULL,
            old_grams INTEGER,
            old_mg INTEGER,
            new_mg INTEGER,
            source_grams INTEGER,
            source_revision INTEGER NOT NULL,
            reason TEXT NOT NULL,
            at REAL NOT NULL
        )
        """
    )
    op.create_index(
        "ix_derivation_receipts_row", "derivation_receipts", ["row_id"]
    )
    op.create_index(
        "ix_weights_backfill_status", "weights", ["backfill_status", "id"]
    )
    op.execute(
        """
        INSERT INTO backfill_progress
            (task, cutoff_revision, last_pk, done, updated_at)
        VALUES ('mg_v1', 0, 0, 0, 0.0)
        """
    )


def downgrade() -> None:
    op.drop_index(
        "ix_weights_backfill_status", table_name="weights"
    )
    op.drop_index(
        "ix_derivation_receipts_row", table_name="derivation_receipts"
    )
    op.drop_table("derivation_receipts")
    op.drop_table("backfill_progress")
