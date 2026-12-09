"""Engine and Alembic helpers, including a row-read meter.

The read-volume requirement is measured, not asserted: a metered SQLite
connection counts every row returned to the caller.  A full rebuild of all
delivery reports reads all business facts; an incremental correction must
read only the facts inside the corrected interval.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import pool
from sqlalchemy.engine import Connection


class RowMeter:
    """Counts rows handed back by DBAPI cursors."""

    def __init__(self) -> None:
        self.rows = 0
        self.queries = 0

    def reset(self) -> None:
        self.rows = 0
        self.queries = 0

    def __repr__(self) -> str:
        return f"RowMeter(rows={self.rows}, queries={self.queries})"


class _MeteredCursor:
    def __init__(self, cursor, meter: RowMeter) -> None:
        self._cursor = cursor
        self._meter = meter

    def execute(self, *args, **kwargs):
        self._meter.queries += 1
        return self._cursor.execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._meter.queries += 1
        return self._cursor.executemany(*args, **kwargs)

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is not None:
            self._meter.rows += 1
        return row

    def fetchmany(self, size=None):
        rows = (
            self._cursor.fetchmany()
            if size is None
            else self._cursor.fetchmany(size)
        )
        self._meter.rows += len(rows)
        return rows

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._meter.rows += len(rows)
        return rows

    def __iter__(self):
        while True:
            row = self._cursor.fetchone()
            if row is None:
                return
            self._meter.rows += 1
            yield row

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _MeteredConnection(sqlite3.Connection):
    meter: RowMeter

    def cursor(self, *args, **kwargs):
        return _MeteredCursor(super().cursor(*args, **kwargs), self.meter)


_METERED = object()


def make_engine(url: str = "sqlite://", metered: bool = True):
    """Create an engine, optionally returning the meter it feeds."""
    if not metered:
        return sa.create_engine(url), None

    meter = RowMeter()

    def creator():
        raw = sqlite3.connect(
            ":memory:",
            factory=_MeteredConnection,
            check_same_thread=False,
        )
        raw.meter = meter
        return raw

    engine = sa.create_engine(
        url,
        creator=creator,
        poolclass=pool.StaticPool,
    )
    return engine, meter


_INI = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "migrations.ini"
)


def alembic_config(connection: Connection | None = None) -> Config:
    cfg = Config(_INI)
    cfg.set_main_option(
        "script_location",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations"),
    )
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def upgrade(connection: Connection, revision: str = "head") -> None:
    command.upgrade(alembic_config(connection), revision)


def downgrade(connection: Connection, revision: str) -> None:
    command.downgrade(alembic_config(connection), revision)


def current(connection: Connection) -> str | None:
    from alembic.migration import MigrationContext

    ctx = MigrationContext.configure(connection)
    heads = ctx.get_current_heads()
    return heads[0] if len(heads) == 1 else (heads or None)


@contextmanager
def connect(metered: bool = True):
    """Yield ``(connection, meter)`` over an in-memory SQLite database."""
    engine, meter = make_engine(metered=metered)
    with engine.connect() as connection:
        yield connection, meter
