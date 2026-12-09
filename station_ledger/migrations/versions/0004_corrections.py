"""apply late corrections and freeze signed report selections

Revision ID: 0004_corrections
Revises: 0003_backfill
Create Date: 2026-12-09

Corrections recorded in ``correction`` are applied here, each over its own
interval, and each re-issues the station selection of every report it
touches.  A report that was signed before a correction keeps reading the
selection that was signed; the correction only changes the selection issued
for still-open reports.

Downgrading does **not** discard ``binding_issue``: the issued selection of a
signed report is the durable record of what was signed.  ``0005`` replays it
after a re-upgrade, so a stamp issued before the downgrade is reproduced
exactly.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0004_corrections"
down_revision: Union[str, Sequence[str], None] = "0003_backfill"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    from station_ledger import corrections
    from station_ledger.tables import correction

    import sqlalchemy as sa

    conn = op.get_bind()
    pending = conn.execute(
        sa.select(correction.c.id)
        .where(correction.c.applied.is_(False))
        .order_by(correction.c.id)
    ).scalars().all()
    for correction_id in pending:
        corrections.apply_correction(conn, correction_id)


def downgrade() -> None:
    # Leave ``correction`` and ``binding_issue`` intact.  A downgrade must
    # not erase the station choices that reports were signed against.
    pass
