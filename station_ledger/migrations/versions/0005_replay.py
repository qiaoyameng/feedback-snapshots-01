"""replay issued station selections after a re-upgrade

Revision ID: 0005_replay
Revises: 0004_corrections
Create Date: 2026-12-09

When a database is downgraded to ``0002_history`` the derived bindings
disappear but the issued selection of every signed report survives in
``binding_issue``.  Upgrading again runs ``0003`` (a fresh backfill) and this
revision, which replays the issued selections over the fresh bindings.

Replay is what makes a round trip safe: a report that was signed before the
downgrade reads, after the re-upgrade, the same station for the same fact.
The current station name is never consulted.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "0005_replay"
down_revision: Union[str, Sequence[str], None] = "0004_corrections"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    from station_ledger import corrections

    conn = op.get_bind()
    corrections.replay_issued(conn)


def downgrade() -> None:
    # Replay only rewrites derived bindings; dropping them is the job of
    # ``0002``.  Nothing durable is discarded here.
    pass
