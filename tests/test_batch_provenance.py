"""Regression evidence for false consistency after SQLite batch recreates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import Column
from sqlalchemy import create_engine
from sqlalchemy import Integer
from sqlalchemy import Numeric
from sqlalchemy import Text

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.testing import eq_
from alembic.testing import is_true
from alembic.testing import TestBase
from alembic.testing.batch_provenance import audit_incomplete_migration
from alembic.testing.batch_provenance import audit_offline_sql
from alembic.testing.batch_provenance import audit_reopened_database
from alembic.testing.batch_provenance import install_update_journal
from alembic.testing.batch_provenance import PlanRecorder
from alembic.testing.batch_provenance import read_journal
from alembic.testing.batch_provenance import record_rebuilds
from alembic.testing.batch_provenance import sample_keys_by_modulus
from alembic.testing.fixtures import op_fixture


class _Ledger:
    """Two rebuilds whose final ``20.00`` values have different origins.

    ``basis_amount`` keeps ``legacy_amount``'s value through two renames, so
    row 1 is a direct copy.  Row 4's ``old_amount`` is rewritten to ``20.00``
    between rebuilds, so it shares the same final value as row 1 while
    coming from a new basis.  ``defaulted`` is added with a server default,
    so row 3 keeps the default and row 2 is rewritten to the same literal.
    Row 5's ``amount`` is text cast to numeric by the second rebuild, so it is
    derived.  Row 3 is an explicit NULL, and ``admin_note`` is added without a
    source or default so its NULL is "absent", not "explicit".
    """

    rows = 6

    def __init__(self, connection) -> None:
        self.connection = connection
        self.op = Operations(MigrationContext.configure(connection))

    def create(self, extra_rows: int = 0) -> None:
        self.connection.exec_driver_sql(
            "CREATE TABLE ledger ("
            "id INTEGER PRIMARY KEY, "
            "legacy_amount NUMERIC(10, 2), "
            "amount TEXT, "
            "defaulted NUMERIC(10, 2))"
        )
        self.connection.exec_driver_sql(
            "INSERT INTO ledger VALUES "
            "(1, 20.00, 'x', NULL), "
            "(2, 7.50, 'y', NULL), "
            "(3, NULL, 'z', NULL), "
            "(4, 4.00, 'w', NULL), "
            "(5, 1.00, '20.00', NULL), "
            "(6, 3.00, 'n', NULL)"
        )
        if extra_rows:
            self._bulk(self.rows + extra_rows)

    def _bulk(self, last_id: int) -> None:
        self.connection.exec_driver_sql(
            "WITH RECURSIVE n(x) AS (SELECT 7 UNION ALL "
            "SELECT x + 1 FROM n WHERE x < %d) "
            "INSERT INTO ledger (id, legacy_amount, amount, defaulted) "
            "SELECT x, "
            "CASE WHEN x %% 7 = 0 THEN 20.00 "
            "WHEN x %% 11 = 0 THEN NULL ELSE (x %% 100) + 0.25 END, "
            "'v', NULL FROM n" % last_id
        )

    def first_rebuild(self) -> None:
        with self.op.batch_alter_table("ledger") as batch:
            batch.alter_column(
                "legacy_amount", new_column_name="old_amount"
            )
            batch.add_column(
                Column("defaulted", Numeric(10, 2), server_default="20.00")
            )

    def second_rebuild(self) -> None:
        with self.op.batch_alter_table("ledger", recreate="always") as batch:
            batch.alter_column(
                "old_amount",
                new_column_name="basis_amount",
                type_=Numeric(10, 2),
            )
            batch.alter_column("amount", type_=Numeric(10, 2))
            batch.add_column(Column("admin_note", Text))


class BatchProvenanceTest(TestBase):
    __only_on__ = "sqlite"
    __backend__ = True

    def _trace(self, connection, keys: list[Any], fixture: _Ledger):
        first, _ = record_rebuilds(
            connection,
            fixture.first_rebuild,
            table="ledger",
            sample_keys=keys,
        )
        install_update_journal(
            connection,
            "ledger",
            ["old_amount", "defaulted"],
            phase="between rebuild 1 and 2",
        )
        connection.exec_driver_sql(
            "UPDATE ledger SET old_amount = 20.00 WHERE id = 4"
        )
        connection.exec_driver_sql(
            "UPDATE ledger SET defaulted = 20.00 WHERE id = 2"
        )
        journal, journal_rows = read_journal(connection, keys=keys)
        second, _ = record_rebuilds(
            connection,
            fixture.second_rebuild,
            table="ledger",
            sample_keys=keys,
            journal=journal,
        )
        return (
            first.advance(
                plans=second.plans,
                snapshots=second.snapshots,
                journal=journal,
                capture_reads=second.capture_reads,
            ),
            journal,
            journal_rows,
        )


class ThreeSourcesTest(BatchProvenanceTest):
    def test_same_value_three_origins(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        engine = create_engine("sqlite:///%s" % path)
        connection = engine.connect()
        try:
            fixture = _Ledger(connection)
            fixture.create()
            keys = [1, 2, 3, 4, 5, 6]
            trace, journal, journal_rows = self._trace(
                connection, keys, fixture
            )
            eq_(journal_rows, 2)
            eq_(
                sorted(
                    (event.key, event.old_value, event.new_value)
                    for event in journal
                ),
                [("2", "20", "20"), ("4", "4", "20")],
            )

            connection.commit()
            connection.close()
            engine.dispose()

            report = audit_reopened_database(path, trace)
            eq_(report.proof, "reopened_database")
            eq_(report.schema["basis_amount"], "NUMERIC(10, 2)")
            eq_(report.schema["amount"], "NUMERIC(10, 2)")
            eq_(report.schema["defaulted"], "NUMERIC(10, 2)")
            eq_(report.schema["admin_note"], "TEXT")

            copied = report.cell(1, "basis_amount")
            eq_(copied.value, 20)
            eq_(copied.origin, "copied")
            eq_(copied.source_column, "legacy_amount")
            eq_(
                copied.identity,
                ("legacy_amount", "old_amount", "basis_amount"),
            )
            eq_(copied.adopted_at, "before rebuild 1")

            same_value_new_basis = report.cell(4, "basis_amount")
            eq_(same_value_new_basis.value, 20)
            eq_(same_value_new_basis.origin, "rewritten")
            eq_(
                same_value_new_basis.adopted_at,
                "between rebuild 1 and 2",
            )
            eq_(
                same_value_new_basis.detail,
                "rewritten from 4 to 20 between rebuilds",
            )

            rewritten = report.cell(2, "defaulted")
            eq_(rewritten.value, 20)
            eq_(rewritten.origin, "rewritten")
            eq_(rewritten.adopted_at, "between rebuild 1 and 2")
            eq_(
                rewritten.detail,
                "an explicit UPDATE is recorded in the change journal",
            )

            defaulted = report.cell(3, "defaulted")
            eq_(defaulted.value, 20)
            eq_(defaulted.origin, "default")
            eq_(defaulted.adopted_at, "rebuild 1")
            eq_(
                defaulted.detail,
                "supplied by the new column default '20.00'",
            )

            derived = report.cell(5, "amount")
            eq_(derived.value, 20)
            eq_(derived.origin, "derived")
            eq_(derived.source_value, "20.00")
            eq_(derived.adopted_at, "rebuild 2")
            eq_(
                derived.detail,
                "computed by CAST(ledger.amount AS NUMERIC(10, 2)) "
                "AS amount",
            )

            explicit_null = report.cell(3, "basis_amount")
            eq_(explicit_null.value, None)
            eq_(explicit_null.origin, "explicit_null")
            eq_(explicit_null.source_column, "old_amount")
            eq_(
                explicit_null.identity,
                ("legacy_amount", "old_amount", "basis_amount"),
            )

            absent = report.cell(1, "admin_note")
            eq_(absent.value, None)
            eq_(absent.origin, "absent")
            eq_(absent.rebuild, None)

            eq_(report.unprovable, [])
        finally:
            connection.close()
            engine.dispose()

    def test_capture_reads_only_requested_keys(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        engine = create_engine("sqlite:///%s" % path)
        connection = engine.connect()
        try:
            fixture = _Ledger(connection)
            fixture.create()
            keys = [1, 2, 3]
            trace, _, _ = self._trace(connection, keys, fixture)
            connection.commit()
            connection.close()
            engine.dispose()
            report = audit_reopened_database(path, trace)
            eq_(report.reads["capture_rows"], 6)
            eq_(report.reads["product_rows"], 4)
            is_true(report.reads["rows"] < 5 * _Ledger.rows)
            eq_(len(report.findings), 3 * 5)
        finally:
            connection.close()
            engine.dispose()

    def test_json_round_trip_preserves_proof(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        json_path = str(tmp_path / "evidence.json")
        engine = create_engine("sqlite:///%s" % path)
        connection = engine.connect()
        try:
            fixture = _Ledger(connection)
            fixture.create()
            keys = [1, 2, 3, 4, 5]
            trace, _, _ = self._trace(connection, keys, fixture)
            connection.commit()
            connection.close()
            engine.dispose()
            trace.write(json_path)
            restored = type(trace).read(json_path)
            eq_(len(restored.plans), 2)
            eq_(
                [plan.to_dict() for plan in restored.plans],
                [plan.to_dict() for plan in trace.plans],
            )
            eq_(
                [event.to_dict() for event in restored.journal],
                [event.to_dict() for event in trace.journal],
            )
            report = audit_reopened_database(path, restored)
            eq_(report.cell(5, "amount").origin, "derived")
            report_path = str(tmp_path / "audit.json")
            report.write(report_path)
            payload = json.loads(Path(report_path).read_text())
            eq_(set(payload), {
                "proof", "table", "schema", "findings", "reads",
                "unprovable", "plans",
            })
        finally:
            connection.close()
            engine.dispose()


class LargeSampleTest(BatchProvenanceTest):
    def test_one_percent_budget_and_determinism(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        engine = create_engine("sqlite:///%s" % path)
        connection = engine.connect()
        try:
            fixture = _Ledger(connection)
            fixture.create(extra_rows=100_000 - _Ledger.rows)
            eq_(
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM ledger"
                ).scalar(),
                100_000,
            )
            keys = sample_keys_by_modulus(connection, "ledger", 100)
            eq_(len(keys), 1_000)
            eq_(keys, sample_keys_by_modulus(connection, "ledger", 100))

            trace, journal, _ = self._trace(connection, keys, fixture)
            connection.commit()
            connection.close()
            engine.dispose()

            report = audit_reopened_database(path, trace)
            eq_(report.proof, "reopened_database")
            eq_(len(report.findings), 1_000 * 5)
            eq_(
                sorted({finding.key for finding in report.findings}),
                sorted(str(key) for key in keys),
            )
            is_true(
                all(
                    len(report.for_key(key)) == 5 for key in keys
                )
            )
            eq_(
                report.reads["capture_rows"],
                2 * 1_000,
            )
            is_true(report.reads["product_rows"] <= 1_000 + 2)
            is_true(
                report.reads["rows"] < 100_000 / 10
            )

            verify_engine = create_engine("sqlite:///%s" % path)
            try:
                with verify_engine.connect() as verify:
                    same = sample_keys_by_modulus(
                        verify, "ledger", 100
                    )
            finally:
                verify_engine.dispose()
            eq_(same, keys)
        finally:
            connection.close()
            engine.dispose()


class OfflineSqlTest(BatchProvenanceTest):
    def test_offline_sql_proves_plan_not_product(self):
        from alembic import op
        from sqlalchemy import MetaData
        from sqlalchemy import Table

        context = op_fixture(dialect="sqlite", as_sql=True)
        table = Table(
            "ledger",
            MetaData(),
            Column("id", Integer, primary_key=True),
            Column("legacy_amount", Numeric(10, 2)),
            Column("amount", Text),
            Column("defaulted", Numeric(10, 2)),
        )
        with op.batch_alter_table(
            "ledger", copy_from=table, recreate="always"
        ) as batch:
            batch.alter_column(
                "legacy_amount", new_column_name="old_amount"
            )
            batch.add_column(
                Column("defaulted", Numeric(10, 2), server_default="20.00")
            )

        table2 = Table(
            "ledger",
            MetaData(),
            Column("id", Integer, primary_key=True),
            Column("old_amount", Numeric(10, 2)),
            Column("amount", Text),
            Column("defaulted", Numeric(10, 2)),
        )
        with op.batch_alter_table(
            "ledger", copy_from=table2, recreate="always"
        ) as batch:
            batch.alter_column("old_amount", new_column_name="basis_amount")
            batch.alter_column("amount", type_=Numeric(10, 2))

        sql = ";\n".join(context.get_buf().lines)
        source_rows = [
            (1, 20.00, "x", None),
            (2, 7.50, "y", None),
            (3, None, "z", None),
            (5, 1.00, "20.00", None),
        ]
        report = audit_offline_sql(
            sql,
            source_columns=["id", "old_amount", "amount", "defaulted"],
            source_rows=source_rows,
            keys=[1, 2, 3, 5],
        )
        eq_(report.proof, "offline_sql")
        eq_(
            report.unprovable,
            [
                "offline SQL proves the emitted plan, not values stored in a "
                "database"
            ],
        )
        eq_(report.cell(1, "basis_amount").origin, "copied")
        eq_(report.cell(3, "basis_amount").origin, "explicit_null")
        eq_(report.cell(5, "amount").origin, "derived")
        eq_(
            [plan.sequence for plan in report.plans],
            [1, 2],
        )


class IncompleteMigrationTest(BatchProvenanceTest):
    def test_temp_table_proves_only_the_insert(self, tmp_path):
        path = str(tmp_path / "ledger.db")
        engine = create_engine("sqlite:///%s" % path)
        connection = engine.connect()
        try:
            fixture = _Ledger(connection)
            fixture.create()
            keys = [1, 2, 3, 5]

            connection.exec_driver_sql(
                "CREATE TABLE _alembic_tmp_ledger ("
                "id INTEGER PRIMARY KEY, "
                "old_amount NUMERIC(10, 2), "
                "amount TEXT, "
                "defaulted NUMERIC(10, 2) DEFAULT '20.00')"
            )
            insert_sql = (
                "INSERT INTO _alembic_tmp_ledger "
                "(id, old_amount, amount, defaulted) "
                "SELECT ledger.id, ledger.legacy_amount, ledger.amount, "
                "ledger.defaulted FROM ledger"
            )
            recorder = PlanRecorder(
                connection,
                table="ledger",
                sample_keys=keys,
            )
            with recorder:
                connection.exec_driver_sql(insert_sql)
            trace = recorder.trace()
            eq_(len(trace.plans), 1)
            eq_(trace.plans[0].columns["defaulted"].default, "'20.00'")

            connection.commit()
            connection.close()
            engine.dispose()

            report = audit_incomplete_migration(path, trace, keys=keys)
            eq_(report.proof, "incomplete_migration")
            eq_(report.table, "_alembic_tmp_ledger")
            eq_(
                report.unprovable,
                [
                    "only the temporary table is proven; the final table was "
                    "not produced"
                ],
            )
            eq_(report.cell(1, "old_amount").origin, "copied")
            eq_(report.cell(3, "old_amount").origin, "explicit_null")
            is_true(len(report.findings) > 0)
        finally:
            connection.close()
            engine.dispose()
