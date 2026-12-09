# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Read-only diagnosis of a database's readiness for migration deployment.

Three independent sources of information are compared:

* the revisions recorded in the ``alembic_version`` table,
* the dependency graph expressed by the revision scripts, and
* the structure that is actually present in the target database.

A revision recorded in the version table is considered *proven* only when the
structure that its ``upgrade()`` function creates is also present.  Structure
that exists without a corresponding version table entry is *pending
verification*: it may have been created by hand.  Re-running a revision that
writes rows on top of such structure can duplicate data, so that revision is
reported as pending rather than added to a plan.

The diagnosis never writes to the database.  It does not stamp, does not
execute migration scripts against the target connection, and does not create
the version table.  To learn what a revision creates, its ``upgrade()``
function is called with the ``op`` proxy's operations intercepted, so no DDL
or DML is emitted; revision-level Python code does run, and code that opens
its own connection instead of using ``op`` is outside that guarantee.
Reflection results are cached per database engine so that repeated narrowly
scoped diagnoses do not repeatedly reflect the whole database.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
from collections.abc import Iterable
from collections.abc import Sequence
from typing import Any
from typing import TYPE_CHECKING
import weakref

from sqlalchemy import Column
from sqlalchemy import inspect
from sqlalchemy import literal
from sqlalchemy import MetaData
from sqlalchemy import select
from sqlalchemy import Table

from .. import util
from ..operations import ops
from ..operations.base import Operations
from .migration import MigrationContext

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine import Inspector
    from sqlalchemy.sql.schema import Column as SAColumn

    from ..operations.ops import MigrateOperation
    from ..script.base import Script
    from ..script.base import ScriptDirectory
    from ..script.revision import Revision


__all__ = (
    "DeploymentDiagnosis",
    "DeploymentPlan",
    "MissingProof",
    "PendingRevision",
    "clear_reflection_cache",
    "clear_script_cache",
    "diagnose_deployment",
)


_TABLE_KEY = tuple[str | None, str]


# ---------------------------------------------------------------------------
# revision script inspection, without executing it


@dataclasses.dataclass(frozen=True)
class _ColumnState:
    name: str
    type_: Any
    nullable: bool = True


@dataclasses.dataclass
class _TableState:
    schema: str | None
    name: str
    columns: dict[str, _ColumnState] = dataclasses.field(default_factory=dict)
    indexes: dict[str, tuple[str, ...]] = dataclasses.field(
        default_factory=dict
    )
    primary_key: tuple[str, ...] = ()
    opaque: bool = False
    partial: bool = False

    @property
    def key(self) -> _TABLE_KEY:
        return (self.schema, self.name)


@dataclasses.dataclass
class _RevisionEffects:
    revision: str
    operations: list[MigrateOperation] = dataclasses.field(
        default_factory=list
    )
    writes_data: bool = False
    data_tables: set[_TABLE_KEY] = dataclasses.field(default_factory=set)
    error: str | None = None

    @property
    def has_structure(self) -> bool:
        for op in self.operations:
            if isinstance(
                op,
                (
                    ops.CreateTableOp,
                    ops.AddColumnOp,
                    ops.CreateIndexOp,
                    ops.AlterColumnOp,
                    ops.RenameTableOp,
                ),
            ):
                return True
            if isinstance(op, ops.ExecuteSQLOp) and _DDL_RE.match(
                str(op.sqltext)
            ):
                return True
        return False


class _OperationRecorder:
    """Describe migration operations without executing them.

    The recorder is installed as the ``invoke()`` method of an
    :class:`.Operations` instance.  The module level ``op`` proxy forwards
    every call to that instance, so a migration's ``upgrade()`` function
    can be run for its operation descriptions alone.  ``op.create_table()``
    returns a real :class:`.Table` because scripts commonly pass that return
    value to ``op.bulk_insert()``; no DDL is emitted.

    """

    def __init__(self, operations: Operations) -> None:
        self.operations = operations
        self.effects = _RevisionEffects(revision="")

    def __call__(self, operation: MigrateOperation) -> Any:
        self.effects.operations.append(operation)
        if isinstance(operation, ops.BulkInsertOp):
            self.effects.writes_data = True
            self.effects.data_tables.add(
                _table_key(operation.table.schema, operation.table.name)
            )
        elif isinstance(operation, ops.ExecuteSQLOp):
            sqltext = str(operation.sqltext)
            if _DML_RE.match(sqltext):
                self.effects.writes_data = True
                table = _dml_table_name(sqltext)
                if table is not None:
                    self.effects.data_tables.add((None, table))
        if isinstance(operation, ops.CreateTableOp):
            return operation.to_table(self.operations.migration_context)
        return None


def _record_revision(
    script: Script, dialect_name: str
) -> _RevisionEffects:
    effects = _RevisionEffects(revision=script.revision)
    context = MigrationContext.configure(dialect_name=dialect_name)
    operations = Operations(context)
    recorder = _OperationRecorder(operations)
    recorder.effects = effects
    try:
        with Operations.context(context) as proxied:
            proxied.invoke = recorder  # type: ignore[method-assign]
            script.module.upgrade()
    except Exception as err:  # noqa: BLE001
        effects.error = f"{type(err).__name__}: {err}"
    return effects


_RECORD_CACHE: dict[tuple[Any, ...], dict[str, _RevisionEffects]] = {}


def _script_signature(script: ScriptDirectory) -> tuple[Any, ...]:
    # Revision identifiers alone are not enough: a test suite or a checkout
    # may rewrite a file to the same identifier, and the cache would keep
    # describing the old body.  Include each file's timestamp and size.
    entries: list[tuple[str, int | None, int | None]] = []
    for rev in script.walk_revisions():
        path = getattr(rev, "path", None)
        try:
            stat = os.stat(path) if path else None
        except OSError:
            stat = None
        if stat is None:
            entries.append((rev.revision, None, None))
        else:
            entries.append((rev.revision, stat.st_mtime_ns, stat.st_size))
    return (str(script.dir), tuple(sorted(entries)))


def _revision_effects(
    script: ScriptDirectory, revision: Revision, dialect_name: str
) -> _RevisionEffects:
    key = _script_signature(script) + (dialect_name,)
    cache = _RECORD_CACHE.setdefault(key, {})
    if revision.revision not in cache:
        cache[revision.revision] = _record_revision(
            revision,  # type: ignore[arg-type]
            dialect_name,
        )
    return cache[revision.revision]


def clear_script_cache() -> None:
    """Discard cached descriptions of revision scripts."""

    _RECORD_CACHE.clear()


# ---------------------------------------------------------------------------
# reflection cache


@dataclasses.dataclass
class _ReflectedTable:
    columns: dict[str, SAColumn[Any]]
    primary_key: tuple[str, ...]
    indexes: dict[str, tuple[str, ...]]


@dataclasses.dataclass
class _EngineReflectionCache:
    token: Any
    table_names: dict[str | None, set[str]] = dataclasses.field(
        default_factory=dict
    )
    tables: dict[_TABLE_KEY, _ReflectedTable] = dataclasses.field(
        default_factory=dict
    )
    requests: int = 0


_REFLECTION_CACHES: weakref.WeakKeyDictionary[
    Any, _EngineReflectionCache
] = weakref.WeakKeyDictionary()


def clear_reflection_cache() -> None:
    """Discard cached reflection data for all database engines."""

    _REFLECTION_CACHES.clear()


def _schema_token(connection: Connection, heads: Sequence[str]) -> Any:
    token: list[Any] = [tuple(sorted(heads))]
    if connection.dialect.name == "sqlite":
        try:
            result = connection.exec_driver_sql("PRAGMA schema_version")
            token.append(result.scalar())
        except Exception:  # noqa: BLE001
            token.append(None)
    return tuple(token)


def _engine_cache(
    connection: Connection, heads: Sequence[str], use_cache: bool
) -> _EngineReflectionCache:
    if not use_cache:
        return _EngineReflectionCache(token=None)

    engine = connection.engine
    token = _schema_token(connection, heads)
    try:
        cache = _REFLECTION_CACHES.get(engine)
    except TypeError:
        cache = None
    if cache is None or cache.token != token:
        cache = _EngineReflectionCache(token=token)
        try:
            _REFLECTION_CACHES[engine] = cache
        except TypeError:
            pass
    return cache


def _table_key(schema: str | None, name: str) -> _TABLE_KEY:
    return (schema, name)


def _get_table_names(
    cache: _EngineReflectionCache, inspector: Inspector, schema: str | None
) -> set[str]:
    if schema not in cache.table_names:
        cache.requests += 1
        cache.table_names[schema] = set(
            inspector.get_table_names(schema=schema)
        )
    return cache.table_names[schema]


def _get_table(
    cache: _EngineReflectionCache,
    inspector: Inspector,
    schema: str | None,
    name: str,
) -> _ReflectedTable | None:
    key = _table_key(schema, name)
    if key in cache.tables:
        return cache.tables[key]
    if name not in _get_table_names(cache, inspector, schema):
        return None

    cache.requests += 1
    columns = {
        col["name"]: Column(col["name"], col["type"])
        for col in inspector.get_columns(name, schema=schema)
    }
    cache.requests += 1
    primary_key = tuple(
        inspector.get_pk_constraint(name, schema=schema).get(
            "constrained_columns"
        )
        or ()
    )
    cache.requests += 1
    indexes = {
        idx["name"]: tuple(idx.get("column_names") or ())
        for idx in inspector.get_indexes(name, schema=schema)
    }
    reflected = _ReflectedTable(
        columns=columns, primary_key=primary_key, indexes=indexes
    )
    cache.tables[key] = reflected
    return reflected


def _types_differ(
    impl: Any, actual: SAColumn[Any], expected: _ColumnState
) -> bool:
    if expected.type_ is None:
        return False
    return bool(
        impl.compare_type(actual, Column(expected.name, expected.type_))
    )


def _indexes_match(expected: Sequence[str], actual: Sequence[str]) -> bool:
    return tuple(expected) == tuple(actual)


# ---------------------------------------------------------------------------
# text inspection for ExecuteSQLOp


_DML_RE = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_DDL_RE = re.compile(
    r"\s*(CREATE|ALTER|DROP)\s+(TABLE|VIEW)\b", re.IGNORECASE
)
_DML_TABLE_RE = re.compile(
    r"\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+"
    r"([\"'`\[]?)([A-Za-z_][A-Za-z0-9_.$]*)\1",
    re.IGNORECASE,
)
_DDL_TABLE_RE = re.compile(
    r"\s*(?:CREATE|ALTER|DROP)\s+(?:TABLE|VIEW)\s+"
    r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"([\"'`\[]?)([A-Za-z_][A-Za-z0-9_.$]*)\1",
    re.IGNORECASE,
)


def _dml_table_name(sqltext: str) -> str | None:
    match = _DML_TABLE_RE.match(sqltext)
    if match is None:
        return None
    return match.group(2).split(".")[-1]


def _ddl_table_name(sqltext: str) -> str | None:
    match = _DDL_TABLE_RE.match(sqltext)
    if match is None:
        return None
    return match.group(2).split(".")[-1]


def _index_columns(columns: Iterable[Any]) -> tuple[str, ...]:
    names = []
    for col in columns:
        name = getattr(col, "name", None)
        names.append(name if isinstance(name, str) else "<expression>")
    return tuple(names)


# ---------------------------------------------------------------------------
# expected-state construction


def _ensure_table(
    state: dict[_TABLE_KEY, _TableState], schema: str | None, name: str
) -> _TableState:
    key = _table_key(schema, name)
    tstate = state.get(key)
    if tstate is None:
        tstate = state[key] = _TableState(schema, name, partial=True)
    return tstate


def _apply_operation(
    state: dict[_TABLE_KEY, _TableState],
    operation: MigrateOperation,
    revision: str,
    creators: dict[tuple[str, _TABLE_KEY, str], str],
) -> None:
    if isinstance(operation, ops.CreateTableOp):
        table = operation.to_table()
        tstate = _TableState(table.schema, table.name)
        for col in table.c:
            tstate.columns[col.name] = _ColumnState(
                col.name, col.type, bool(col.nullable)
            )
            creators[("column", tstate.key, col.name)] = revision
        tstate.primary_key = tuple(
            col.name for col in table.primary_key.columns
        )
        for idx in table.indexes:
            if idx.name is not None:
                tstate.indexes[idx.name] = _index_columns(idx.columns)
                creators[("index", tstate.key, idx.name)] = revision
        state[tstate.key] = tstate
        creators[("table", tstate.key, "*")] = revision
    elif isinstance(operation, ops.AddColumnOp):
        tstate = _ensure_table(state, operation.schema, operation.table_name)
        col = operation.column
        tstate.columns[col.name] = _ColumnState(
            col.name, col.type, bool(col.nullable)
        )
        creators[("column", tstate.key, col.name)] = revision
    elif isinstance(operation, ops.DropColumnOp):
        tstate = _ensure_table(state, operation.schema, operation.table_name)
        tstate.columns.pop(operation.column_name, None)
    elif isinstance(operation, ops.CreateIndexOp):
        tstate = _ensure_table(state, operation.schema, operation.table_name)
        if operation.index_name is None:
            return
        tstate.indexes[operation.index_name] = _index_columns(
            operation.columns
        )
        creators[("index", tstate.key, operation.index_name)] = revision
    elif isinstance(operation, ops.DropIndexOp):
        tstate = _ensure_table(state, operation.schema, operation.table_name)
        if operation.index_name:
            tstate.indexes.pop(operation.index_name, None)
    elif isinstance(operation, ops.AlterColumnOp):
        tstate = _ensure_table(state, operation.schema, operation.table_name)
        col = tstate.columns.get(operation.column_name)
        if col is None:
            col = tstate.columns[operation.column_name] = _ColumnState(
                operation.column_name,
                operation.existing_type,  # type: ignore[arg-type]
            )
        if operation.modify_type is not None:
            col.type_ = operation.modify_type
        if operation.modify_nullable is not None:
            col.nullable = bool(operation.modify_nullable)
        if operation.modify_name:
            col = tstate.columns.pop(operation.column_name)
            col.name = operation.modify_name
            tstate.columns[operation.modify_name] = col
    elif isinstance(operation, ops.RenameTableOp):
        old = _table_key(operation.schema, operation.table_name)
        tstate = state.pop(old, None)
        if tstate is not None:
            tstate.name = operation.new_table_name
            state[tstate.key] = tstate
        state.pop(old, None)
    elif isinstance(operation, ops.DropTableOp):
        state.pop(_table_key(operation.schema, operation.table_name), None)
    elif isinstance(operation, ops.ExecuteSQLOp):
        sqltext = str(operation.sqltext)
        if _DDL_RE.match(sqltext):
            table_name = _ddl_table_name(sqltext)
            if table_name:
                tstate = _ensure_table(state, None, table_name)
                if sqltext.lstrip().upper().startswith("CREATE"):
                    tstate.opaque = True


# ---------------------------------------------------------------------------
# public result objects


@dataclasses.dataclass(frozen=True)
class MissingProof:
    """Evidence that the diagnosis expected but did not find.

    ``revision`` is the revision whose ``upgrade()`` was expected to create
    ``target``; ``kind`` is one of ``"revision"``, ``"table"``, ``"column"``,
    ``"index"``, ``"constraint"`` or ``"unverifiable"``.  ``detail`` is a
    human readable explanation.

    """

    revision: str
    kind: str
    target: str
    detail: str


@dataclasses.dataclass(frozen=True)
class PendingRevision:
    """A revision whose effects may exist but whose execution is unproven.

    Pending revisions are never part of an adoptable plan.  ``reason`` names
    the evidence that is missing or the hazard that re-running would create.

    """

    revision: str
    reason: str
    tables: tuple[str, ...] = ()
    writes_data: bool = False

    @property
    def requires_operator_review(self) -> bool:
        return self.writes_data


@dataclasses.dataclass(frozen=True)
class DeploymentPlan:
    """A forward-only sequence of revisions that may safely be applied."""

    steps: tuple[str, ...]
    preserves_data: bool
    adoptable: bool
    blocking_issues: tuple[str, ...] = ()

    @property
    def resume_from(self) -> str | None:
        return self.steps[0] if self.steps else None


@dataclasses.dataclass(frozen=True)
class DeploymentDiagnosis:
    """The result of :func:`diagnose_deployment`."""

    recorded_heads: tuple[str, ...]
    script_heads: tuple[str, ...]
    scope: str
    status: str
    ready: bool
    plan: DeploymentPlan
    missing_proofs: tuple[MissingProof, ...]
    pending_revisions: tuple[PendingRevision, ...]
    resumable_revisions: tuple[str, ...]
    verified_revisions: tuple[str, ...]
    unrecorded_revisions: tuple[str, ...]
    reflection_requests: int
    fingerprint: str
    notes: tuple[str, ...] = ()

    @property
    def missing_credentials(self) -> tuple[MissingProof, ...]:
        """Alias for :attr:`missing_proofs`, the evidence still required."""

        return self.missing_proofs

    def format_report(self) -> str:
        lines = [
            f"Deployment diagnosis ({self.scope}): {self.status}",
            "  Recorded heads: %s"
            % (", ".join(self.recorded_heads) or "<none>"),
            "  Script heads: %s"
            % (", ".join(self.script_heads) or "<none>"),
        ]
        if self.missing_proofs:
            lines.append("  Missing proofs:")
            for proof in self.missing_proofs:
                lines.append(
                    f"    - {proof.revision}: {proof.detail} ({proof.target})"
                )
        if self.pending_revisions:
            lines.append("  Pending verification:")
            for pending in self.pending_revisions:
                lines.append(
                    f"    - {pending.revision}: {pending.reason}"
                    + (
                        " [tables: %s]" % ", ".join(pending.tables)
                        if pending.tables
                        else ""
                    )
                )
        if self.resumable_revisions:
            lines.append(
                "  Resumable revisions: %s"
                % ", ".join(self.resumable_revisions)
            )
        if self.plan.steps:
            lines.append(
                "  Plan: %s (resume from %s)"
                % (" -> ".join(self.plan.steps), self.plan.resume_from)
            )
        elif self.ready:
            lines.append("  Plan: no work required")
        else:
            lines.append("  Plan: no safe forward steps")
        lines.append(
            "  Data preservation: %s"
            % ("guaranteed" if self.plan.preserves_data else "not guaranteed")
        )
        if self.plan.adoptable:
            lines.append("  Plan is adoptable as-is.")
        lines.append(f"  Reflection requests: {self.reflection_requests}")
        if self.notes:
            lines.append("  Notes:")
            for note in self.notes:
                lines.append(f"    - {note}")
        lines.append(f"  Fingerprint: {self.fingerprint}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# topology helpers


def _sort_revisions(revisions: Iterable[Revision]) -> list[Revision]:
    """Topologically sort revisions, dependencies before dependents."""

    by_id = {rev.revision: rev for rev in revisions}
    order: list[Revision] = []
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(rev: Revision) -> None:
        if rev.revision in done:
            return
        if rev.revision in visiting:
            raise util.CommandError(
                f"Cycle detected in revision graph at {rev.revision}"
            )
        visiting.add(rev.revision)
        for down in rev._normalized_down_revisions:
            if down in by_id:
                visit(by_id[down])
        visiting.remove(rev.revision)
        done.add(rev.revision)
        order.append(rev)

    for revision in sorted(revisions, key=lambda rev: rev.revision):
        visit(revision)
    return order


def _all_revisions(script: ScriptDirectory) -> list[Revision]:
    return list(script.walk_revisions())


def _scope_revisions(
    script: ScriptDirectory, scope: str
) -> tuple[list[Revision], set[str]]:
    all_revisions = _all_revisions(script)
    if scope == "heads":
        selected = all_revisions
    else:
        try:
            selected = list(
                script.revision_map.filter_for_lineage(
                    all_revisions,
                    scope,
                    include_dependencies=True,
                )
            )
        except Exception as err:  # noqa: BLE001
            raise util.CommandError(
                f"Can't resolve diagnostic scope {scope!r}: {err}"
            ) from err
    if not selected:
        raise util.CommandError(
            f"Can't resolve diagnostic scope {scope!r}: no revisions"
        )
    return selected, {rev.revision for rev in selected}


# ---------------------------------------------------------------------------
# structure comparison


def _compare_table(
    expected: _TableState,
    actual: _ReflectedTable | None,
    impl: Any,
    scope_revisions: set[str],
    creators: dict[tuple[str, _TABLE_KEY, str], str],
) -> list[MissingProof]:
    proofs: list[MissingProof] = []
    key = expected.key
    table_name = (
        f"{expected.schema}.{expected.name}"
        if expected.schema
        else expected.name
    )
    creator = creators.get(("table", key, "*"))
    if creator is not None and creator not in scope_revisions:
        creator = None

    if actual is None:
        fallback_creators = [
            creators[("column", key, col_state.name)]
            for col_state in expected.columns.values()
            if ("column", key, col_state.name) in creators
        ]
        fallback_creators.extend(
            creators[("index", key, index_name)]
            for index_name in expected.indexes
            if ("index", key, index_name) in creators
        )
        report_creator = creator
        if report_creator is None and fallback_creators:
            report_creator = fallback_creators[0]
        if (
            report_creator is not None
            and report_creator not in scope_revisions
        ):
            report_creator = None
        if report_creator is not None:
            proofs.append(
                MissingProof(
                    revision=report_creator,
                    kind="table",
                    target=table_name,
                    detail=f"table {table_name!r} is missing",
                )
            )
        return proofs

    for col_state in expected.columns.values():
        col_creator = creators.get(("column", key, col_state.name), creator)
        if col_creator is None or col_creator not in scope_revisions:
            continue
        actual_col = actual.columns.get(col_state.name)
        if actual_col is None:
            proofs.append(
                MissingProof(
                    revision=col_creator,
                    kind="column",
                    target=f"{table_name}.{col_state.name}",
                    detail=(
                        f"table {table_name!r} is missing column "
                        f"{col_state.name!r}"
                    ),
                )
            )
        elif _types_differ(impl, actual_col, col_state):
            proofs.append(
                MissingProof(
                    revision=col_creator,
                    kind="column",
                    target=f"{table_name}.{col_state.name}",
                    detail=(
                        f"column {table_name}.{col_state.name} has a "
                        "different type than the one the revision creates"
                    ),
                )
            )

    for index_name, index_cols in expected.indexes.items():
        idx_creator = creators.get(("index", key, index_name), creator)
        if idx_creator is None or idx_creator not in scope_revisions:
            continue
        actual_cols = actual.indexes.get(index_name)
        if actual_cols is None:
            proofs.append(
                MissingProof(
                    revision=idx_creator,
                    kind="index",
                    target=f"{table_name}.{index_name}",
                    detail=(
                        f"index {index_name!r} on {table_name!r} is missing"
                    ),
                )
            )
        elif not _indexes_match(index_cols, actual_cols):
            proofs.append(
                MissingProof(
                    revision=idx_creator,
                    kind="index",
                    target=f"{table_name}.{index_name}",
                    detail=(
                        f"index {index_name!r} on {table_name!r} does not "
                        "cover the same columns"
                    ),
                )
            )
    return proofs


def _presence_check(
    effects: _RevisionEffects,
    cache: _EngineReflectionCache,
    inspector: Inspector,
    impl: Any,
    filters: set[str],
) -> tuple[bool, bool, set[_TABLE_KEY], list[str], list[str]]:
    """Return (any_present, all_present, touched tables, details)."""

    any_present = False
    all_present = True
    tables: set[_TABLE_KEY] = set()
    details: list[str] = []
    probes: list[str] = []

    def mark(present: bool, detail: str) -> None:
        nonlocal any_present, all_present
        any_present = any_present or present
        all_present = all_present and present
        if not present:
            details.append(detail)

    if effects.revision not in filters:
        # The revision's upgrade() may consult the database with
        # ``context.get_bind()``.  Outside the selected scope that is not
        # trustworthy, so only presence of the revision's own declared
        # targets is recorded.
        probe_keys: set[_TABLE_KEY] = set()
        for operation in effects.operations:
            for key in _operation_table_keys(operation):
                probe_keys.add(key)
            for key in _operation_created_keys(operation):
                probe_keys.add(key)
        for key in probe_keys:
            present = _get_table(cache, inspector, key[0], key[1]) is not None
            mark(present, f"table {key[1]!r} does not exist")
        return any_present, all_present, tables, details, probes

    for operation in effects.operations:
        if isinstance(operation, ops.CreateTableOp):
            table = operation.to_table()
            key = _table_key(table.schema, table.name)
            tables.add(key)
            actual = _get_table(cache, inspector, key[0], key[1])
            if actual is None:
                mark(False, f"table {key[1]!r} does not exist")
                continue
            missing = [
                col.name
                for col in table.c
                if col.name not in actual.columns
            ]
            mismatched = [
                col.name
                for col in table.c
                if col.name in actual.columns
                and _types_differ(
                    impl,
                    actual.columns[col.name],
                    _ColumnState(col.name, col.type, bool(col.nullable)),
                )
            ]
            if missing:
                mark(False, f"table {key[1]!r} is missing columns {missing}")
            elif mismatched:
                mark(
                    False,
                    f"table {key[1]!r} has mismatched columns {mismatched}",
                )
            else:
                mark(True, "")
        elif isinstance(operation, ops.AddColumnOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            actual = _get_table(cache, inspector, key[0], key[1])
            col = operation.column
            if actual is None:
                mark(False, f"table {key[1]!r} does not exist")
            elif col.name not in actual.columns:
                mark(
                    False,
                    f"table {key[1]!r} is missing column {col.name!r}",
                )
            elif _types_differ(
                impl,
                actual.columns[col.name],
                _ColumnState(col.name, col.type, bool(col.nullable)),
            ):
                mark(
                    False,
                    f"column {key[1]}.{col.name} has a different type",
                )
            else:
                mark(True, "")
        elif isinstance(operation, ops.DropTableOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            absent = _get_table(cache, inspector, key[0], key[1]) is None
            mark(absent, f"table {key[1]!r} still exists")
        elif isinstance(operation, ops.DropColumnOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            actual = _get_table(cache, inspector, key[0], key[1])
            absent = (
                actual is not None
                and operation.column_name not in actual.columns
            )
            mark(
                absent,
                f"column {key[1]}.{operation.column_name} still exists",
            )
        elif isinstance(operation, ops.CreateIndexOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            if operation.index_name is None:
                mark(False, "unnamed index cannot be verified")
                continue
            actual = _get_table(cache, inspector, key[0], key[1])
            present = (
                actual is not None
                and operation.index_name in actual.indexes
                and _indexes_match(
                    _index_columns(operation.columns),
                    actual.indexes[operation.index_name],
                )
            )
            mark(present, f"index {operation.index_name!r} is missing")
        elif isinstance(operation, ops.DropIndexOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            actual = _get_table(cache, inspector, key[0], key[1])
            present = (
                actual is not None
                and operation.index_name not in actual.indexes
            )
            mark(present, f"index {operation.index_name!r} still exists")
        elif isinstance(operation, ops.AlterColumnOp):
            key = _table_key(operation.schema, operation.table_name)
            tables.add(key)
            actual = _get_table(cache, inspector, key[0], key[1])
            if actual is None:
                mark(False, f"table {key[1]!r} does not exist")
                continue
            name = operation.modify_name or operation.column_name
            present = name in actual.columns
            if present and operation.modify_type is not None:
                present = not _types_differ(
                    impl,
                    actual.columns[name],
                    _ColumnState(name, operation.modify_type),
                )
            mark(present, f"column {key[1]}.{name} does not match")
        elif isinstance(operation, ops.RenameTableOp):
            new_key = _table_key(operation.schema, operation.new_table_name)
            old_key = _table_key(operation.schema, operation.table_name)
            tables.update((new_key, old_key))
            present = (
                _get_table(cache, inspector, *new_key) is not None
                or _get_table(cache, inspector, *old_key) is None
            )
            mark(present, "renamed table not found")
        elif isinstance(operation, ops.ExecuteSQLOp):
            sqltext = str(operation.sqltext)
            if _DML_RE.match(sqltext):
                table = _dml_table_name(sqltext)
                if table is not None:
                    tables.add((None, table))
                    probes.append(table)
            elif _DDL_RE.match(sqltext):
                table = _ddl_table_name(sqltext)
                if table is not None:
                    tables.add((None, table))
                    if sqltext.lstrip().upper().startswith("CREATE"):
                        present = (
                            _get_table(cache, inspector, None, table)
                            is not None
                        )
                        mark(present, f"table {table!r} was not created")
                    else:
                        mark(True, "")
    return any_present, all_present, tables, details, probes


def _table_has_rows(
    connection: Connection, key: _TABLE_KEY
) -> bool:
    table = Table(key[1], MetaData(), schema=key[0])
    stmt = select(literal(1)).select_from(table).limit(1)
    try:
        return connection.execute(stmt).first() is not None
    except Exception:  # noqa: BLE001
        return False


def _operation_table_keys(
    operation: MigrateOperation,
) -> Iterable[_TABLE_KEY]:
    schema = getattr(operation, "schema", None)
    name = getattr(operation, "table_name", None)
    if isinstance(name, str):
        yield _table_key(schema, name)
    new_name = getattr(operation, "new_table_name", None)
    if isinstance(new_name, str):
        yield _table_key(schema, new_name)
    if isinstance(operation, ops.CreateTableOp):
        table = operation.to_table()
        yield _table_key(table.schema, table.name)
    elif isinstance(operation, ops.ExecuteSQLOp):
        sqltext = str(operation.sqltext)
        if _DDL_RE.match(sqltext):
            table = _ddl_table_name(sqltext)
            if table:
                yield (None, table)
    elif isinstance(operation, ops.BulkInsertOp):
        yield _table_key(operation.table.schema, operation.table.name)


def _operation_created_keys(
    operation: MigrateOperation,
) -> Iterable[_TABLE_KEY]:
    if isinstance(operation, ops.CreateTableOp):
        table = operation.to_table()
        yield _table_key(table.schema, table.name)
    elif isinstance(operation, ops.ExecuteSQLOp):
        sqltext = str(operation.sqltext)
        if _DDL_RE.match(sqltext) and sqltext.lstrip().upper().startswith(
            "CREATE"
        ):
            table = _ddl_table_name(sqltext)
            if table:
                yield (None, table)
    elif isinstance(operation, ops.BulkInsertOp):
        yield _table_key(operation.table.schema, operation.table.name)


# ---------------------------------------------------------------------------
# main entry point


def diagnose_deployment(
    script: ScriptDirectory,
    context: MigrationContext,
    *,
    branch: str | None = None,
    revision: str | None = None,
    use_cache: bool = True,
    verbose: bool = False,
) -> DeploymentDiagnosis:
    """Diagnose whether a target database may safely continue migrations.

    :param script: the :class:`.ScriptDirectory` holding the revision graph.
    :param context: a :class:`.MigrationContext` bound to the target database.
    :param branch: limit the diagnosis to revisions sharing the lineage of
     this branch label (or revision identifier).  When omitted, every revision
     is considered, and the whole revision graph is examined as one scope.
    :param revision: alternatively, limit the diagnosis to the lineage of the
     given revision.  ``branch`` and ``revision`` are mutually exclusive.
    :param use_cache: when True (default), reflection data is cached per
     database engine and invalidated when the version table contents or the
     SQLite schema generation changes.
    :param verbose: print the formatted report when True.

    The function performs no writes and never executes revision scripts
    against the target connection.

    """

    if branch and revision and branch != revision:
        raise util.CommandError(
            "Choose either 'branch' or 'revision' for deployment scope, "
            "not both"
        )
    if context.as_sql or context.connection is None:
        raise util.CommandError(
            "Deployment diagnosis requires an online database connection"
        )

    connection = context.connection
    recorded_rows = tuple(context.get_current_heads())
    recorded_heads = tuple(util.unique_list(recorded_rows))
    try:
        script_heads = tuple(script.get_heads(consider_depends_on=True))
    except Exception as err:  # noqa: BLE001
        raise util.CommandError(f"Can't read script heads: {err}") from err

    notes: list[str] = []
    if len(recorded_rows) != len(recorded_heads):
        notes.append(
            "the version table contains duplicate revision rows; "
            "the diagnosis treats each duplicated revision once"
        )

    scope = branch or revision or "heads"
    all_revisions = _all_revisions(script)
    by_id = {rev.revision: rev for rev in all_revisions}
    _, scope_revisions = _scope_revisions(script, scope)

    # The set of revisions whose reads may be trusted when executing
    # script-level code during inspection.  Revisions outside this set are
    # still imported, but only the selected scope and its ancestors may
    # consult the database.
    filters: set[str] = set(scope_revisions)
    if recorded_heads:
        valid = [by_id[h] for h in recorded_heads if h in by_id]
        if valid:
            filters.update(
                rev.revision
                for rev in script.revision_map._get_ancestor_nodes(
                    valid, include_dependencies=True
                )
            )

    impl = context.impl
    inspector = inspect(connection)
    cache = _engine_cache(connection, recorded_heads, use_cache)
    requests_before = cache.requests

    missing_proofs: list[MissingProof] = []
    valid_heads: list[Revision] = []
    for head in recorded_heads:
        rev = by_id.get(head)
        if rev is None:
            missing_proofs.append(
                MissingProof(
                    revision=head,
                    kind="revision",
                    target=head,
                    detail=(
                        f"version table head {head!r} is not present in "
                        "the revision scripts"
                    ),
                )
            )
        else:
            valid_heads.append(rev)

    applied: set[str] = set(recorded_heads).intersection(by_id)
    if valid_heads:
        ancestors = script.revision_map._get_ancestor_nodes(
            valid_heads, include_dependencies=True
        )
        applied.update(rev.revision for rev in ancestors)

    dialect_name = connection.dialect.name

    # Revisions that must be described: everything already recorded (to
    # reconstruct the expected schema) and everything in scope.  Other
    # branches are not inspected, which keeps a narrow diagnosis narrow.
    needed = applied.union(scope_revisions)
    effects = {
        revision.revision: _revision_effects(script, revision, dialect_name)
        for revision in all_revisions
        if revision.revision in needed
    }

    # Build the structure expected at the recorded state across the whole
    # graph, so that a table created on one branch and altered on another is
    # compared from its complete definition even when the diagnosis is
    # scoped to a single branch.
    expected_state: dict[_TABLE_KEY, _TableState] = {}
    creators: dict[tuple[str, _TABLE_KEY, str], str] = {}
    for revision in _sort_revisions(
        [rev for rev in all_revisions if rev.revision in applied]
    ):
        revision_effects = effects[revision.revision]
        if revision_effects.error:
            continue
        for operation in revision_effects.operations:
            _apply_operation(
                expected_state, operation, revision.revision, creators
            )

    touched_tables: set[_TABLE_KEY] = set()
    for revision_id in applied.intersection(scope_revisions):
        for operation in effects[revision_id].operations:
            for key in _operation_table_keys(operation):
                touched_tables.add(key)

    for key in sorted(touched_tables, key=lambda k: (k[0] or "", k[1])):
        expected = expected_state.get(key)
        if expected is None or expected.opaque:
            continue
        actual = _get_table(cache, inspector, key[0], key[1])
        missing_proofs.extend(
            _compare_table(
                expected, actual, impl, scope_revisions, creators
            )
        )

    # A recorded revision whose declared structure is missing is not
    # proven.  Descendant revisions recorded alongside it cannot be
    # considered reached either, since their scripts assume that table.
    unverified_recorded: set[str] = set()
    for proof in missing_proofs:
        if proof.kind not in ("revision",):
            unverified_recorded.add(proof.revision)
    if unverified_recorded:
        descendants = script.revision_map._get_descendant_nodes(
            [
                rev
                for rev in all_revisions
                if rev.revision in unverified_recorded
            ],
            include_dependencies=True,
        )
        for rev in descendants:
            if rev.revision in applied:
                unverified_recorded.add(rev.revision)

    for revision_id in applied.intersection(scope_revisions):
        revision_effects = effects.get(revision_id)
        if revision_effects is not None and revision_effects.error:
            unverified_recorded.add(revision_id)
            missing_proofs.append(
                MissingProof(
                    revision=revision_id,
                    kind="unverifiable",
                    target=revision_id,
                    detail=(
                        "upgrade() could not be inspected without executing "
                        f"it: {revision_effects.error}"
                    ),
                )
            )

    scope_topo = _sort_revisions(
        [rev for rev in all_revisions if rev.revision in scope_revisions]
    )
    applied_in_scope = applied.intersection(scope_revisions)
    pending: list[PendingRevision] = []
    pending_details: dict[str, str] = {}
    candidates: list[str] = []

    for revision in scope_topo:
        rid = revision.revision
        if rid in applied_in_scope:
            continue
        revision_effects = effects[rid]
        if revision_effects.error:
            reason = (
                "revision could not be inspected without executing it: "
                f"{revision_effects.error}"
            )
            pending.append(PendingRevision(rid, reason))
            pending_details[rid] = reason
            continue

        (
            any_present,
            all_present,
            table_keys,
            details,
            probes,
        ) = _presence_check(
            revision_effects, cache, inspector, impl, filters
        )
        table_names = tuple(sorted(name for _, name in table_keys))

        data_risk = any(
            _table_has_rows(connection, key)
            for key in revision_effects.data_tables
        )
        for table in probes:
            if _table_has_rows(
                connection, _table_key(None, table)
            ):
                data_risk = True
                break
        drop_ops: list[ops.DropTableOp] = [
            op
            for op in revision_effects.operations
            if isinstance(op, ops.DropTableOp)
        ]
        dropped_columns = [
            op
            for op in revision_effects.operations
            if isinstance(op, ops.DropColumnOp)
        ]
        drop_column_data = any(
            _table_has_rows(
                connection, _table_key(op.schema, op.table_name)
            )
            for op in dropped_columns
        )
        drops_data = any(
            _get_table(cache, inspector, *_table_key(op.schema, op.table_name))
            is not None
            for op in drop_ops
        )
        # a table dropped and re-created in the same revision is not a
        # data hazard; batch-based migrations do this routinely.
        only_recreated = bool(drop_ops) and all(
            any(
                isinstance(other, ops.CreateTableOp)
                and _table_key(other.schema, other.table_name)
                == _table_key(op.schema, op.table_name)
                for other in revision_effects.operations
            )
            for op in drop_ops
        )

        if data_risk:
            reason = (
                "row data already exists in the revision's target tables; "
                "re-running it would duplicate data"
            )
            pending.append(
                PendingRevision(
                    rid, reason, table_names, revision_effects.writes_data
                )
            )
            pending_details[rid] = reason
        elif drop_column_data:
            reason = (
                "the revision drops a column from a table that holds rows; "
                "operator review is required"
            )
            pending.append(PendingRevision(rid, reason, table_names, True))
            pending_details[rid] = reason
        elif drops_data and not only_recreated:
            reason = (
                "the revision drops a table that currently exists; operator "
                "review is required"
            )
            pending.append(PendingRevision(rid, reason, table_names, True))
            pending_details[rid] = reason
        elif any_present and all_present and revision_effects.has_structure:
            reason = (
                "structure is already present but there is no version table "
                "entry proving this revision ran"
            )
            pending.append(PendingRevision(rid, reason, table_names))
            pending_details[rid] = reason
        elif any_present and not all_present:
            reason = (
                "structure is partially present without a version table "
                "entry; the branch cannot be adopted as-is: "
                + "; ".join(details)
            )
            pending.append(PendingRevision(rid, reason, table_names))
            pending_details[rid] = reason
        else:
            candidates.append(rid)

    # A runnable revision is only a plan step when every one of its
    # ancestors within the scope is either proven recorded or itself an
    # earlier plan step.  Everything else is left pending.
    safe = set(applied_in_scope) - unverified_recorded
    plan_steps: list[str] = []
    blocked: set[str] = set()
    for revision in scope_topo:
        rid = revision.revision
        if rid in applied_in_scope:
            continue
        if rid not in candidates:
            blocked.add(rid)
            continue
        down_ids = {
            down
            for down in revision._normalized_down_revisions
            if down in scope_revisions
        }
        if down_ids.issubset(safe):
            plan_steps.append(rid)
            safe.add(rid)
        else:
            blocked.add(rid)

    blocking_issues: list[str] = []
    for proof in missing_proofs:
        if proof.revision in scope_revisions:
            blocking_issues.append(proof.detail)
    for rid in sorted(blocked):
        reason = pending_details.get(
            rid, "an ancestor is pending verification"
        )
        message = f"{rid}: {reason}"
        if message not in blocking_issues:
            blocking_issues.append(message)

    # Plan steps are drawn only from candidates: revisions whose target
    # tables hold no rows (unless the revision does not write data) and
    # whose target tables are absent rather than partially present.  A
    # revision that would drop an existing table is never a candidate.
    # Therefore every plan built here preserves data that is already
    # written.  Pending hazards are reported separately so the operator can
    # see when an unverified branch would put data at risk if forced.
    preserves_data = not any(
        pending_item.writes_data for pending_item in pending
    )
    adoptable = bool(plan_steps) or (
        not pending
        and not any(
            proof.revision in scope_revisions for proof in missing_proofs
        )
        and set(recorded_heads) == set(script_heads)
    )

    verified = tuple(sorted(applied_in_scope - unverified_recorded))
    unrecorded = tuple(
        revision.revision
        for revision in scope_topo
        if revision.revision not in applied_in_scope
    )

    scoped_proofs = [
        proof for proof in missing_proofs if proof.revision in scope_revisions
    ]

    unknown_heads = [
        proof for proof in missing_proofs if proof.kind == "revision"
    ]
    if unknown_heads:
        status = "blocked"
        ready = False
    elif not scoped_proofs and set(recorded_heads) == set(script_heads):
        status = "ready"
        ready = True
    elif scoped_proofs:
        status = "blocked"
        ready = False
    elif plan_steps:
        status = "resumable"
        ready = False
    elif pending:
        status = "pending"
        ready = False
    else:
        status = "blocked"
        ready = False

    fingerprint = hashlib.sha1(
        (
            "|".join(sorted(recorded_heads))
            + "||"
            + scope
            + "||"
            + "|".join(plan_steps)
            + "||"
            + "|".join(sorted(p.revision for p in pending))
            + "||"
            + "|".join(sorted(proof.revision for proof in missing_proofs))
        ).encode("utf-8")
    ).hexdigest()

    report = DeploymentDiagnosis(
        recorded_heads=recorded_heads,
        script_heads=script_heads,
        scope=scope,
        status=status,
        ready=ready,
        plan=DeploymentPlan(
            steps=tuple(plan_steps),
            preserves_data=preserves_data,
            adoptable=adoptable,
            blocking_issues=tuple(blocking_issues),
        ),
        missing_proofs=tuple(missing_proofs),
        pending_revisions=tuple(pending),
        resumable_revisions=tuple(plan_steps),
        verified_revisions=verified,
        unrecorded_revisions=unrecorded,
        reflection_requests=cache.requests - requests_before,
        fingerprint=fingerprint,
        notes=tuple(notes),
    )
    if verbose:
        util.msg(report.format_report())
    return report
