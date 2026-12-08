"""Real Alembic integration: Python command API and the ``alembic`` CLI."""

from __future__ import annotations

import os
import subprocess
import sys

from alembic import command
from alembic.config import Config

from legacy_entries import checks
from legacy_entries import engine
from legacy_entries import fixtures
from legacy_entries import schema

from ._base import TempDatabaseCase

_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ALEMBIC_DIR = os.path.join(_PACKAGE_ROOT, "alembic")
_ALEMBIC_INI = os.path.join(_PACKAGE_ROOT, "alembic_migration.ini")


def _make_config(db_path: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", _ALEMBIC_DIR)
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


class AlembicApiCase(TempDatabaseCase):
    def _drive(self, variant: str) -> None:
        path = self.db_path(f"{variant}.db")
        fixtures.seed_legacy(path, variant, rows=3000)
        cfg = _make_config(path)

        command.upgrade(cfg, "head")
        upgraded = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(upgraded), "new")
            self.assertEqual(checks.columns_of(upgraded), schema.NEW_COLUMNS)
            self.assertEqual(
                checks.master_sql(upgraded, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            # Alembic recorded its own bookkeeping revision.
            self.assertEqual(
                upgraded.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()[0],
                "0002_entries_rehome",
            )
        finally:
            upgraded.close()

        command.downgrade(cfg, "base")
        rolled_back = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(rolled_back), variant)
            self.assertEqual(
                checks.columns_of(rolled_back),
                schema.legacy_columns(variant),
            )
            self.assertEqual(
                checks.master_sql(rolled_back, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            self.assert_no_temp_objects(rolled_back)
        finally:
            rolled_back.close()

    def test_variant_a_round_trip(self) -> None:
        self._drive("a")

    def test_variant_b_round_trip(self) -> None:
        self._drive("b")


class AlembicCliCase(TempDatabaseCase):
    def _run_cli(self, variant: str, inject_failure: bool) -> str:
        path = self.db_path(f"cli_{variant}_{inject_failure}.db")
        fixtures.seed_legacy(path, variant, rows=2000)

        env = dict(os.environ)
        env["PYTHONPATH"] = _PACKAGE_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["LEGACY_ENTRIES_DATABASE_URL"] = f"sqlite:///{path}"
        if inject_failure:
            # Exercise the expression-index savepoint retry through the real
            # ``alembic`` process, including on downgrade.
            env["LEGACY_ENTRIES_INJECT_INDEX_FAILURE"] = "true"

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "alembic", "-c", _ALEMBIC_INI, *args],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        up = run("upgrade", "head")
        self.assertEqual(up.returncode, 0, up.stderr)
        upgraded = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(upgraded), "new")
            self.assertEqual(checks.columns_of(upgraded), schema.NEW_COLUMNS)
            self.assertEqual(
                checks.master_sql(upgraded, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            self.assertEqual(checks.row_count(upgraded), 2002)
        finally:
            upgraded.close()

        down = run("downgrade", "base")
        self.assertEqual(down.returncode, 0, down.stderr)
        rolled_back = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(rolled_back), variant)
            self.assertEqual(
                checks.columns_of(rolled_back), schema.legacy_columns(variant)
            )
            self.assert_no_temp_objects(rolled_back)
            self.assertEqual(checks.row_count(rolled_back), 2002)
        finally:
            rolled_back.close()
        return path

    def test_cli_upgrade_then_downgrade_subprocess(self) -> None:
        self._run_cli("b", inject_failure=False)

    def test_cli_round_trip_with_injected_index_failure_and_retry(self) -> None:
        self._run_cli("a", inject_failure=True)
        self._run_cli("b", inject_failure=True)
