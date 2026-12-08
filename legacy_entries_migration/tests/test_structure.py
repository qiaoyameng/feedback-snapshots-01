"""Structural and behavioural correctness on both legacy starting schemas."""

from __future__ import annotations

from legacy_entries import checks
from legacy_entries import engine
from legacy_entries import fixtures
from legacy_entries import schema

from ._base import TempDatabaseCase


class StructureCase(TempDatabaseCase):
    variant = "a"
    rows = 6000  # includes a NULL-code row at id 5000

    def setUp(self) -> None:
        super().setUp()
        self.path = self.seed(self.variant, rows=self.rows)
        # Total rows = seeded rows + the two archived duplicate fixtures.
        self.total_rows = self.rows + 2
        self.expected_nulls = self.rows // 5000

    # -- legacy baseline --------------------------------------------------
    def test_legacy_baseline_before_migration(self) -> None:
        con = self.fresh_connection()
        try:
            self.assertEqual(engine.detect_variant(con), self.variant)
            self.assertEqual(
                checks.columns_of(con), schema.legacy_columns(self.variant)
            )
            used, plan = checks.expression_query_uses_index(con)
            self.assertTrue(used, plan)
            self.assertTrue(checks.plain_query_uses_index(con)[0])
            self.assertEqual(
                checks.master_sql(con, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            # Partial unique behaviour already holds on the legacy archive.
            self.assertTrue(
                checks.active_duplicate_rejected(con, "CD0000001")
            )
            # Without the new upper-case shape rule, a case-different code is
            # a distinct index key (documents the 'code' identifier quirk).
            self.assertTrue(
                checks.case_different_active_allowed(con, "CD0000001")
            )
            self.assertTrue(checks.archived_duplicate_allowed(con, "DUPARC"))
        finally:
            con.close()

    # -- upgrade ----------------------------------------------------------
    def test_upgrade_produces_target_structure(self) -> None:
        writer = self.fresh_connection()
        try:
            self.assertEqual(
                engine.upgrade(writer, fail_index_once=True), self.variant
            )
        finally:
            writer.close()

        con = self.fresh_connection()  # independent verifier
        try:
            self.assertEqual(engine.detect_variant(con), "new")
            self.verify_new_schema(con)
            self.assertEqual(engine.get_origin(con), self.variant)
            self.assert_no_temp_objects(con)
        finally:
            con.close()

    def test_history_rows_preserved_and_backfilled(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        con = self.fresh_connection()
        try:
            self.assertEqual(checks.row_count(con), self.total_rows)
            # NOT NULL holds: no NULL codes remain.
            self.assertEqual(
                con.execute(
                    "SELECT count(*) FROM entries WHERE code IS NULL"
                ).fetchone()[0],
                0,
            )
            # Every backfilled id is recorded for lossless downgrade.
            self.assertEqual(
                con.execute(
                    f"SELECT count(*) FROM {schema.NULLCODE_TABLE}"
                ).fetchone()[0],
                self.expected_nulls,
            )
            backfilled = con.execute(
                "SELECT id, code FROM entries WHERE id=5000"
            ).fetchone()
            self.assertEqual(backfilled, (5000, "UNK000005000"))
            # Transitional column data is salvaged into note on variant b.
            if self.variant == "b":
                self.assertEqual(
                    con.execute(
                        "SELECT note FROM entries WHERE id=1"
                    ).fetchone()[0],
                    "alias-1",
                )
        finally:
            con.close()

    def test_query_plans_against_new_schema(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        con = self.fresh_connection()
        try:
            used_expr, expr_plan = checks.expression_query_uses_index(con)
            self.assertTrue(used_expr, expr_plan)
            used_plain, plain_plan = checks.plain_query_uses_index(con)
            self.assertTrue(used_plain, plain_plan)
            # The expression index still carries its partial predicate.
            self.assertIn(
                f"WHERE status = '{schema.ACTIVE}'",
                checks.master_sql(con, schema.EXPRESSION_INDEX),
            )
        finally:
            con.close()

    def test_filtering_and_constraints_on_new_schema(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        con = self.fresh_connection()
        try:
            active = checks.active_filter_count(con)
            self.assertGreater(active, 0)
            self.assertEqual(
                active,
                con.execute(
                    "SELECT count(*) FROM entries WHERE status='active'"
                ).fetchone()[0],
            )
            self.assertTrue(checks.legal_insert_accepted(con))
            self.assertTrue(checks.null_rejected(con))
            self.assertTrue(checks.bad_shape_rejected(con, "lowercase"))
            self.assertTrue(checks.bad_shape_rejected(con, "A"))
            self.assertTrue(checks.bad_shape_rejected(con, "WITH_UNDERSCORE"))
            # Partial unique: exact active duplicate rejected, archived ok.
            self.assertTrue(
                checks.active_duplicate_rejected(con, "CD0000001")
            )
            self.assertTrue(checks.archived_duplicate_allowed(con, "DUPARC"))
        finally:
            con.close()

    def test_unrelated_same_name_objects_untouched(self) -> None:
        before = fixtures.snapshot_master(self.fresh_connection())
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        after = self.fresh_connection()
        try:
            self.verify_unrelated_untouched(before, after)
            # The unrelated index keeps its own same-name string semantics.
            self.assertEqual(
                checks.master_sql(after, fixtures.UNRELATED_INDEX),
                fixtures.UNRELATED_INDEX_SQL,
            )
            # Functional proof: its partial/expression uniqueness still works.
            existing = after.execute(
                f"SELECT code FROM {fixtures.UNRELATED_TABLE} "
                "WHERE code IS NOT NULL LIMIT 1"
            ).fetchone()[0]
            rejected = "UNIQUE" in checks.try_insert(
                after,
                f"INSERT INTO {fixtures.UNRELATED_TABLE}(code) VALUES(?)",
                (existing,),
            )
            self.assertTrue(rejected)
            self.assertEqual(
                checks.try_insert(
                    after,
                    f"INSERT INTO {fixtures.UNRELATED_TABLE}(code) VALUES(?)",
                    ("UNIQUE-LABEL",),
                ),
                "ok",
            )
        finally:
            after.close()

    # -- downgrade --------------------------------------------------------
    def test_round_trip_is_row_lossless(self) -> None:
        cols = schema.legacy_columns(self.variant)
        order = ", ".join(cols)
        before_con = self.fresh_connection()
        before = before_con.execute(
            f"SELECT {order} FROM entries ORDER BY id"
        ).fetchall()
        before_con.close()

        writer = self.fresh_connection()
        engine.upgrade(writer, fail_index_once=True)
        writer.close()
        down = self.fresh_connection()
        engine.downgrade(down, fail_index_once=True)
        down.close()

        after_con = self.fresh_connection()
        try:
            after = after_con.execute(
                f"SELECT {order} FROM entries ORDER BY id"
            ).fetchall()
        finally:
            after_con.close()
        self.assertEqual(after, before)

    def test_downgrade_restores_exact_legacy_structure(self) -> None:
        writer = self.fresh_connection()
        engine.upgrade(writer)
        writer.close()

        down = self.fresh_connection()
        try:
            self.assertEqual(
                engine.downgrade(down, fail_index_once=True), self.variant
            )
        finally:
            down.close()

        con = self.fresh_connection()
        try:
            self.assertEqual(engine.detect_variant(con), self.variant)
            self.assertEqual(
                checks.columns_of(con), schema.legacy_columns(self.variant)
            )
            self.assertEqual(checks.row_count(con), self.total_rows)
            self.assertEqual(
                checks.master_sql(con, schema.EXPRESSION_INDEX),
                schema.EXPRESSION_INDEX_SQL,
            )
            self.assertEqual(
                checks.master_sql(con, schema.PLAIN_INDEX),
                schema.PLAIN_INDEX_SQL,
            )
            # NULL codes are restored, proving a lossless round trip.
            self.assertEqual(
                con.execute(
                    "SELECT count(*) FROM entries WHERE code IS NULL"
                ).fetchone()[0],
                self.expected_nulls,
            )
            self.assertIsNone(engine.get_origin(con))
            self.assert_no_temp_objects(con)
            self.assertTrue(
                checks.active_duplicate_rejected(con, "CD0000001")
            )
            self.assertTrue(checks.archived_duplicate_allowed(con, "DUPARC"))
            if self.variant == "b":
                self.assertEqual(
                    con.execute(
                        "SELECT legacy_alias FROM entries WHERE id=1"
                    ).fetchone()[0],
                    "alias-1",
                )
        finally:
            con.close()


class VariantAStructureTest(StructureCase):
    variant = "a"


class VariantBStructureTest(StructureCase):
    variant = "b"
