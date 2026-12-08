"""SQLite batch-mode regressions for server default history.

Two independent migration histories add the same columns to the same table
and then correct the column defaults more than once (a string default, a
numeric zero default and a SQL expression default).  The histories differ
only in how the columns are first introduced:

* ``native_add`` uses the plain ``ALTER TABLE ADD COLUMN`` form, which does
  not rebuild the table;
* ``batch_add`` introduces them inside ``batch_alter_table`` with
  ``recreate="always"``, i.e. a full move-and-copy rebuild.

Both histories must land on identical, independently derived database
state.  The tests work against real on-disk SQLite databases and reopen
the files with a standalone ``sqlite3`` connection so that the observations
do not share any connection state with the migration runner.

"""

import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import textwrap

from sqlalchemy import Column
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import Integer
from sqlalchemy import String
from sqlalchemy import text
from sqlalchemy.engine import Engine

from alembic import command
from alembic import testing
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.testing import eq_
from alembic.testing import is_false
from alembic.testing import is_true
from alembic.testing import TestBase

TABLE = "widget"
LARGE_TABLE = "big_table"
N_LARGE_ROWS = 100_000

# (status default, level default) as exposed by PRAGMA table_info; string
# literals are stored quoted while expression defaults are unparenthesized
DEFAULTS_AT_REVISION = {
    "02_add_columns": ("'init'", "'5'"),
    "03_zero_defaults": ("'0'", "'0'"),
    "04_expression_defaults": ("abs(-7)", "abs(-6)"),
}


def _write_revision(
    versions_dir,
    filename,
    revision,
    down_revision,
    upgrade_body,
    downgrade_body,
):
    content = (
        f"revision = {revision!r}\n"
        f"down_revision = {down_revision!r}\n"
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        "def upgrade():\n"
        + textwrap.indent(textwrap.dedent(upgrade_body), "    ")
        + "\n\ndef downgrade():\n"
        + textwrap.indent(textwrap.dedent(downgrade_body), "    ")
        + "\n"
    )
    (versions_dir / filename).write_text(content)


def _build_project(root, database_path, add_via_batch):
    """Materialize a complete on-disk migration environment."""

    root = Path(root)
    versions_dir = root / "versions"
    versions_dir.mkdir(parents=True)
    url = "sqlite:///" + str(database_path)

    (root / "alembic.ini").write_text(
        "[alembic]\n"
        f"script_location = {root}\n"
        f"sqlalchemy.url = {url}\n"
    )
    (root / "script.py.mako").write_text("")
    (root / "env.py").write_text(
        textwrap.dedent(
            """\
            from alembic import context
            from sqlalchemy import engine_from_config
            from sqlalchemy import event

            config = context.config
            engine = engine_from_config(
                config.get_section(config.config_ini_section),
                prefix="sqlalchemy.",
            )


            @event.listens_for(engine, "connect")
            def _sqlite_pragmas(dbapi_connection, connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA wal_autocheckpoint=0")
                cursor.close()


            with engine.connect() as connection:
                context.configure(connection=connection)
                with context.begin_transaction():
                    context.run_migrations()

            engine.dispose()
            """
        )
    )

    _write_revision(
        versions_dir,
        "01_base.py",
        "01_base",
        None,
        """\
        op.create_table(
            "widget",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(40), nullable=False),
            sa.Column("code", sa.String(16)),
            sa.Column("note", sa.String(20), server_default="n0"),
            sa.CheckConstraint(
                "length(name) >= 1", name="ck_widget_name"
            ),
            sa.UniqueConstraint("code", name="uq_widget_code"),
        )
        op.execute(
            "INSERT INTO widget(name, code) VALUES ('alpha', 'A')"
        )
        op.execute(
            "INSERT INTO widget(name, code) VALUES ('beta', 'B')"
        )
        """,
        "op.drop_table('widget')\n",
    )

    if add_via_batch:
        add_up = """\
        with op.batch_alter_table(
            "widget", recreate="always"
        ) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "status", sa.String(20), server_default="init"
                )
            )
            batch_op.add_column(
                sa.Column("level", sa.Integer, server_default="5")
            )
        """
        add_down = """\
        with op.batch_alter_table(
            "widget", recreate="always"
        ) as batch_op:
            batch_op.drop_column("status")
            batch_op.drop_column("level")
        """
    else:
        add_up = """\
        op.add_column(
            "widget",
            sa.Column(
                "status", sa.String(20), server_default="init"
            ),
        )
        op.add_column(
            "widget",
            sa.Column("level", sa.Integer, server_default="5"),
        )
        """
        add_down = """\
        op.drop_column("widget", "status")
        op.drop_column("widget", "level")
        """

    _write_revision(
        versions_dir,
        "02_add_columns.py",
        "02_add_columns",
        "01_base",
        add_up,
        add_down,
    )

    _write_revision(
        versions_dir,
        "03_zero_defaults.py",
        "03_zero_defaults",
        "02_add_columns",
        """\
        with op.batch_alter_table("widget") as batch_op:
            batch_op.alter_column(
                "status",
                existing_type=sa.String(20),
                existing_server_default="init",
                server_default="0",
            )
            batch_op.alter_column(
                "level",
                existing_type=sa.Integer,
                existing_server_default="5",
                server_default="0",
            )
        """,
        """\
        with op.batch_alter_table("widget") as batch_op:
            batch_op.alter_column(
                "status",
                existing_type=sa.String(20),
                existing_server_default="0",
                server_default="init",
            )
            batch_op.alter_column(
                "level",
                existing_type=sa.Integer,
                existing_server_default="0",
                server_default="5",
            )
        """,
    )

    _write_revision(
        versions_dir,
        "04_expression_defaults.py",
        "04_expression_defaults",
        "03_zero_defaults",
        """\
        with op.batch_alter_table("widget") as batch_op:
            batch_op.alter_column(
                "status",
                existing_type=sa.String(20),
                existing_server_default="0",
                server_default=sa.text("(abs(-7))"),
            )
            batch_op.alter_column(
                "level",
                existing_type=sa.Integer,
                existing_server_default="0",
                server_default=sa.text("(abs(-6))"),
            )
        """,
        """\
        with op.batch_alter_table("widget") as batch_op:
            batch_op.alter_column(
                "status",
                existing_type=sa.String(20),
                existing_server_default="(abs(-7))",
                server_default="0",
            )
            batch_op.alter_column(
                "level",
                existing_type=sa.Integer,
                existing_server_default="(abs(-6))",
                server_default="0",
            )
        """,
    )

    return Config(str(root / "alembic.ini"))


def _raw_connect(database_path):
    """Open the database file without SQLAlchemy or Alembic involved."""

    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA wal_autocheckpoint=0")
    return connection


def _snapshot(database_path, table=TABLE):
    connection = _raw_connect(database_path)
    try:
        pragma = connection.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
        if not pragma:
            # the table has been dropped (e.g. full downgrade to base)
            return {
                "columns": [],
                "pragma": [],
                "rows": [],
                "master": None,
                "indexes": [],
            }
        columns = [row[1] for row in pragma]
        rows = connection.execute(
            f"SELECT {', '.join(columns)} FROM {table} ORDER BY id"
        ).fetchall()
        master = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name=?",
            (table,),
        ).fetchone()[0]
        indexes = connection.execute(
            f"PRAGMA index_list({table})"
        ).fetchall()
        return {
            "columns": columns,
            "pragma": pragma,
            "rows": rows,
            "master": master,
            "indexes": indexes,
        }
    finally:
        connection.close()


def _column_pragma(snapshot, column_name):
    for row in snapshot["pragma"]:
        if row[1] == column_name:
            return row
    raise AssertionError(f"column {column_name!r} not present")


def _alembic_versions(database_path):
    """Revision rows written by the real command stack, read directly."""

    connection = _raw_connect(database_path)
    try:
        return [
            row[0]
            for row in connection.execute(
                "SELECT version_num FROM alembic_version "
                "ORDER BY version_num"
            )
        ]
    finally:
        connection.close()


def _defaults(snapshot):
    status = _column_pragma(snapshot, "status")[4]
    level = _column_pragma(snapshot, "level")[4]
    return status, level


def _checksum(database_path, table):
    connection = _raw_connect(database_path)
    try:
        return connection.execute(
            f"SELECT count(*), "
            f"coalesce(sum(length(coalesce(CAST(a AS TEXT), ''))), 0), "
            f"coalesce(sum(b), 0) FROM {table}"
        ).fetchone()
    finally:
        connection.close()


class _ProjectDirectory:
    def __init__(self, add_via_batch):
        self.add_via_batch = add_via_batch
        self.tempdir = None
        self.database_path = None
        self.config = None

    def __enter__(self):
        self.tempdir = tempfile.mkdtemp(prefix="alembic_batch_defaults_")
        self.database_path = os.path.join(self.tempdir, "application.db")
        self.config = _build_project(
            self.tempdir, self.database_path, self.add_via_batch
        )
        return self

    def __exit__(self, *exc_info):
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def upgrade(self, revision="head"):
        command.upgrade(self.config, revision)

    def downgrade(self, revision):
        command.downgrade(self.config, revision)

    def snapshot(self):
        return _snapshot(self.database_path)


class SQLiteBatchDefaultHistoryTest(TestBase):
    __only_on__ = "sqlite"

    @testing.combinations(
        ("native_add", False),
        ("batch_add", True),
        argnames="path_name,add_via_batch",
    )
    def test_old_rows_survive_each_default_correction(
        self, path_name, add_via_batch
    ):
        with _ProjectDirectory(add_via_batch) as project:
            project.upgrade("02_add_columns")
            eq_(
                _alembic_versions(project.database_path),
                ["02_add_columns"],
            )

            snapshot = project.snapshot()
            eq_(_defaults(snapshot), DEFAULTS_AT_REVISION["02_add_columns"])
            # rows written before the column existed keep the add-time
            # default rather than any value introduced later
            eq_(
                snapshot["rows"],
                [
                    (1, "alpha", "A", "n0", "init", 5),
                    (2, "beta", "B", "n0", "init", 5),
                ],
            )

            # first writes after the column exists: default omitted, an
            # explicit NULL, and an explicit value stay distinguishable
            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('omit', 'O')"
            )
            connection.execute(
                "INSERT INTO widget(name, code, status, level) "
                "VALUES ('nullrow', 'N', NULL, NULL)"
            )
            connection.execute(
                "INSERT INTO widget(name, code, status, level) "
                "VALUES ('manual', 'M', 'm9', 99)"
            )
            connection.commit()
            connection.close()

            project.upgrade("03_zero_defaults")
            snapshot = project.snapshot()
            eq_(
                _defaults(snapshot),
                DEFAULTS_AT_REVISION["03_zero_defaults"],
            )
            eq_(
                snapshot["rows"],
                [
                    (1, "alpha", "A", "n0", "init", 5),
                    (2, "beta", "B", "n0", "init", 5),
                    (3, "omit", "O", "n0", "init", 5),
                    (4, "nullrow", "N", "n0", None, None),
                    (5, "manual", "M", "n0", "m9", 99),
                ],
            )

            project.upgrade("04_expression_defaults")
            eq_(
                _alembic_versions(project.database_path),
                ["04_expression_defaults"],
            )
            snapshot = project.snapshot()
            eq_(
                _defaults(snapshot),
                DEFAULTS_AT_REVISION["04_expression_defaults"],
            )
            # the brand new expression default must not be backfilled into
            # any previously stored value, explicit NULLs included
            eq_(
                snapshot["rows"],
                [
                    (1, "alpha", "A", "n0", "init", 5),
                    (2, "beta", "B", "n0", "init", 5),
                    (3, "omit", "O", "n0", "init", 5),
                    (4, "nullrow", "N", "n0", None, None),
                    (5, "manual", "M", "n0", "m9", 99),
                ],
            )

    @testing.combinations(
        ("native_add", False),
        ("batch_add", True),
        argnames="path_name,add_via_batch",
    )
    def test_new_inserts_use_the_current_default_only(
        self, path_name, add_via_batch
    ):
        with _ProjectDirectory(add_via_batch) as project:
            project.upgrade("head")

            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('head_omit', 'H')"
            )
            connection.execute(
                "INSERT INTO widget(name, code, status, level) "
                "VALUES ('head_null', 'X', NULL, NULL)"
            )
            connection.execute(
                "INSERT INTO widget(name, code, status, level) "
                "VALUES ('head_manual', 'Y', 'm8', 88)"
            )
            connection.commit()
            connection.close()

            snapshot = project.snapshot()
            eq_(
                snapshot["rows"][-3:],
                [
                    (3, "head_omit", "H", "n0", "7", 6),
                    (4, "head_null", "X", "n0", None, None),
                    (5, "head_manual", "Y", "n0", "m8", 88),
                ],
            )

    @testing.combinations(
        ("native_add", False),
        ("batch_add", True),
        argnames="path_name,add_via_batch",
    )
    def test_types_nullability_constraints_and_indexes(
        self, path_name, add_via_batch
    ):
        with _ProjectDirectory(add_via_batch) as project:
            project.upgrade("head")
            snapshot = project.snapshot()

            pragma = {row[1]: row for row in snapshot["pragma"]}
            eq_(
                list(pragma),
                ["id", "name", "code", "note", "status", "level"],
            )
            # type affinity, NOT NULL flag and primary key position
            eq_(pragma["id"][2], "INTEGER")
            is_true(pragma["id"][5])
            is_true(pragma["name"][3])
            eq_(pragma["name"][2], "VARCHAR(40)")
            is_false(pragma["status"][3])
            is_false(pragma["level"][3])
            eq_(pragma["status"][2], "VARCHAR(20)")
            eq_(pragma["level"][2], "INTEGER")

            # named CHECK and UNIQUE constraints survive the rebuilds
            is_true("ck_widget_name" in snapshot["master"])
            is_true("uq_widget_code" in snapshot["master"])
            unique_indexes = [
                row for row in snapshot["indexes"] if row[2] == 1
            ]
            eq_(len(unique_indexes), 1)

    @testing.combinations(
        ("native_add", False),
        ("batch_add", True),
        argnames="path_name,add_via_batch",
    )
    def test_downgrade_restores_defaults_rows_and_schema(
        self, path_name, add_via_batch
    ):
        with _ProjectDirectory(add_via_batch) as project:
            project.upgrade("head")

            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('head_omit', 'H')"
            )
            connection.execute(
                "INSERT INTO widget(name, code, status, level) "
                "VALUES ('head_null', 'X', NULL, NULL)"
            )
            connection.commit()
            connection.close()

            project.downgrade("03_zero_defaults")
            eq_(
                _alembic_versions(project.database_path),
                ["03_zero_defaults"],
            )
            snapshot = project.snapshot()
            eq_(_defaults(snapshot), ("'0'", "'0'"))
            eq_(_column_pragma(snapshot, "status")[2], "VARCHAR(20)")
            eq_(_column_pragma(snapshot, "level")[2], "INTEGER")

            # the restored default is active for new writes, and stored
            # values remain untouched
            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('down_omit', 'D')"
            )
            connection.commit()
            connection.close()
            snapshot = project.snapshot()
            eq_(
                snapshot["rows"][-1],
                (5, "down_omit", "D", "n0", "0", 0),
            )
            eq_(
                [
                    row
                    for row in snapshot["rows"]
                    if row[1] == "head_null"
                ],
                [(4, "head_null", "X", "n0", None, None)],
            )

            project.downgrade("02_add_columns")
            eq_(
                _alembic_versions(project.database_path),
                ["02_add_columns"],
            )
            snapshot = project.snapshot()
            eq_(_defaults(snapshot), ("'init'", "'5'"))
            # types, named constraints and the unique index are still
            # intact after rolling the column defaults all the way back
            eq_(_column_pragma(snapshot, "status")[2], "VARCHAR(20)")
            eq_(_column_pragma(snapshot, "level")[2], "INTEGER")
            is_true("ck_widget_name" in snapshot["master"])
            is_true("uq_widget_code" in snapshot["master"])
            eq_(
                len([row for row in snapshot["indexes"] if row[2] == 1]),
                1,
            )
            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('base_omit', 'Z')"
            )
            connection.commit()
            connection.close()
            snapshot = project.snapshot()
            eq_(
                snapshot["rows"][-1],
                (6, "base_omit", "Z", "n0", "init", 5),
            )

            project.downgrade("base")
            eq_(_alembic_versions(project.database_path), [])
            snapshot = project.snapshot()
            # downgrading past the base revision drops the table entirely
            eq_(snapshot["columns"], [])
            eq_(snapshot["rows"], [])
            is_false(snapshot["master"])

            # upgrade again: the schema is rebuilt and the expression
            # defaults are back in force for fresh writes
            project.upgrade("head")
            snapshot = project.snapshot()
            eq_(
                snapshot["columns"],
                ["id", "name", "code", "note", "status", "level"],
            )
            eq_(
                _defaults(snapshot),
                DEFAULTS_AT_REVISION["04_expression_defaults"],
            )
            is_true("ck_widget_name" in snapshot["master"])
            connection = _raw_connect(project.database_path)
            connection.execute(
                "INSERT INTO widget(name, code) VALUES ('reup_omit', 'U')"
            )
            connection.commit()
            connection.close()
            snapshot = project.snapshot()
            eq_(
                snapshot["rows"][-1],
                (3, "reup_omit", "U", "n0", "7", 6),
            )

    @testing.combinations(
        ("native_add", False),
        ("batch_add", True),
        argnames="path_name,add_via_batch",
    )
    def test_reopen_reupgrade_and_repeat_observations(
        self, path_name, add_via_batch
    ):
        with _ProjectDirectory(add_via_batch) as project:
            first_head_pragma = None
            for cycle in range(2):
                project.upgrade("head")
                eq_(
                    _alembic_versions(project.database_path),
                    ["04_expression_defaults"],
                )
                head_snapshot = project.snapshot()
                if first_head_pragma is None:
                    first_head_pragma = head_snapshot["pragma"]
                else:
                    # the second upgrade rebuilds exactly the same
                    # structure as the first one did
                    eq_(head_snapshot["pragma"], first_head_pragma)
                    eq_(
                        _defaults(head_snapshot),
                        DEFAULTS_AT_REVISION["04_expression_defaults"],
                    )

                # reopen through an independent SQLAlchemy engine and write
                # again; the expression defaults must still be in force
                engine = create_engine(
                    "sqlite:///" + project.database_path
                )
                try:
                    with engine.begin() as connection:
                        connection.execute(
                            text(
                                "INSERT INTO widget(name, code) "
                                "VALUES ('reopen', :code)"
                            ),
                            {"code": f"R{cycle}"},
                        )
                finally:
                    engine.dispose()
                head_snapshot = project.snapshot()
                eq_(head_snapshot["rows"][-1][4:], ("7", 6))

                # roll all the way back; the base revision drops the table
                project.downgrade("base")
                base_snapshot = project.snapshot()
                eq_(base_snapshot["columns"], [])
                eq_(base_snapshot["rows"], [])

            # one final upgrade leaves a usable table with the head schema
            project.upgrade("head")
            eq_(
                _alembic_versions(project.database_path),
                ["04_expression_defaults"],
            )
            head_snapshot = project.snapshot()
            eq_(
                head_snapshot["columns"],
                ["id", "name", "code", "note", "status", "level"],
            )
            eq_(
                _defaults(head_snapshot),
                DEFAULTS_AT_REVISION["04_expression_defaults"],
            )
            eq_(
                head_snapshot["rows"],
                [
                    (1, "alpha", "A", "n0", "init", 5),
                    (2, "beta", "B", "n0", "init", 5),
                ],
            )

    def test_both_histories_reach_identical_state(self):
        with (
            _ProjectDirectory(False) as native,
            _ProjectDirectory(True) as batched,
        ):
            native.upgrade("head")
            batched.upgrade("head")

            native_snapshot = native.snapshot()
            batched_snapshot = batched.snapshot()

            # PRAGMA-level structure: names, affinity, nullability,
            # defaults and primary key placement agree regardless of path
            eq_(native_snapshot["pragma"], batched_snapshot["pragma"])
            eq_(native_snapshot["rows"], batched_snapshot["rows"])
            eq_(
                [row[:3] for row in native_snapshot["indexes"]],
                [row[:3] for row in batched_snapshot["indexes"]],
            )
            for snapshot in (native_snapshot, batched_snapshot):
                is_true("ck_widget_name" in snapshot["master"])
                is_true("uq_widget_code" in snapshot["master"])


class _WalPageMeasure:
    """Count pages actually written to the WAL by migration steps."""

    def __init__(self, database_path):
        self.database_path = database_path
        # the sentinel connection keeps the WAL file alive while the
        # migration engine opens and closes its own connections
        self.sentinel = sqlite3.connect(database_path)
        self.sentinel.execute("PRAGMA journal_mode=WAL")
        self.sentinel.execute("PRAGMA wal_autocheckpoint=0")
        self.page_size = self.sentinel.execute(
            "PRAGMA page_size"
        ).fetchone()[0]

    def engine(self):
        engine = create_engine("sqlite:///" + self.database_path)

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA wal_autocheckpoint=0")
            cursor.close()

        return engine

    def checkpoint_truncate(self):
        self.sentinel.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    @property
    def table_pages(self):
        return self.sentinel.execute("PRAGMA page_count").fetchone()[0]

    def wal_pages(self):
        return os.path.getsize(
            self.database_path + "-wal"
        ) // self.page_size

    def close(self):
        self.sentinel.close()


def _seed_large_table(database_path):
    engine = create_engine("sqlite:///" + database_path)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA wal_autocheckpoint=0")
        cursor.close()

    connection = engine.connect()
    operations = Operations(MigrationContext.configure(connection))
    with connection.begin():
        operations.create_table(
            LARGE_TABLE,
            Column("id", Integer, primary_key=True),
            Column("a", String(30)),
            Column("b", Integer),
        )
        rows = []
        for index in range(N_LARGE_ROWS):
            if index % 3 == 0:
                # deliberately mixed storage classes inside both columns
                rows.append((index, str(index)))
            elif index % 3 == 1:
                rows.append((f"text{index}", None))
            else:
                rows.append((f"value{index}", index))
        connection.execute(
            text(
                f"INSERT INTO {LARGE_TABLE}(a, b) "
                "VALUES (:a, :b)"
            ),
            [{"a": a, "b": b} for a, b in rows],
        )
    connection.close()
    engine.dispose()


def _run_default_correction(engine, captured):
    """One batch recreate correcting defaults on two columns.

    The corrections touch no stored value; they still force the standard
    move-and-copy table rebuild.
    """

    # execution events must be registered on the Engine to observe DDL
    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, params, context, executemany):
        captured.append(statement)

    connection = engine.connect()
    operations = Operations(MigrationContext.configure(connection))
    with connection.begin():
        with operations.batch_alter_table(LARGE_TABLE) as batch_op:
            batch_op.alter_column(
                "a",
                existing_type=String(30),
                existing_server_default=None,
                server_default="z",
            )
            batch_op.alter_column(
                "b",
                existing_type=Integer,
                existing_server_default=None,
                server_default="0",
            )
    connection.close()


def _count_recreate_statements(captured):
    return len(
        [
            statement
            for statement in captured
            if statement.lstrip()
            .upper()
            .startswith("CREATE TABLE _ALEMBIC_TMP_")
        ]
    )


class SQLiteBatchRecreatePageWriteTest(TestBase):
    __only_on__ = "sqlite"

    def _measure(self, number_of_recreations):
        tempdir = tempfile.mkdtemp(prefix="alembic_batch_pages_")
        database_path = os.path.join(tempdir, "large.db")
        try:
            _seed_large_table(database_path)
            measure = _WalPageMeasure(database_path)
            measure.checkpoint_truncate()
            table_pages = measure.table_pages
            before = _checksum(database_path, LARGE_TABLE)

            captured = []
            measure.checkpoint_truncate()
            eq_(measure.wal_pages(), 0)
            for _ in range(number_of_recreations):
                engine = measure.engine()
                _run_default_correction(engine, captured)
                engine.dispose()
            written_pages = measure.wal_pages()

            after = _checksum(database_path, LARGE_TABLE)
            measure.close()
            return (
                table_pages,
                written_pages,
                _count_recreate_statements(captured),
                before,
                after,
            )
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    def test_single_recreate_within_twice_rebuild_budget(self):
        (
            table_pages,
            written_pages,
            recreate_count,
            before,
            after,
        ) = self._measure(1)

        eq_(recreate_count, 1)
        eq_(before, after)
        # a full move-and-copy writes roughly one table's worth of pages;
        # two full rebuilds are the upper bound allowed here
        is_true(written_pages <= 2 * table_pages)
        # sanity check: a real copy writes a substantial share of the pages
        is_true(written_pages > table_pages // 2)

    def test_redundant_extra_recreate_exceeds_budget_with_equal_values(
        self,
    ):
        (
            table_pages,
            single_pages,
            single_count,
            single_before,
            single_after,
        ) = self._measure(1)
        (
            _,
            double_pages,
            double_count,
            double_before,
            double_after,
        ) = self._measure(2)

        # the defective version performs an additional whole-table copy
        eq_(single_count, 1)
        eq_(double_count, 2)
        # yet every stored value is equivalent afterwards in both cases,
        # which is exactly the signature of a redundant rebuild
        eq_(single_before, single_after)
        eq_(double_before, double_after)
        # the extra copy roughly doubles the real page writes and cannot
        # fit inside the single-rebuild budget
        is_true(double_pages > single_pages * 1.9)
        is_true(single_pages <= 2 * table_pages)
        is_true(double_pages > 2 * table_pages)


class SQLiteBatchRecreateCountTest(TestBase):
    __only_on__ = "sqlite"

    @testing.combinations(
        ("native_add", False, 0),
        ("batch_add", True, 1),
        argnames="path_name,add_via_batch,expected_add_recreates",
    )
    def test_recreate_count_per_history_step(
        self, path_name, add_via_batch, expected_add_recreates
    ):
        tempdir = tempfile.mkdtemp(prefix="alembic_batch_count_")
        database_path = os.path.join(tempdir, "count.db")
        project_root = Path(tempdir) / "migrations"
        config = _build_project(
            project_root, database_path, add_via_batch
        )
        captured = []

        def _capture(
            conn, cursor, statement, params, context, executemany
        ):
            captured.append(statement)

        event.listen(Engine, "before_cursor_execute", _capture)
        try:
            command.upgrade(config, "02_add_columns")
            eq_(
                _count_recreate_statements(captured),
                expected_add_recreates,
            )

            command.upgrade(config, "03_zero_defaults")
            command.upgrade(config, "04_expression_defaults")
            eq_(
                _alembic_versions(database_path),
                ["04_expression_defaults"],
            )
            # each default correction is one genuine rebuild; the native
            # path never rebuilt just to add the columns
            eq_(
                _count_recreate_statements(captured),
                expected_add_recreates + 2,
            )
            snapshot = _snapshot(database_path)
        finally:
            event.remove(Engine, "before_cursor_execute", _capture)
            shutil.rmtree(tempdir, ignore_errors=True)

        eq_(
            snapshot["rows"],
            [
                (1, "alpha", "A", "n0", "init", 5),
                (2, "beta", "B", "n0", "init", 5),
            ],
        )
        eq_(
            _defaults(snapshot),
            DEFAULTS_AT_REVISION["04_expression_defaults"],
        )
