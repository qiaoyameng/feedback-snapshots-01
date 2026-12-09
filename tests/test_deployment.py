import os

from sqlalchemy import create_engine
from sqlalchemy import inspect
from sqlalchemy import text

from alembic import command
from alembic import util
from alembic.runtime.deployment import clear_reflection_cache
from alembic.runtime.deployment import diagnose_deployment
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.testing import assert_raises_message
from alembic.testing import eq_
from alembic.testing.env import _get_staging_directory
from alembic.testing.env import _sqlite_testing_config
from alembic.testing.env import clear_staging_env
from alembic.testing.env import env_file_fixture
from alembic.testing.env import staging_env
from alembic.testing.env import write_script
from alembic.testing.fixtures import TestBase


REVISION_TEMPLATE = '''"""%(doc)s"""
revision = %(revision)r
down_revision = %(down)r
branch_labels = %(branch)r
depends_on = %(depends_on)r

from alembic import op
import sqlalchemy as sa


def upgrade():
%(upgrade)s


def downgrade():
    pass
'''


class DeploymentFixture(TestBase):
    def setUp(self):
        self.env = staging_env()
        self.cfg = _sqlite_testing_config()
        self.script = ScriptDirectory.from_config(self.cfg)
        clear_reflection_cache()

    def tearDown(self):
        clear_staging_env()
        clear_reflection_cache()

    def _rev(
        self,
        revision,
        down=None,
        branch=None,
        depends_on=None,
        upgrade="pass",
        doc="revision",
        splice=False,
    ):
        self.env.generate_revision(
            revision,
            doc,
            head=down or "base",
            splice=splice,
            refresh=True,
        )
        self.script = ScriptDirectory.from_config(self.cfg)
        write_script(
            self.env,
            revision,
            REVISION_TEMPLATE
            % {
                "doc": doc,
                "revision": revision,
                "down": down,
                "branch": (branch,) if branch else None,
                "depends_on": (depends_on,) if depends_on else None,
                "upgrade": upgrade,
            },
        )
        return self.script.get_revision(revision)

    def _engine(self, tables=()):
        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            for statement in tables:
                conn.execute(text(statement))
        return engine

    def _context(self, engine, heads=()):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS alembic_version "
                    "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                )
            )
            existing = {
                row[0]
                for row in conn.execute(
                    text("SELECT version_num FROM alembic_version")
                )
            }
            for head in heads:
                if head not in existing:
                    conn.execute(
                        text("INSERT INTO alembic_version VALUES (:h)"),
                        {"h": head},
                    )
        return MigrationContext.configure(connection=engine.connect())

    def _diag(self, engine, heads=(), **kw):
        context = self._context(engine, heads)
        return diagnose_deployment(self.script, context, **kw)

    @staticmethod
    def _create(table, *columns):
        cols = ", ".join(columns)
        return f"CREATE TABLE {table} ({cols})"


class ReadOnlyTest(DeploymentFixture):
    def test_missing_version_table_is_not_created(self):
        self._rev(
            "a1",
            upgrade="    op.create_table('a1', "
            "sa.Column('id', sa.Integer(), primary_key=True))",
        )
        engine = self._engine([])
        context = MigrationContext.configure(connection=engine.connect())
        diagnosis = diagnose_deployment(
            self.script, context, branch="a1"
        )
        with engine.connect() as conn:
            assert (
                "alembic_version"
                not in inspect(conn).get_table_names()
            )
        eq_(diagnosis.recorded_heads, ())
        eq_(diagnosis.status, "resumable")

    def test_manual_structure_is_left_untouched(self):
        self._rev(
            "a1",
            upgrade="    op.create_table('a1', "
            "sa.Column('id', sa.Integer(), primary_key=True))",
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
            ]
        )
        before = set(inspect(engine).get_table_names())
        context = MigrationContext.configure(connection=engine.connect())
        diagnose_deployment(self.script, context, branch="a1")
        with engine.connect() as conn:
            eq_(
                set(inspect(conn).get_table_names()),
                before,
            )
            eq_(
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchall(),
                [],
            )


class ReadyTest(DeploymentFixture):
    def test_single_branch_ready(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        engine = self._engine([self._create("a1", "id INTEGER PRIMARY KEY")])
        diagnosis = self._diag(engine, heads=("a1",), branch="a1")
        eq_(diagnosis.recorded_heads, ("a1",))
        eq_(diagnosis.status, "ready")
        assert diagnosis.ready
        eq_(diagnosis.missing_proofs, ())
        eq_(diagnosis.plan.steps, ())

    def test_single_branch_resumable(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            ]
        )
        diagnosis = self._diag(engine, branch="a1")
        eq_(diagnosis.status, "resumable")
        eq_(diagnosis.plan.steps, ("a1",))
        assert diagnosis.plan.preserves_data
        assert diagnosis.plan.adoptable

    def test_rerun_is_reopenable(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            ]
        )
        first = self._diag(engine, heads=("a1",), branch="a1")
        second = self._diag(engine, heads=(), branch="a1")
        eq_(first.fingerprint, second.fingerprint)
        eq_(first.status, second.status)
        eq_(first.plan, second.plan)


class MidBranchTest(DeploymentFixture):
    def test_branch_stopped_in_the_middle(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "a2",
            down="a1",
            upgrade=(
                "    op.add_column("
                "'a1', sa.Column('extra', sa.Integer()))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY, extra INTEGER)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine, branch="a1")
        eq_(diagnosis.recorded_heads, ("a1",))
        eq_(diagnosis.status, "pending")
        eq_(diagnosis.resumable_revisions, ())
        eq_(diagnosis.plan.steps, ())
        assert diagnosis.pending_revisions[0].revision == "a2"
        assert "structure is already present" in (
            diagnosis.pending_revisions[0].reason
        )

    def test_missing_column_is_missing_proof(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True), "
                "sa.Column('code', sa.String(10)))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine, branch="a1")
        eq_(diagnosis.status, "blocked")
        assert not diagnosis.ready
        eq_(
            [proof.kind for proof in diagnosis.missing_proofs], ["column"]
        )
        eq_(
            [proof.target for proof in diagnosis.missing_proofs],
            ["a1.code"],
        )


class ForkedBranchesTest(DeploymentFixture):
    def _graph(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "a2",
            down="a1",
            upgrade="    op.add_column('a1', sa.Column('a2', sa.Integer()))",
        )
        self._rev(
            "b1",
            down="a1",
            upgrade=(
                "    op.create_table('b1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
            splice=True,
        )
        self._rev(
            "c1",
            branch="c",
            upgrade=(
                "    op.create_table('c1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b2",
            down="b1",
            depends_on="c1",
            upgrade=(
                "    op.add_column('b1', sa.Column('c_ref', sa.Integer()))"
            ),
        )

    def test_only_one_site_has_side_branch_structure(self):
        self._graph()
        good = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY, a2 INTEGER)",
                "CREATE TABLE b1 (id INTEGER PRIMARY KEY, c_ref INTEGER)",
                "CREATE TABLE c1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a2')",
            ]
        )
        # the second site has the same table and column names, patched by
        # hand, but no version table entries signing off the side branch
        patched = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY, a2 INTEGER)",
                "CREATE TABLE b1 (id INTEGER PRIMARY KEY, c_ref INTEGER)",
                "CREATE TABLE c1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a2')",
            ]
        )
        good_diag = self._diag(good)
        patched_diag = self._diag(patched)
        eq_(good_diag.recorded_heads, ("a2",))
        eq_(patched_diag.recorded_heads, ("a2",))
        # both report the same revision head, but the side branch cannot
        # be adopted from either database
        assert all(
            step not in ("b1", "b2", "c1")
            for step in good_diag.plan.steps
        )
        assert all(
            step not in ("b1", "b2", "c1")
            for step in patched_diag.plan.steps
        )
        eq_(
            {pending.revision for pending in good_diag.pending_revisions},
            {"b1", "b2", "c1"},
        )
        eq_(
            {pending.revision for pending in patched_diag.pending_revisions},
            {"b1", "b2", "c1"},
        )
        eq_(good_diag.plan.steps, ())
        eq_(patched_diag.plan.steps, ())

    def test_side_branch_missing_column_is_missing_proof(self):
        self._graph()
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY, a2 INTEGER)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a2')",
                "INSERT INTO alembic_version VALUES ('b2')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.recorded_heads, ("a2", "b2"))
        targets = {proof.target for proof in diagnosis.missing_proofs}
        assert "b1" in targets
        eq_(set(diagnosis.recorded_heads), {"a2", "b2"})
        assert not diagnosis.plan.adoptable


class DataPreservationTest(DeploymentFixture):
    def test_revision_that_writes_rows_is_pending_when_rows_exist(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b1",
            down="a1",
            upgrade=(
                "    op.execute(\"INSERT INTO a1 (id) VALUES (2)\")\n"
                "    op.bulk_insert(sa.table('a1', "
                "sa.column('id', sa.Integer())), [{'id': 3}])"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "INSERT INTO a1 (id) VALUES (1)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.plan.steps, ())
        assert not diagnosis.plan.adoptable
        pending = [
            p for p in diagnosis.pending_revisions if p.revision == "b1"
        ]
        eq_(len(pending), 1)
        assert pending[0].writes_data
        assert "duplicate data" in pending[0].reason

    def test_revision_that_writes_rows_can_resume_on_empty_table(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b1",
            down="a1",
            upgrade="    op.execute(\"INSERT INTO a1 (id) VALUES (2)\")",
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.plan.steps, ("b1",))
        assert diagnosis.plan.preserves_data
        assert diagnosis.plan.adoptable

    def test_plan_excludes_drop_of_populated_table(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b1",
            down="a1",
            upgrade="    op.drop_table('a1')",
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "INSERT INTO a1 (id) VALUES (1)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.plan.steps, ())
        assert not diagnosis.plan.adoptable
        assert any(
            p.revision == "b1" for p in diagnosis.pending_revisions
        )


class MergeTest(DeploymentFixture):
    def test_complete_merge_is_ready(self):
        self._rev(
            "a1",
            branch="a",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b1",
            branch="b",
            upgrade=(
                "    op.create_table('b1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
            splice=True,
        )
        self._rev(
            "m1",
            down=("a1", "b1"),
            upgrade="    pass",
            splice=True,
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE b1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('m1')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.recorded_heads, ("m1",))
        eq_(diagnosis.status, "ready")
        assert diagnosis.ready

    def test_merge_with_missing_side_structure_is_blocked(self):
        self._rev(
            "a1",
            branch="a",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "b1",
            branch="b",
            upgrade=(
                "    op.create_table('b1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
            splice=True,
        )
        self._rev("m1", down=("a1", "b1"), upgrade="    pass", splice=True)
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('m1')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.status, "blocked")
        assert not diagnosis.ready
        targets = {proof.target for proof in diagnosis.missing_proofs}
        assert "b1" in targets


def staging_dir():
    return _get_staging_directory()


class StampedBranchReopenTest(DeploymentFixture):
    def test_stamp_makes_next_diagnosis_ready(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
            ]
        )
        # the structure is present but unsigned, so it cannot be assumed
        diagnosis = self._diag(engine, branch="a1")
        eq_(diagnosis.status, "pending")
        eq_(diagnosis.plan.steps, ())
        # after the operator attests that a1 ran, the same diagnosis reopens
        restamped = self._diag(engine, heads=("a1",), branch="a1")
        eq_(restamped.status, "ready")
        assert restamped.ready
        eq_(restamped.missing_proofs, ())


class CommandDiagnoseTest(DeploymentFixture):
    def setUp(self):
        super().setUp()
        env_file_fixture(
            """
from sqlalchemy import MetaData, engine_from_config
target_metadata = MetaData()
engine = engine_from_config(
    config.get_section(config.config_ini_section), prefix='sqlalchemy.'
)
connection = engine.connect()
context.configure(connection=connection, target_metadata=target_metadata)
try:
    with context.begin_transaction():
        context.run_migrations()
finally:
    connection.close()
    engine.dispose()
"""
        )

    def test_strict_raises(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        self._rev(
            "a2",
            down="a1",
            upgrade="    op.add_column('a1', sa.Column('x', sa.Integer()))",
        )
        command.upgrade(self.cfg, "a1")
        # the side structure was patched by hand; there is no version
        # table entry proving a2 ran, so a strict diagnosis must fail.
        engine = create_engine(
            "sqlite:///" + os.path.join(staging_dir(), "scripts", "foo.db")
        )
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE a1 ADD COLUMN x INTEGER"))
        assert_raises_message(
            util.DatabaseNotDeployable,
            "Deployment diagnosis",
            command.diagnose,
            self.cfg,
            strict=True,
        )


class ReflectionBudgetTest(DeploymentFixture):
    def _make_wide_graph(self, branches=10, per_branch=50):
        self._rev(
            "base0",
            upgrade=(
                "    op.create_table('shared', "
                "sa.Column('id', sa.Integer(), primary_key=True))"
            ),
        )
        revisions = []
        for branch in range(branches):
            down = "base0"
            for seq in range(per_branch):
                rev = f"r{branch:02d}_{seq:02d}"
                self._rev(
                    rev,
                    down=down,
                    branch=f"br{branch}" if seq == 0 else None,
                    splice=seq == 0,
                    upgrade=(
                        f"    op.create_table('{rev}', "
                        "sa.Column('id', sa.Integer(), primary_key=True))"
                    ),
                )
                revisions.append(rev)
                down = rev
        return revisions

    def _populate(self, engine, names):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE alembic_version "
                    "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                )
            )
            conn.execute(text("INSERT INTO alembic_version VALUES ('base0')"))
            for name in names:
                conn.execute(
                    text(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
                )

    def test_narrow_scope_reflects_less_than_a_fifth(self):
        revisions = self._make_wide_graph()
        narrow_engine = create_engine("sqlite://")
        full_engine = create_engine("sqlite://")
        self._populate(
            narrow_engine, ["shared"] + revisions[:50]
        )
        self._populate(full_engine, ["shared"] + revisions)

        narrow_requests = 0
        narrow_context = MigrationContext.configure(
            connection=narrow_engine.connect()
        )
        full_context = MigrationContext.configure(
            connection=full_engine.connect()
        )
        for _ in range(10):
            narrow_requests += diagnose_deployment(
                self.script, narrow_context, branch="br0"
            ).reflection_requests
        full_requests = 0
        for _ in range(10):
            full_requests += diagnose_deployment(
                self.script, full_context
            ).reflection_requests

        # more than ten here for the whole-database case would make the
        # comparison meaningless; verify the full run is genuinely wide
        assert full_requests > 500
        assert narrow_requests * 5 < full_requests

    def test_narrow_scope_has_no_false_missing_structure(self):
        revisions = self._make_wide_graph()
        engine = create_engine("sqlite://")
        self._populate(engine, ["shared"] + revisions[:50])
        context = MigrationContext.configure(connection=engine.connect())
        diagnosis = diagnose_deployment(
            self.script, context, branch="br0"
        )
        # the branch structure is present but unsigned; that is pending
        # verification rather than a missing proof of a structural nature
        eq_(diagnosis.missing_proofs, ())
        eq_(
            {pending.revision for pending in diagnosis.pending_revisions},
            set(revisions[:50]),
        )
        eq_(diagnosis.plan.steps, ())


class MissingApiTest(DeploymentFixture):
    def test_unknown_recorded_head_is_blocked(self):
        self._rev(
            "a1",
            upgrade="    op.create_table('a1', "
            "sa.Column('id', sa.Integer(), primary_key=True))",
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('zzz')",
            ]
        )
        diagnosis = self._diag(engine)
        eq_(diagnosis.status, "blocked")
        assert not diagnosis.ready
        eq_(
            [proof.kind for proof in diagnosis.missing_proofs],
            ["revision"],
        )


class SchemaDriftTest(DeploymentFixture):
    def test_populated_table_missing_side_column(self):
        self._rev(
            "a1",
            upgrade=(
                "    op.create_table('a1', "
                "sa.Column('id', sa.Integer(), primary_key=True), "
                "sa.Column('code', sa.String(10)))"
            ),
        )
        engine = self._engine(
            [
                "CREATE TABLE a1 (id INTEGER PRIMARY KEY)",
                "INSERT INTO a1 (id) VALUES (1)",
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('a1')",
            ]
        )
        diagnosis = self._diag(engine, branch="a1")
        proofs = [
            proof for proof in diagnosis.missing_proofs
        ]
        assert ("a1.code" in {proof.target for proof in proofs})
        assert not diagnosis.plan.adoptable
