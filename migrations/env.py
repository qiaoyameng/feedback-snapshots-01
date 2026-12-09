# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Alembic environment for the daily warehouse control plane.

The URL may be supplied through ``sqlalchemy.url`` or through the
``connection`` attribute, which lets the scenario and the tests hand in
an already configured connection.
"""

from __future__ import annotations

import os
import sys

from alembic import context
from sqlalchemy import engine_from_config
from sqlalchemy import pool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from dailywarehouse import schema as warehouse_schema
except ImportError:  # pragma: no cover - offline generation fallback
    warehouse_schema = None

config = context.config
target_metadata = warehouse_schema.metadata if warehouse_schema else None


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    supplied = config.attributes.get("connection", None)
    if supplied is not None:
        do_run_migrations(supplied)
        return

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        do_run_migrations(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
