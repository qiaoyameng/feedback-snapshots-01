"""Atomicity, failure recovery, guard rails and concurrent-reader behaviour."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from legacy_entries import checks
from legacy_entries import engine
from legacy_entries import schema

from ._base import TempDatabaseCase


class RetryAndRollbackCase(TempDatabaseCase):
    variant = "a"

    def setUp(self) -> None:
        super().setUp()
        self.path = self.seed(self.variant, rows=6000)
        self.total_rows = 6002

    def test_expression_index_failure_is_retried_then_committed(self) -> None:
        writer = self.fresh_connection()
        try:
            # fail_index_once injects one OperationalError at the expression
            # index; the savepoint retry must recover and still commit.
            returned = engine.upgrade(writer, fail_index_once=True)
        finally:
            writer.close()
        self.assertEqual(returned, self.variant)

        con = self.fresh_connection()
        try:
            self.assertEqual(engine.detect_variant(con), "new")
            self.assertEqual(
                checks.master_sql(con, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            # No probe/index artefact leaked from the failed first attempt.
            names = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            ]
            self.assertNotIn("_expr_index_probe", names)
            self.assertNotIn("_missing_dependency", names)
        finally:
            con.close()

    def test_unrecoverable_failure_rolls_back_everything(self) -> None:
        writer = self.fresh_connection()
        bad_sql = "CREATE UNIQUE INDEX ux_entries_lookup ON nope(col)"
        with mock.patch.object(
            schema, "EXPRESSION_INDEX_SQL", bad_sql
        ):
            with self.assertRaises(Exception):
                engine.upgrade(writer, fail_index_once=True)
        writer.close()

        con = self.fresh_connection()  # independent verifier
        try:
            # Original legacy structure is fully intact.
            self.assertEqual(engine.detect_variant(con), self.variant)
            self.assertEqual(
                checks.columns_of(con), schema.legacy_columns(self.variant)
            )
            self.assertEqual(checks.row_count(con), self.total_rows)
            self.assertEqual(
                checks.master_sql(con, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            # No half-finished / promoted temporary table.
            self.assert_no_temp_objects(con)
            self.assertIsNone(engine.get_origin(con))
            # Still writable and still enforcing the old rule.
            self.assertTrue(
                checks.active_duplicate_rejected(con, "CD0000001")
            )
        finally:
            con.close()

    def test_late_failure_before_commit_rolls_back(self) -> None:
        writer = self.fresh_connection()

        def boom(_con) -> None:
            raise RuntimeError("reader checkpoint deliberately fails")

        with self.assertRaises(RuntimeError):
            engine.upgrade(writer, reader_checkpoint=boom)
        writer.close()

        con = self.fresh_connection()
        try:
            self.assertEqual(engine.detect_variant(con), self.variant)
            self.assertEqual(checks.row_count(con), self.total_rows)
            self.assert_no_temp_objects(con)
        finally:
            con.close()

    def test_downgrade_failure_rolls_back_to_new_schema(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        down = self.fresh_connection()
        bad_sql = "CREATE UNIQUE INDEX ux_entries_lookup ON nope(col)"
        with mock.patch.object(schema, "EXPRESSION_INDEX_SQL", bad_sql):
            with self.assertRaises(Exception):
                engine.downgrade(down, fail_index_once=True)
        down.close()

        con = self.fresh_connection()
        try:
            # Still at the new revision, not a broken hybrid.
            self.assertEqual(engine.detect_variant(con), "new")
            self.assertEqual(checks.columns_of(con), schema.NEW_COLUMNS)
            self.assertEqual(checks.row_count(con), self.total_rows)
            self.assert_no_temp_objects(con)
            self.assertEqual(engine.get_origin(con), self.variant)
        finally:
            con.close()


class GuardRailCase(TempDatabaseCase):
    variant = "b"

    def setUp(self) -> None:
        super().setUp()
        self.path = self.seed(self.variant, rows=2000)

    def test_double_upgrade_is_rejected(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        with self.assertRaises(engine.MigrationError):
            engine.upgrade(writer)
        writer.close()

    def test_downgrade_without_origin_is_rejected(self) -> None:
        # A hand-built new schema without the origin marker cannot downgrade.
        path = self.db_path("nomarker.db")
        con = engine.connect(path)
        con.execute("BEGIN IMMEDIATE")
        con.execute(schema.NEW_CREATE)
        con.execute(schema.PLAIN_INDEX_SQL)
        con.execute(schema.EXPRESSION_INDEX_SQL)
        con.execute("COMMIT")
        con.close()

        con = engine.connect(path)
        with self.assertRaises(engine.MigrationError):
            engine.downgrade(con)
        con.close()

    def test_upgrade_without_expression_index_is_rejected(self) -> None:
        path = self.db_path("noindex.db")
        con = engine.connect(path)
        con.execute("BEGIN IMMEDIATE")
        con.execute(schema.legacy_create(self.variant))
        con.execute(schema.PLAIN_INDEX_SQL)  # note: no expression index
        con.execute("COMMIT")
        con.close()

        con = engine.connect(path)
        with self.assertRaises(engine.MigrationError):
            engine.upgrade(con)
        con.close()


class ConcurrentReaderCase(TempDatabaseCase):
    variant = "b"

    def test_reader_keeps_legacy_view_until_commit_and_waits_under_budget(self):
        path = self.seed(self.variant, rows=100_000)
        pre_commit = {}
        committed = threading.Event()
        samples = []

        def reader_loop() -> None:
            reader = engine.connect(path)  # independent WAL connection
            try:
                while not committed.is_set():
                    start = time.perf_counter()
                    reader.execute(
                        f"SELECT count(*) FROM {schema.TABLE}"
                    ).fetchone()
                    reader.execute(
                        "EXPLAIN QUERY PLAN " + checks.EXPRESSION_QUERY,
                        ("cd1",),
                    ).fetchall()
                    samples.append(time.perf_counter() - start)
                    time.sleep(0.0005)
            finally:
                reader.close()

        thread = threading.Thread(target=reader_loop, daemon=True)
        thread.start()

        def checkpoint(_writer) -> None:
            # Runs inside the writer transaction, immediately before COMMIT.
            verifier = engine.connect(path)
            try:
                pre_commit["columns"] = checks.columns_of(verifier)
                pre_commit["tables"] = tuple(
                    r[0]
                    for r in verifier.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                )
            finally:
                verifier.close()

        writer = engine.connect(path)
        try:
            engine.upgrade(writer, fail_index_once=True,
                           reader_checkpoint=checkpoint)
        finally:
            writer.close()
        committed.set()
        thread.join(timeout=5)

        # Independent reader never saw the uncommitted rebuild.
        self.assertEqual(
            pre_commit["columns"], schema.legacy_columns(self.variant)
        )
        self.assertIn(schema.TABLE, pre_commit["tables"])
        self.assertNotIn(schema.TEMP_TABLE, pre_commit["tables"])
        self.assertGreater(len(samples), 0)
        # Maintenance window requirement: every legacy query returns quickly.
        self.assertLess(max(samples), 5.0)

        after = engine.connect(path)
        try:
            self.assertEqual(engine.detect_variant(after), "new")
            self.assertEqual(checks.columns_of(after), schema.NEW_COLUMNS)
        finally:
            after.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
