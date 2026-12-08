"""Shared unittest helpers: temporary databases and independent verifiers."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

from legacy_entries import checks
from legacy_entries import engine
from legacy_entries import fixtures
from legacy_entries import schema


class TempDatabaseCase(unittest.TestCase):
    """Each test gets an isolated scratch directory for its database files."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="legacy_entries_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def db_path(self, name: str = "app.db") -> str:
        return os.path.join(self.dir, name)

    def seed(self, variant: str, rows: int = 100_000) -> str:
        path = self.db_path()
        fixtures.seed_legacy(path, variant, rows=rows)
        return path

    def fresh_connection(self, path: str | None = None) -> sqlite3.Connection:
        """A brand-new independent connection (a real, separate sqlite3 handle)."""
        return engine.connect(path or self.db_path())

    def verify_new_schema(self, con: sqlite3.Connection) -> None:
        self.assertEqual(checks.columns_of(con), schema.NEW_COLUMNS)
        self.assertEqual(
            checks.index_names(con),
            {schema.PLAIN_INDEX, schema.EXPRESSION_INDEX},
        )
        self.assertEqual(
            checks.master_sql(con, schema.EXPRESSION_INDEX),
            schema.EXPRESSION_INDEX_SQL,
        )
        self.assertEqual(
            checks.master_sql(con, schema.PLAIN_INDEX),
            schema.PLAIN_INDEX_SQL,
        )

    def verify_unrelated_untouched(
        self, before: dict[str, str], con: sqlite3.Connection
    ) -> None:
        for name in (
            fixtures.UNRELATED_TABLE,
            fixtures.UNRELATED_INDEX,
            fixtures.UNRELATED_PLAIN,
        ):
            self.assertEqual(
                checks.master_sql(con, name),
                before[name],
                f"{name} must be byte-identical after migration",
            )
        self.assertEqual(
            con.execute(
                f"SELECT count(*) FROM {fixtures.UNRELATED_TABLE}"
            ).fetchone()[0],
            3,
        )

    def assert_no_temp_objects(self, con: sqlite3.Connection) -> None:
        names = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        ]
        leftovers = [n for n in names if n.startswith("_rehome")]
        self.assertEqual(leftovers, [], "temporary table must not survive")
