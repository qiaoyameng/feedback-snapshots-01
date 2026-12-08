"""Declarative contracts and canonical generator scenarios.

A :class:`Scenario` describes one class of generator-emitted SQLite change as
a baseline schema plus an ordered list of consecutive batch-rebuild steps.
Each step carries the *inner* Alembic operation lines (the statements inside a
``with op.batch_alter_table(...)`` block) for ``upgrade`` and ``downgrade``.
The renderer wraps either one step (generator's original output: one copy per
revision) or a coalesced group of steps in a SINGLE batch context (one copy).

The scenarios cover the two cases called out in the task:

* ``safe_type_default_pair`` -- two consecutive copies whose intermediate
  state is observationally identical to the final state (only catalog
  spelling/default parentheses differ); coalescing is safe and the million
  row benchmark measures the saving.
* ``diff_check_domain_pair`` -- two consecutive copies where the intermediate
  version still enforces the old CHECK domain: a write that must fail at the
  original transition succeeds on the blindly shortened history.  The safe
  coalescer must keep the split.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Callable
from typing import Any


@dataclass(frozen=True)
class ProbeSpec:
    """A write trial executed through a fresh independent SQLite connection.

    The probe runs inside an explicit transaction that is always rolled back,
    so trial writes never mutate the observed database.
    """

    name: str
    sql: str
    params: tuple[Any, ...] = ()
    read_sql: str | None = None
    read_params: tuple[Any, ...] = ()
    expect: str = "ok"  # "ok" or "fail"
    fail_regex: str | None = None
    note: str = ""


@dataclass(frozen=True)
class QuerySpec:
    """A read query whose result fingerprint is compared across histories."""

    name: str
    sql: str
    params: tuple[Any, ...] = ()
    sort_rows: bool = True


@dataclass(frozen=True)
class Expectation:
    """Declared delivery contract for one probe at one checkpoint."""

    expect: str  # "ok" | "fail"
    fail_regex: str | None = None
    read_value: Any = None  # when set, the post-write read must equal this


@dataclass(frozen=True)
class Step:
    """One generator-emitted batch rebuild (one real table copy).

    ``up_ops`` / ``down_ops`` are the statements inside the batch context,
    already indented to the batch-body level (8 spaces).  The renderer supplies
    the surrounding ``with op.batch_alter_table(...)`` block.
    """

    key: str
    title: str
    up_ops: str
    down_ops: str
    # Contract expectations keyed by probe name for the state after this step.
    expectations: dict[str, Expectation] = field(default_factory=dict)


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    table: str
    description: str
    baseline_up_body: str
    baseline_down_body: str
    checksum_sql: str
    queries: tuple[QuerySpec, ...]
    probes: tuple[ProbeSpec, ...]
    steps: tuple[Step, ...]
    # Expectations for the baseline checkpoint (after baseline revision + seed).
    baseline_expectations: dict[str, Expectation]
    # Ground truth for the coalescing gate: may the boundary pair collapse?
    merge_safe: bool
    merge_rationale: str
    seed: Callable[[Any, int], None]
    seed_label: str = "deterministic"

    def checkpoint_expectations(self, checkpoint_index: int) -> dict[str, Expectation]:
        """Expectations for checkpoint ``0`` = baseline, ``k`` = after step k-1."""

        if checkpoint_index == 0:
            return dict(self.baseline_expectations)
        return dict(self.steps[checkpoint_index - 1].expectations)


# ---------------------------------------------------------------------------
# Shared probe/expectation building blocks
# ---------------------------------------------------------------------------

_EVENTS_PROBES: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        name="default_payload",
        sql=(
            "INSERT INTO events (id, tenant_id, kind, created_at) "
            "VALUES (900001, 1, 'click', '2024-02-02 00:00:00')"
        ),
        read_sql="SELECT payload FROM events WHERE id = 900001",
        note="omitting payload exercises the column DEFAULT",
    ),
    ProbeSpec(
        name="payload_not_null",
        sql=(
            "INSERT INTO events (id, tenant_id, kind, payload, created_at) "
            "VALUES (900002, 1, 'click', NULL, '2024-02-02 00:00:00')"
        ),
        expect="fail",
        fail_regex=r"NOT NULL constraint failed: events\.payload",
    ),
    ProbeSpec(
        name="pk_collision",
        sql=(
            "INSERT INTO events (id, tenant_id, kind, payload, created_at) "
            "VALUES (1, 1, 'click', 'x', '2024-02-02 00:00:00')"
        ),
        expect="fail",
        fail_regex=r"UNIQUE constraint failed: events\.id",
    ),
)

_EVENTS_INVARIANT_EXPECTATIONS: dict[str, Expectation] = {
    "default_payload": Expectation(expect="ok", read_value=""),
    "payload_not_null": Expectation(
        expect="fail",
        fail_regex=r"NOT NULL constraint failed: events\.payload",
    ),
    "pk_collision": Expectation(
        expect="fail",
        fail_regex=r"UNIQUE constraint failed: events\.id",
    ),
}


def _seed_safe_events(conn: Any, rows: int) -> None:
    batch = 10_000
    payload_prefix = "p" * 200
    for start in range(1, rows + 1, batch):
        end = min(rows + 1, start + batch)
        conn.executemany(
            "INSERT INTO events (id, tenant_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    i,
                    (i % 100) + 1,
                    ("click", "view", "purchase")[i % 3],
                    payload_prefix + str(i),
                    f"2024-01-{(i % 28) + 1:02d} 12:00:00",
                )
                for i in range(start, end)
            ],
        )


def build_safe_type_default_pair() -> Scenario:
    """Two redundant copies: type spelling normalisation + default re-assert.

    Step 1 widens the declared type ``VARCHAR(255)`` -> ``TEXT`` (same SQLite
    TEXT affinity, identical stored values).  Step 2 re-asserts the same
    ``NOT NULL DEFAULT ''`` contract; reflected default spelling moves between
    ``('')`` and ``''`` but the effective default observed by writes is
    identical.  The intermediate and final states are observationally
    equivalent, so the pair collapses to one real copy.
    """

    baseline_up = """\
    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="click"),
        sa.Column("payload", sa.String(length=255), nullable=False, server_default=""),
        sa.Column(
            "created_at",
            sa.String(length=32),
            nullable=False,
            server_default="2024-01-01 00:00:00",
        ),
    )"""

    step1_up_ops = """\
        batch_op.alter_column(
            "payload",
            existing_type=sa.String(length=255),
            type_=sa.Text(),
            nullable=False,
            existing_nullable=False,
        )"""
    step1_down_ops = """\
        batch_op.alter_column(
            "payload",
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            nullable=False,
            existing_nullable=False,
            server_default="",
            existing_server_default="",
        )"""

    step2_up_ops = """\
        batch_op.alter_column(
            "payload",
            existing_type=sa.Text(),
            type_=sa.Text(),
            nullable=False,
            existing_nullable=False,
            server_default="",
            existing_server_default="",
        )"""
    step2_down_ops = """\
        batch_op.alter_column(
            "payload",
            existing_type=sa.Text(),
            type_=sa.Text(),
            nullable=False,
            existing_nullable=False,
        )"""

    queries = (
        QuerySpec(
            "kind_counts",
            "SELECT kind, COUNT(*) AS n FROM events GROUP BY kind ORDER BY kind",
        ),
        QuerySpec(
            "payload_lengths",
            "SELECT MIN(LENGTH(payload)), MAX(LENGTH(payload)), COUNT(*) FROM events",
        ),
        QuerySpec(
            "tenant_sum",
            "SELECT COALESCE(SUM(tenant_id), 0) FROM events",
        ),
    )

    return Scenario(
        key="safe_type_default_pair",
        title="Redundant type/default double rebuild (no observable intermediate diff)",
        table="events",
        description=(
            "Generator splits one payload contract update into a column-type "
            "batch block and a server-default batch block.  Both force a full "
            "copy but the intermediate state is indistinguishable from the "
            "final state via catalog readback, queries and independent writes."
        ),
        baseline_up_body=baseline_up,
        baseline_down_body='    op.drop_table("events")',
        checksum_sql=(
            "SELECT COUNT(*), COALESCE(SUM(id), 0), "
            "COALESCE(SUM(tenant_id), 0), COALESCE(SUM(LENGTH(payload)), 0) "
            "FROM events"
        ),
        queries=queries,
        probes=_EVENTS_PROBES,
        steps=(
            Step(
                key="payload_type_normalize",
                title="Phase 1: normalize payload declared type to TEXT",
                up_ops=step1_up_ops,
                down_ops=step1_down_ops,
                expectations=dict(_EVENTS_INVARIANT_EXPECTATIONS),
            ),
            Step(
                key="payload_default_align",
                title="Phase 2: re-assert payload NOT NULL DEFAULT ''",
                up_ops=step2_up_ops,
                down_ops=step2_down_ops,
                expectations=dict(_EVENTS_INVARIANT_EXPECTATIONS),
            ),
        ),
        baseline_expectations=dict(_EVENTS_INVARIANT_EXPECTATIONS),
        merge_safe=True,
        merge_rationale=(
            "S1 and S2 match on normalized column/default signatures, "
            "canonical query results, row checksums and every independent "
            "write probe; the only delta is default expression spelling."
        ),
        seed=_seed_safe_events,
    )


_DIFF_PROBES: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        name="archived_write",
        sql=(
            "INSERT INTO events (id, status, note) "
            "VALUES (900101, 'archived', 'archived-trial')"
        ),
        read_sql="SELECT status FROM events WHERE id = 900101",
        note="Domain expansion trial: rejected by old CHECK, allowed by new",
    ),
    ProbeSpec(
        name="new_status_write",
        sql="INSERT INTO events (id, status, note) VALUES (900102, 'new', 'new-trial')",
        read_sql="SELECT status FROM events WHERE id = 900102",
        expect="ok",
    ),
    ProbeSpec(
        name="banned_status_write",
        sql=(
            "INSERT INTO events (id, status, note) "
            "VALUES (900103, 'banned', 'banned-trial')"
        ),
        expect="fail",
        fail_regex=r"CHECK constraint failed: ck_events_status",
    ),
    ProbeSpec(
        name="default_status",
        sql="INSERT INTO events (id, note) VALUES (900104, 'default-trial')",
        read_sql="SELECT status FROM events WHERE id = 900104",
        expect="ok",
    ),
    ProbeSpec(
        name="note_not_null",
        sql="INSERT INTO events (id, status, note) VALUES (900105, 'new', NULL)",
        expect="fail",
        fail_regex=r"NOT NULL constraint failed: events\.note",
    ),
)

_OLD_DOMAIN_EXPECTATIONS: dict[str, Expectation] = {
    "archived_write": Expectation(
        expect="fail",
        fail_regex=r"CHECK constraint failed: ck_events_status",
    ),
    "new_status_write": Expectation(expect="ok", read_value="new"),
    "banned_status_write": Expectation(
        expect="fail",
        fail_regex=r"CHECK constraint failed: ck_events_status",
    ),
    "default_status": Expectation(expect="ok", read_value="new"),
    "note_not_null": Expectation(
        expect="fail",
        fail_regex=r"NOT NULL constraint failed: events\.note",
    ),
}

_NEW_DOMAIN_EXPECTATIONS: dict[str, Expectation] = {
    "archived_write": Expectation(expect="ok", read_value="archived"),
    "new_status_write": Expectation(expect="ok", read_value="new"),
    "banned_status_write": Expectation(
        expect="fail",
        fail_regex=r"CHECK constraint failed: ck_events_status",
    ),
    "default_status": Expectation(expect="ok", read_value="new"),
    "note_not_null": Expectation(
        expect="fail",
        fail_regex=r"NOT NULL constraint failed: events\.note",
    ),
}


def _seed_diff_events(conn: Any, rows: int) -> None:
    batch = 10_000
    for start in range(1, rows + 1, batch):
        end = min(rows + 1, start + batch)
        conn.executemany(
            "INSERT INTO events (id, status, note) VALUES (?, ?, ?)",
            [
                (i, "new" if i % 2 == 1 else "active", f"note-{i}")
                for i in range(start, end)
            ],
        )


def build_diff_check_domain_pair() -> Scenario:
    """Two copies where the intermediate CHECK domain is a delivery contract.

    Phase 1 (column phase) rebuilds the table but carries the reflected named
    CHECK ``ck_events_status`` allowing only ``new``/``active``; an independent
    connection writing ``status='archived'`` therefore fails at the original
    transition point.  Phase 2 (constraint phase) replaces the CHECK with the
    expanded domain and the same write succeeds.  A blind one-block merge jumps
    straight to the expanded constraint and silently loses the failing
    transition; the contract-aware coalescer keeps the split.
    """

    baseline_up = """\
    op.create_table(
        "events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="new",
        ),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.CheckConstraint(
            "status IN ('new', 'active')",
            name="ck_events_status",
        ),
    )"""

    step1_up_ops = """\
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=16),
            type_=sa.String(length=16),
            nullable=False,
            existing_nullable=False,
            server_default="new",
            existing_server_default="new",
        )"""
    step1_down_ops = """\
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=16),
            type_=sa.String(length=16),
            nullable=False,
            existing_nullable=False,
            server_default="new",
            existing_server_default="new",
        )"""

    step2_up_ops = """\
        batch_op.drop_constraint("ck_events_status", type_="check")
        batch_op.create_check_constraint(
            "ck_events_status",
            "status IN ('new', 'active', 'archived')",
        )"""
    step2_down_ops = """\
        batch_op.drop_constraint("ck_events_status", type_="check")
        batch_op.create_check_constraint(
            "ck_events_status",
            "status IN ('new', 'active')",
        )"""

    queries = (
        QuerySpec(
            "status_counts",
            "SELECT status, COUNT(*) AS n FROM events GROUP BY status ORDER BY status",
        ),
        QuerySpec(
            "status_domain_rows",
            "SELECT DISTINCT status FROM events ORDER BY status",
        ),
        QuerySpec(
            "note_lengths",
            "SELECT MIN(LENGTH(note)), MAX(LENGTH(note)), COUNT(*) FROM events",
        ),
    )

    return Scenario(
        key="diff_check_domain_pair",
        title="Intermediate CHECK domain is part of the delivery contract",
        table="events",
        description=(
            "Generator emits a column-phase rebuild that keeps the old CHECK "
            "followed by a constraint-phase rebuild that expands the domain. "
            "The mid transition rejects 'archived' writes; merging blindly "
            "skips that required failure point."
        ),
        baseline_up_body=baseline_up,
        baseline_down_body='    op.drop_table("events")',
        checksum_sql=(
            "SELECT COUNT(*), COALESCE(SUM(id), 0), "
            "COALESCE(SUM(LENGTH(note)), 0) FROM events"
        ),
        queries=queries,
        probes=_DIFF_PROBES,
        steps=(
            Step(
                key="status_column_phase",
                title="Phase 1: status column rebuild (old CHECK carried over)",
                up_ops=step1_up_ops,
                down_ops=step1_down_ops,
                expectations=dict(_OLD_DOMAIN_EXPECTATIONS),
            ),
            Step(
                key="check_domain_phase",
                title="Phase 2: expand ck_events_status domain",
                up_ops=step2_up_ops,
                down_ops=step2_down_ops,
                expectations=dict(_NEW_DOMAIN_EXPECTATIONS),
            ),
        ),
        baseline_expectations=dict(_OLD_DOMAIN_EXPECTATIONS),
        merge_safe=False,
        merge_rationale=(
            "Independent write probe 'archived_write' fails at S1 with "
            "CHECK constraint failed: ck_events_status but succeeds at S2; "
            "the intermediate enforcement differs and is contract-relevant."
        ),
        seed=_seed_diff_events,
    )


def build_rollback_scenario() -> Scenario:
    """A rebuild whose copied rows violate the new CHECK: must roll back."""

    baseline_up = """\
    op.create_table(
        "items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "state",
            sa.String(length=16),
            nullable=False,
            server_default="a",
        ),
        sa.CheckConstraint("state IN ('a', 'b')", name="ck_items_state"),
    )"""
    tighten_up_ops = """\
        batch_op.drop_constraint("ck_items_state", type_="check")
        batch_op.create_check_constraint(
            "ck_items_state",
            "state IN ('a')",
        )"""
    tighten_down_ops = """\
        batch_op.drop_constraint("ck_items_state", type_="check")
        batch_op.create_check_constraint("ck_items_state", "state IN ('a', 'b')")
    """

    def seed_items(conn: Any, rows: int) -> None:
        conn.executemany(
            "INSERT INTO items (id, state) VALUES (?, ?)",
            [(i, "b" if i <= 50 else "a") for i in range(1, rows + 1)],
        )

    return Scenario(
        key="rollback_tight_check",
        title="Failing rebuild rolls back the copy and keeps the old table",
        table="items",
        description=(
            "The new tighter CHECK rejects existing 'b' rows during the "
            "copy INSERT; Alembic drops the temp table and the original table "
            "and version stamp must remain at the baseline revision."
        ),
        baseline_up_body=baseline_up,
        baseline_down_body='    op.drop_table("items")',
        checksum_sql="SELECT COUNT(*), COALESCE(SUM(CASE WHEN state='b' THEN 1 ELSE 0 END), 0) FROM items",
        queries=(
            QuerySpec("state_counts", "SELECT state, COUNT(*) FROM items GROUP BY state ORDER BY state"),
        ),
        probes=(),
        steps=(
            Step(
                key="tighten_check",
                title="Tighten CHECK to state IN ('a') (expected to fail)",
                up_ops=tighten_up_ops,
                down_ops=tighten_down_ops,
            ),
        ),
        baseline_expectations={},
        merge_safe=False,
        merge_rationale="The transition itself is the failure-under-test.",
        seed=seed_items,
    )


def build_recovery_scenario() -> Scenario:
    """Table used for the hard-crash leftover-temp + restart-retry check."""

    baseline_up = """\
    op.create_table(
        "tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False, server_default=""),
    )"""
    widen_up_ops = """\
        batch_op.alter_column(
            "name",
            existing_type=sa.String(length=100),
            type_=sa.Text(),
            nullable=False,
            existing_nullable=False,
            server_default="",
            existing_server_default="",
        )"""
    widen_down_ops = """\
        batch_op.alter_column(
            "name",
            existing_type=sa.Text(),
            type_=sa.String(length=100),
            nullable=False,
            existing_nullable=False,
            server_default="",
            existing_server_default="",
        )"""

    def seed_tasks(conn: Any, rows: int) -> None:
        conn.executemany(
            "INSERT INTO tasks (id, name) VALUES (?, ?)",
            [(i, f"task-name-{i}") for i in range(1, rows + 1)],
        )

    return Scenario(
        key="crash_recovery_tasks",
        title="Hard-crash leftover temp table recovered after restart",
        table="tasks",
        description=(
            "A crash between temp-table creation/copy and rename leaves "
            "_alembic_tmp_tasks behind; the restarted retry reconciles the "
            "stale temp table and completes the migration."
        ),
        baseline_up_body=baseline_up,
        baseline_down_body='    op.drop_table("tasks")',
        checksum_sql="SELECT COUNT(*), COALESCE(SUM(LENGTH(name)), 0) FROM tasks",
        queries=(
            QuerySpec("name_lengths", "SELECT MIN(LENGTH(name)), MAX(LENGTH(name)), COUNT(*) FROM tasks"),
        ),
        probes=(),
        steps=(
            Step(
                key="widen_name",
                title="Widen tasks.name to TEXT",
                up_ops=widen_up_ops,
                down_ops=widen_down_ops,
            ),
        ),
        baseline_expectations={},
        merge_safe=True,
        merge_rationale="Single step; recovery scenario.",
        seed=seed_tasks,
    )


SCENARIO_BUILDERS = (
    build_safe_type_default_pair,
    build_diff_check_domain_pair,
    build_rollback_scenario,
    build_recovery_scenario,
)


def build_scenario(key: str) -> Scenario:
    for builder in SCENARIO_BUILDERS:
        scenario = builder()
        if scenario.key == key:
            return scenario
    raise KeyError(f"unknown scenario {key!r}")
