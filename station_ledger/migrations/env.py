"""Alembic environment for the station-history delivery ledger.

The environment supports the two ways this project is exercised:

* a live :class:`~sqlalchemy.engine.Connection` supplied through
  ``config.attributes['connection']`` (used by the application, the
  backfill runner and the test suite), and
* a URL taken from ``sqlalchemy.url`` when run through the CLI.

Data migrations in this project commit their own batches so a long
backfill can be resumed after an interruption.  That means the
environment must not wrap ``run_migrations()`` in a transaction it
would later roll back; it commits the connection it owns instead.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection

config = context.config


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=None)
    context.run_migrations()
    connection.commit()


def run_migrations_online() -> None:
    supplied = config.attributes.get("connection")
    if supplied is not None:
        _run(supplied)
        return

    engine = create_engine(config.get_main_option("sqlalchemy.url"))
    with engine.connect() as connection:
        _run(connection)


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=None,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
