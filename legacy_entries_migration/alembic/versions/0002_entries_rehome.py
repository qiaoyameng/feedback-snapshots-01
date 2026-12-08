"""upgrade/downgrade the legacy ``entries`` archive to the new structure.

Revision ID: 0002_entries_rehome
Revises:
Create Date: 2026-12-09

The revision intentionally does not use ``batch_alter_table``: SQLAlchemy
reflection skips the expression index and the batch workflow promotes the
rebuilt table before its indexes are rebuilt.  Instead it drives
:mod:`legacy_entries.engine` on an independent raw SQLite connection so the
entire re-home, including the expression index, commits or rolls back as one
unit.
"""

from __future__ import annotations

import os

from alembic import op

from legacy_entries import engine

revision = "0002_entries_rehome"
down_revision = None
branch_labels = None
depends_on = None

# When truthy, the first attempt to build the expression index fails so the
# savepoint retry path is exercised end-to-end.  Off by default for normal use.
INJECT_ENV_VAR = "LEGACY_ENTRIES_INJECT_INDEX_FAILURE"


def _raw_connection():
    # A brand-new connection to the same file, independent of the one Alembic
    # uses for the version table.  The path is taken from the configured URL.
    bind = op.get_bind()
    path = engine.sqlite_path(bind.engine.url)
    return engine.connect(path)


def _fail_once() -> bool:
    return os.environ.get(INJECT_ENV_VAR, "").lower() in {"1", "true", "yes", "on"}


def upgrade() -> None:
    con = _raw_connection()
    try:
        engine.upgrade(con, fail_index_once=_fail_once())
    finally:
        con.close()


def downgrade() -> None:
    con = _raw_connection()
    try:
        engine.downgrade(con, fail_index_once=_fail_once())
    finally:
        con.close()
