"""Alembic environment for the legacy ``entries`` archive migration.

The structural work is performed by :mod:`legacy_entries.engine` over its own
raw SQLite connection (see the revision module), so this environment only has
to provide the database URL and the standard migration context.
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy import pool

from legacy_entries import engine

config = context.config


def _database_url() -> str:
    url = os.environ.get("LEGACY_ENTRIES_DATABASE_URL")
    if url:
        return url
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    raise RuntimeError(
        "set sqlalchemy.url in alembic_migration.ini or LEGACY_ENTRIES_DATABASE_URL"
    )


def run_migrations_online() -> None:
    connectable = create_engine(
        _database_url(), poolclass=pool.NullPool, future=True
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            # The revision manages its own atomic DDL transaction on a
            # separate raw connection; keep Alembic's bookkeeping separate.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(url=_database_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
