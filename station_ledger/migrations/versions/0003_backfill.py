"""backfill historical station bindings for facts written by name only

Revision ID: 0003_backfill
Revises: 0002_history
Create Date: 2026-12-09

The upgrade reasons about the name and date on every fact.  It binds only
facts the historical evidence proves and records the rest as ``no_evidence``
or ``ambiguous`` for later review.  The current station name is never
consulted.

The run is journaled in ``backfill_run`` and commits in batches.  If the
process stops mid-run the revision stays unapplied (its version stamp is
written after ``upgrade`` returns), so re-running the upgrade resumes from
the journal's ``last_fact_id`` instead of starting over.  Any run left in
``running`` status before a restart is treated as interrupted and resumed.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_backfill"
down_revision: Union[str, Sequence[str], None] = "0002_history"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _resume_or_start(conn) -> None:
    from station_ledger import backfill
    from station_ledger.tables import backfill_run

    resumable = conn.execute(
        sa.select(backfill_run.c.id, backfill_run.c.status)
        .where(backfill_run.c.status.in_(["interrupted", "running"]))
        .order_by(backfill_run.c.id.desc())
        .limit(1)
    ).mappings().first()

    if resumable is not None:
        backfill.resume_run(conn, resumable["id"])
    else:
        backfill.run(conn, mode="migration")


def upgrade() -> None:
    _resume_or_start(op.get_bind())


def downgrade() -> None:
    # ``0002`` drops ``backfill_run`` along with the rest of the derived
    # state, so there is nothing to unwind here.  A re-upgrade performs an
    # honest fresh backfill.
    pass
