"""Row-level provenance for SQLite batch "move and copy" recreates.

Two successive batch recreates can leave the same value in a column while
each row got there by a different route: copied from the old column, computed
by the copy expression, or supplied by the new column's default.  A schema-only
view of the final table cannot distinguish those routes.  It also cannot
distinguish a stored ``NULL`` from a column that the ``INSERT ... SELECT``
never addressed.

This module records evidence while the migration runs and explains it
afterwards.  It deliberately does not ask Alembic what it intended:

* :class:`PlanRecorder` observes the rebuild's ``INSERT INTO ... SELECT`` and
  snapshots only the requested primary keys immediately before the insert;
* :func:`install_update_journal` records explicit updates between rebuilds,
  including updates that store the same literal that a default would have
  supplied (a before/after snapshot cannot see those);
* :func:`audit_reopened_database`, :func:`audit_offline_sql` and
  :func:`audit_incomplete_migration` turn the evidence into one finding per
  final cell and state which claims each artifact can support.

The audits never scan the product.  They read the requested keys and the
journal rows for those keys only.  Every finding names the stored value, its
origin, the old-column identity after each rename, the rebuild at which the
new basis took effect, and whether the claim is proven offline, by a reopened
database, or only for an unfinished temp table.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
import json
from pathlib import Path
import re
from typing import Any
from typing import Iterable
from typing import Literal

from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import inspect

Origin = Literal[
    "copied",
    "derived",
    "default",
    "explicit_null",
    "absent",
    "rewritten",
]
Proof = Literal["offline_sql", "reopened_database", "incomplete_migration"]

_TEMP = "_alembic_tmp_"
_JOURNAL = "_batch_provenance_journal"
_CHUNK = 400


# ---------------------------------------------------------------------------
# artifacts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnPlan:
    """What the rebuild does for one output column."""

    source: str | None
    expression: str | None
    type_: str
    default: str | None
    derived: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "expression": self.expression,
            "type": self.type_,
            "default": self.default,
            "derived": self.derived,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ColumnPlan":
        return cls(
            source=data["source"],
            expression=data["expression"],
            type_=data["type"],
            default=data["default"],
            derived=data["derived"],
        )


@dataclass(frozen=True)
class RebuildPlan:
    """One ``INSERT INTO _alembic_tmp_x ... SELECT ... FROM x``."""

    sequence: int
    table: str
    temp_table: str
    insert_columns: tuple[str, ...]
    select_expressions: tuple[str, ...]
    columns: dict[str, ColumnPlan]
    create_sql: str | None
    insert_sql: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "table": self.table,
            "temp_table": self.temp_table,
            "insert_columns": list(self.insert_columns),
            "select_expressions": list(self.select_expressions),
            "columns": {
                name: column.to_dict()
                for name, column in self.columns.items()
            },
            "create_sql": self.create_sql,
            "insert_sql": self.insert_sql,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RebuildPlan":
        return cls(
            sequence=data["sequence"],
            table=data["table"],
            temp_table=data["temp_table"],
            insert_columns=tuple(data["insert_columns"]),
            select_expressions=tuple(data["select_expressions"]),
            columns={
                name: ColumnPlan.from_dict(column)
                for name, column in data["columns"].items()
            },
            create_sql=data["create_sql"],
            insert_sql=data["insert_sql"],
        )


@dataclass(frozen=True)
class Snapshot:
    """The requested rows immediately before a rebuild."""

    stage: str
    table: str
    key_column: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    read_rows: int

    def row(self, key: Any) -> dict[str, Any] | None:
        try:
            key_index = self.columns.index(self.key_column)
        except ValueError:
            return None
        for row in self.rows:
            if _as_text(row[key_index]) == _as_text(key):
                return dict(zip(self.columns, row))
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "table": self.table,
            "key_column": self.key_column,
            "columns": list(self.columns),
            "rows": [[_json(value) for value in row] for row in self.rows],
            "read_rows": self.read_rows,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Snapshot":
        return cls(
            stage=data["stage"],
            table=data["table"],
            key_column=data["key_column"],
            columns=tuple(data["columns"]),
            rows=tuple(tuple(row) for row in data["rows"]),
            read_rows=data.get("read_rows", 0),
        )


@dataclass(frozen=True)
class JournalEvent:
    """One explicit UPDATE between two rebuilds."""

    key: str
    column: str
    old_value: str | None
    new_value: str | None
    phase: str
    changed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "column": self.column,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "phase": self.phase,
            "changed_at": self.changed_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JournalEvent":
        return cls(**data)


@dataclass(frozen=True)
class Trace:
    """Evidence captured while the sample passed through its rebuilds."""

    table: str
    key_column: str
    sample_keys: tuple[Any, ...]
    snapshots: tuple[Snapshot, ...]
    plans: tuple[RebuildPlan, ...]
    journal: tuple[JournalEvent, ...] = ()
    capture_reads: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "key_column": self.key_column,
            "sample_keys": [_json(key) for key in self.sample_keys],
            "snapshots": [snapshot.to_dict() for snapshot in self.snapshots],
            "plans": [plan.to_dict() for plan in self.plans],
            "journal": [event.to_dict() for event in self.journal],
            "capture_reads": self.capture_reads,
        }

    def write(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2))

    @classmethod
    def read(cls, path: str | Path) -> "Trace":
        return cls.from_dict(json.loads(Path(path).read_text()))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Trace":
        return cls(
            table=data["table"],
            key_column=data["key_column"],
            sample_keys=tuple(data["sample_keys"]),
            snapshots=tuple(
                Snapshot.from_dict(snapshot)
                for snapshot in data["snapshots"]
            ),
            plans=tuple(
                RebuildPlan.from_dict(plan) for plan in data["plans"]
            ),
            journal=tuple(
                JournalEvent.from_dict(event) for event in data["journal"]
            ),
            capture_reads=data.get("capture_reads", 0),
        )

    def advance(
        self,
        *,
        plans: Iterable[RebuildPlan],
        snapshots: Iterable[Snapshot],
        journal: Iterable[JournalEvent] = (),
        capture_reads: int = 0,
    ) -> "Trace":
        """Append the evidence of a later phase, renumbering its plans."""

        offset = len(self.plans)
        new_plans = [
            replace(plan, sequence=plan.sequence + offset) for plan in plans
        ]
        return replace(
            self,
            plans=self.plans + tuple(new_plans),
            snapshots=self.snapshots + tuple(snapshots),
            journal=self.journal + tuple(journal),
            capture_reads=self.capture_reads + capture_reads,
        )


@dataclass(frozen=True)
class Finding:
    """The audited explanation of one final cell."""

    key: str
    column: str
    value: Any
    value_type: str
    origin: Origin
    source_column: str | None
    source_value: Any
    identity: tuple[str, ...]
    rebuild: int | None
    adopted_at: str
    proof: Proof
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "column": self.column,
            "value": _json(self.value),
            "value_type": self.value_type,
            "origin": self.origin,
            "source_column": self.source_column,
            "source_value": _json(self.source_value),
            "identity": list(self.identity),
            "rebuild": self.rebuild,
            "adopted_at": self.adopted_at,
            "proof": self.proof,
            "detail": self.detail,
        }


@dataclass
class Audit:
    proof: Proof
    table: str
    schema: dict[str, str]
    findings: list[Finding] = field(default_factory=list)
    reads: dict[str, int] = field(default_factory=dict)
    unprovable: list[str] = field(default_factory=list)
    plans: list[RebuildPlan] = field(default_factory=list)

    def for_key(self, key: Any) -> list[Finding]:
        wanted = _as_text(key)
        return [finding for finding in self.findings if finding.key == wanted]

    def cell(self, key: Any, column: str) -> Finding:
        for finding in self.findings:
            if finding.key == _as_text(key) and finding.column == column:
                return finding
        raise KeyError((key, column))

    def to_dict(self) -> dict[str, Any]:
        return {
            "proof": self.proof,
            "table": self.table,
            "schema": self.schema,
            "findings": [finding.to_dict() for finding in self.findings],
            "reads": self.reads,
            "unprovable": self.unprovable,
            "plans": [plan.to_dict() for plan in self.plans],
        }

    def write(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2))


# --------------------------------------------------------------------------- #
# capture
# --------------------------------------------------------------------------- #


class PlanRecorder:
    """Observe batch rebuilds while reading only the requested sample keys."""

    def __init__(
        self,
        connection,
        *,
        table: str,
        key_column: str = "id",
        sample_keys: Iterable[Any] | None = None,
    ) -> None:
        self.connection = connection
        self.table = table
        self.key_column = key_column
        self.sample_keys = tuple(sample_keys or ())
        self.snapshots: list[Snapshot] = []
        self.plans: list[RebuildPlan] = []
        self.read_rows = 0
        self.statements: list[str] = []
        self._pending: tuple[str, Snapshot] | None = None
        self._pending_create: str | None = None

    def __enter__(self) -> "PlanRecorder":
        event.listen(
            self.connection, "before_cursor_execute", self._before_execute
        )
        event.listen(
            self.connection, "after_cursor_execute", self._after_execute
        )
        return self

    def __exit__(self, *arg: Any) -> None:
        event.remove(
            self.connection, "before_cursor_execute", self._before_execute
        )
        event.remove(
            self.connection, "after_cursor_execute", self._after_execute
        )

    def trace(self, *, journal: Iterable[JournalEvent] = ()) -> Trace:
        return Trace(
            table=self.table,
            key_column=self.key_column,
            sample_keys=self.sample_keys,
            snapshots=tuple(self.snapshots),
            plans=tuple(self.plans),
            journal=tuple(journal),
            capture_reads=self.read_rows,
        )

    def _before_execute(self, conn, cursor, statement, *arg: Any) -> None:
        normalized = " ".join(statement.split())
        self.statements.append(normalized)
        if not _is_rebuild(normalized):
            return
        source = _source_table(normalized)
        if source is None:
            return
        # The source table has already been created under the temporary
        # name at this point; use SQLite's own DDL for the target type and
        # default, since the temp table may not be reflectable while the
        # rebuild is in flight.
        temp = _temp_table(normalized)
        if temp is not None:
            create_sql = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = ?",
                (temp,),
            ).scalar()
            if create_sql:
                self.statements.append(" ".join(create_sql.split()))
        snapshot = _snapshot(
            conn,
            source,
            stage="before rebuild %d" % (len(self.plans) + 1),
            key_column=self.key_column,
            sample_keys=self.sample_keys,
        )
        self._pending = (normalized, snapshot)
        self.read_rows += snapshot.read_rows
        self._pending_create = create_sql if temp is not None else None

    def _after_execute(self, conn, cursor, statement, *arg: Any) -> None:
        normalized = " ".join(statement.split())
        if self._pending is None or self._pending[0] != normalized:
            return
        snapshot = self._pending[1]
        plan = _plan_from_statement(
            normalized,
            snapshot,
            statements=(
                [self._pending_create] if self._pending_create else []
            ),
            sequence=len(self.plans) + 1,
        )
        if plan is not None:
            self.plans.append(plan)
            self.snapshots.append(snapshot)
        self._pending = None
        self._pending_create = None


def record_rebuilds(
    connection,
    callback,
    *,
    table: str,
    key_column: str = "id",
    sample_keys: Iterable[Any] | None = None,
    journal: Iterable[JournalEvent] = (),
) -> tuple[Trace, Any]:
    """Run ``callback`` and return its trace and result."""

    recorder = PlanRecorder(
        connection,
        table=table,
        key_column=key_column,
        sample_keys=sample_keys,
    )
    with recorder:
        result = callback()
    return recorder.trace(journal=journal), result


def sample_keys_by_modulus(
    connection, table: str, modulus: int, residue: int = 0
) -> list[int]:
    """Return the deterministic ``id % modulus == residue`` sample."""

    return [
        row[0]
        for row in connection.exec_driver_sql(
            "SELECT id FROM %s WHERE id %% %d = %d ORDER BY id"
            % (_quote(table), modulus, residue)
        ).fetchall()
    ]


def install_update_journal(
    connection,
    table: str,
    columns: Iterable[str],
    *,
    key_column: str = "id",
    phase: str,
    journal_table: str = _JOURNAL,
) -> None:
    """Record every UPDATE of the named columns, including same-value ones."""

    connection.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS %s (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            row_key TEXT NOT NULL,
            column_name TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            phase TEXT NOT NULL,
            changed_at TEXT NOT NULL
        )
        """
        % _quote(journal_table)
    )
    connection.exec_driver_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS %s
        ON %s (row_key, column_name, phase, event_id)
        """
        % (
            _quote(journal_table + "_ix"),
            _quote(journal_table),
        )
    )
    for column in columns:
        trigger = _trigger_name(table, column)
        connection.exec_driver_sql('DROP TRIGGER IF EXISTS "%s"' % trigger)
        connection.exec_driver_sql(
            """
            CREATE TRIGGER "%s"
            AFTER UPDATE OF %s ON %s
            BEGIN
                INSERT INTO %s
                    (row_key, column_name, old_value, new_value, phase,
                     changed_at)
                VALUES (
                    CAST(NEW.%s AS TEXT),
                    '%s',
                    CAST(OLD.%s AS TEXT),
                    CAST(NEW.%s AS TEXT),
                    '%s',
                    strftime('%%Y-%%m-%%dT%%H:%%M:%%f', 'now')
                );
            END
            """
            % (
                trigger,
                _quote(column),
                _quote(table),
                _quote(journal_table),
                _quote(key_column),
                column,
                _quote(column),
                _quote(column),
                phase,
            )
        )


def drop_update_journal(
    connection, table: str, columns: Iterable[str]
) -> None:
    for column in columns:
        connection.exec_driver_sql(
            'DROP TRIGGER IF EXISTS "%s"' % _trigger_name(table, column)
        )


def read_journal(
    connection,
    *,
    keys: Iterable[Any],
    journal_table: str = _JOURNAL,
) -> tuple[list[JournalEvent], int]:
    """Read journal rows for the requested keys only."""

    wanted = [_as_text(key) for key in keys]
    if (
        not wanted
        or journal_table not in inspect(connection).get_table_names()
    ):
        return [], 0
    events: list[JournalEvent] = []
    read_rows = 0
    for chunk in _chunks(wanted):
        placeholders = ", ".join("?" for _ in chunk)
        rows = connection.exec_driver_sql(
            "SELECT row_key, column_name, old_value, new_value, phase, "
            "changed_at FROM %s WHERE row_key IN (%s) ORDER BY event_id"
            % (_quote(journal_table), placeholders),
            tuple(chunk),
        ).fetchall()
        read_rows += len(rows)
        events.extend(
            JournalEvent(
                key=str(row[0]),
                column=str(row[1]),
                old_value=row[2],
                new_value=row[3],
                phase=str(row[4]),
                changed_at=str(row[5]),
            )
            for row in rows
        )
    return events, read_rows


# --------------------------------------------------------------------------- #
# audits
# --------------------------------------------------------------------------- #


def audit_reopened_database(
    database: str,
    trace: Trace,
    *,
    keys: Iterable[Any] | None = None,
) -> Audit:
    """Audit the actual file after the migration connection was closed."""

    wanted = list(trace.sample_keys if keys is None else keys)
    engine = create_engine("sqlite:///%s" % database)
    read_rows = 0
    statements = 0
    try:
        with engine.connect() as connection:
            inspector = inspect(connection)
            if trace.table not in inspector.get_table_names():
                return Audit(
                    proof="reopened_database",
                    table=trace.table,
                    schema={},
                    unprovable=["the final table is not present"],
                    plans=list(trace.plans),
                )
            columns = tuple(
                column["name"]
                for column in inspector.get_columns(trace.table)
            )
            schema = {
                column["name"]: str(column["type"])
                for column in inspector.get_columns(trace.table)
            }
            rows, read_rows, statements = _read_keys(
                connection, trace.table, columns, wanted, trace.key_column
            )
            journal, journal_rows = read_journal(connection, keys=wanted)
            read_rows += journal_rows
            statements += 1 if journal_rows else 0
    finally:
        engine.dispose()

    findings = _explain(
        trace=trace,
        columns=columns,
        rows=rows,
        schema=schema,
        keys=wanted,
        proof="reopened_database",
        journal=list(trace.journal) + journal,
    )
    absent = [
        key
        for key in wanted
        if not any(
            _as_text(row[columns.index(trace.key_column)]) == _as_text(key)
            for row in rows
        )
    ]
    unprovable = []
    if absent:
        unprovable.append(
            "%d requested keys are absent from the final table"
            % len(absent)
        )
    return Audit(
        proof="reopened_database",
        table=trace.table,
        schema=schema,
        findings=findings,
        reads={
            "rows": read_rows + trace.capture_reads,
            "capture_rows": trace.capture_reads,
            "product_rows": read_rows,
            "statements": statements,
        },
        unprovable=unprovable,
        plans=list(trace.plans),
    )


def audit_offline_sql(
    sql: str,
    *,
    source_columns: Iterable[str],
    source_rows: Iterable[tuple[Any, ...]],
    keys: Iterable[Any],
) -> Audit:
    """Audit the plan emitted by ``--sql``.

    This can prove which expression or default each output column receives.
    It cannot prove a value stored by a database.
    """

    plans = parse_rebuild_sql(sql)
    if not plans:
        return Audit(
            proof="offline_sql",
            table="",
            schema={},
            unprovable=["no batch recreate INSERT ... SELECT was emitted"],
        )
    columns = tuple(source_columns)
    rows = tuple(tuple(row) for row in source_rows)
    wanted = [_as_text(key) for key in keys]
    key_column = columns[0] if columns else "id"
    key_index = columns.index(key_column)
    selected = [
        row for row in rows if _as_text(row[key_index]) in set(wanted)
    ]
    if not selected:
        return Audit(
            proof="offline_sql",
            table=plans[-1].table,
            schema=_plan_schema(plans[-1]),
            plans=plans,
            unprovable=["none of the requested keys occur in the source rows"],
        )
    findings: list[Finding] = []
    for key in wanted:
        source = next(
            (
                dict(zip(columns, row))
                for row in selected
                if _as_text(row[key_index]) == key
            ),
            None,
        )
        if source is None:
            continue
        for column, planned in plans[-1].columns.items():
            findings.append(
                _offline_finding(
                    key=key,
                    column=column,
                    planned=planned,
                    plan=plans[-1],
                    source=source,
                    schema=_plan_schema(plans[-1]),
                )
            )
    return Audit(
        proof="offline_sql",
        table=plans[-1].table,
        schema=_plan_schema(plans[-1]),
        findings=findings,
        reads={"rows": len(selected), "statements": 0},
        unprovable=[
            "offline SQL proves the emitted plan, not values stored in a "
            "database"
        ],
        plans=plans,
    )


def _offline_finding(
    *,
    key: str,
    column: str,
    planned: ColumnPlan,
    plan: RebuildPlan,
    source: dict[str, Any],
    schema: dict[str, str],
) -> Finding:
    """State what the emitted SQL proves about one cell."""

    if planned.derived:
        return Finding(
            key=key,
            column=column,
            value=None,
            value_type=schema.get(column, ""),
            origin="derived",
            source_column=_derived_basis(None, planned.expression),
            source_value=None,
            identity=(column,),
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof="offline_sql",
            detail="computed by %s" % planned.expression,
        )
    if planned.source is None:
        if planned.default is not None:
            return Finding(
                key=key,
                column=column,
                value=_literal(planned.default),
                value_type=schema.get(column, ""),
                origin="default",
                source_column=None,
                source_value=None,
                identity=(column,),
                rebuild=plan.sequence,
                adopted_at="rebuild %d" % plan.sequence,
                proof="offline_sql",
                detail="supplied by the new column default %s"
                % planned.default,
            )
        return Finding(
            key=key,
            column=column,
            value=None,
            value_type=schema.get(column, ""),
            origin="absent",
            source_column=None,
            source_value=None,
            identity=(column,),
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof="offline_sql",
            detail="the plan neither selects nor defaults this column",
        )
    if source.get(planned.source) is None:
        return Finding(
            key=key,
            column=column,
            value=None,
            value_type=schema.get(column, ""),
            origin="explicit_null",
            source_column=planned.source,
            source_value=None,
            identity=(column,),
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof="offline_sql",
            detail="the plan copies a NULL from the source column",
        )
    return Finding(
        key=key,
        column=column,
        value=source.get(planned.source),
        value_type=schema.get(column, ""),
        origin="copied",
        source_column=planned.source,
        source_value=source.get(planned.source),
        identity=(column,),
        rebuild=plan.sequence,
        adopted_at="rebuild %d" % plan.sequence,
        proof="offline_sql",
        detail="the plan copies %s" % planned.source,
    )


def audit_incomplete_migration(
    database: str,
    trace: Trace,
    *,
    keys: Iterable[Any] | None = None,
) -> Audit:
    """Audit a recreate that left its temp table behind.

    The temp table proves the insert, not the final table.
    """

    wanted = list(trace.sample_keys if keys is None else keys)
    engine = create_engine("sqlite:///%s" % database)
    read_rows = 0
    statements = 0
    try:
        with engine.connect() as connection:
            inspector = inspect(connection)
            temps = [
                name
                for name in inspector.get_table_names()
                if _TEMP in name
            ]
            if not temps:
                return Audit(
                    proof="incomplete_migration",
                    table=trace.table,
                    schema={},
                    unprovable=["no unfinished temporary table is present"],
                    plans=list(trace.plans),
                )
            temp = temps[-1]
            columns = tuple(
                column["name"] for column in inspector.get_columns(temp)
            )
            schema = {
                column["name"]: str(column["type"])
                for column in inspector.get_columns(temp)
            }
            rows, read_rows, statements = _read_keys(
                connection, temp, columns, wanted, trace.key_column
            )
            journal, journal_rows = read_journal(connection, keys=wanted)
            read_rows += journal_rows
            statements += 1 if journal_rows else 0
    finally:
        engine.dispose()

    findings = _explain(
        trace=trace,
        columns=columns,
        rows=rows,
        schema=schema,
        keys=wanted,
        proof="incomplete_migration",
        journal=list(trace.journal) + journal,
    )
    return Audit(
        proof="incomplete_migration",
        table=temp,
        schema=schema,
        findings=findings,
        reads={
            "rows": read_rows + trace.capture_reads,
            "capture_rows": trace.capture_reads,
            "product_rows": read_rows,
            "statements": statements,
        },
        unprovable=[
            "only the temporary table is proven; the final table was "
            "not produced"
        ],
        plans=list(trace.plans),
    )


def parse_rebuild_sql(sql: str) -> list[RebuildPlan]:
    """Parse batch recreate statements out of a ``--sql`` output string."""

    plans: list[RebuildPlan] = []
    creates: dict[str, str] = {}
    for statement in _statements(sql):
        normalized = " ".join(statement.split())
        if not normalized:
            continue
        if normalized.upper().startswith("CREATE TABLE "):
            name = _unquote(
                normalized[len("CREATE TABLE ") :].split("(", 1)[0]
            )
            creates[name] = normalized
        elif _is_rebuild(normalized):
            temp = _temp_table(normalized)
            source = _source_table(normalized)
            if temp is None or source is None:
                continue
            plan = _plan_from_statement(
                normalized,
                snapshot=None,
                statements=[creates.get(temp) or ""],
                sequence=len(plans) + 1,
            )
            if plan is not None:
                plans.append(plan)
    return plans


# --------------------------------------------------------------------------- #
# explanation
# --------------------------------------------------------------------------- #


def _explain(
    *,
    trace: Trace,
    columns: tuple[str, ...],
    rows: list[tuple[Any, ...]],
    schema: dict[str, str],
    keys: list[Any],
    proof: Proof,
    journal: list[JournalEvent],
) -> list[Finding]:
    if not trace.plans:
        return []
    key_index = (
        columns.index(trace.key_column)
        if trace.key_column in columns
        else 0
    )
    wanted = {_as_text(key) for key in keys}
    findings: list[Finding] = []
    for row in rows:
        key = _as_text(row[key_index])
        if key not in wanted:
            continue
        for index, column in enumerate(columns):
            findings.append(
                _explain_cell(
                    trace=trace,
                    key=key,
                    column=column,
                    value=row[index],
                    value_type=schema.get(column, ""),
                    proof=proof,
                    journal=journal,
                )
            )
    return findings


def _explain_cell(
    *,
    trace: Trace,
    key: str,
    column: str,
    value: Any,
    value_type: str,
    proof: Proof,
    journal: list[JournalEvent],
) -> Finding:
    plan = trace.plans[-1]
    planned = plan.columns.get(column)
    identity = _identity(trace, column)

    if planned is None:
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="absent",
            source_column=None,
            source_value=None,
            identity=identity,
            rebuild=None,
            adopted_at="not supplied by the rebuild",
            proof=proof,
            detail="the final rebuild did not insert this column",
        )

    if planned.derived:
        basis = _derived_basis(trace, planned.expression)
        detail = "computed by %s" % planned.expression
        if basis is not None and plan.sequence > 1:
            origin = _earlier_origin(
                trace,
                stage_index=len(trace.plans) - 1,
                key=key,
                column=basis,
                journal=journal,
            )
            if origin is not None and origin[0] == "rewritten":
                detail += "; the basis was rewritten between rebuilds"
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="derived",
            source_column=(
                source_identity(trace, plan.sequence, basis)
                if basis is not None
                else None
            ),
            source_value=(
                (trace.snapshots[len(trace.plans) - 1].row(key) or {}).get(
                    basis
                )
                if basis is not None
                else None
            ),
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof=proof,
            detail=detail,
        )

    if planned.source is None:
        if planned.default is not None:
            return Finding(
                key=key,
                column=column,
                value=value,
                value_type=value_type,
                origin="default",
                source_column=None,
                source_value=None,
                identity=identity,
                rebuild=plan.sequence,
                adopted_at="rebuild %d" % plan.sequence,
                proof=proof,
                detail="supplied by the new column default %s"
                % planned.default,
            )
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="explicit_null" if value is None else "absent",
            source_column=None,
            source_value=None,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof=proof,
            detail=(
                "the final rebuild neither selected nor defaulted "
                "this column"
            ),
        )

    final_snapshot = trace.snapshots[len(trace.plans) - 1]
    if final_snapshot.row(key) is None:
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="rewritten",
            source_column=planned.source,
            source_value=None,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="between rebuilds",
            proof=proof,
            detail="the source snapshot does not contain the requested key",
        )

    source_value = final_snapshot.row(key).get(planned.source, _MISSING)
    if source_value is _MISSING:
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="absent",
            source_column=planned.source,
            source_value=None,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof=proof,
            detail="the source snapshot has no column %s" % planned.source,
        )

    if _as_text(value) != _as_text(source_value):
        basis = _derived_basis(trace, planned.expression)
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="derived",
            source_column=(
                source_identity(trace, plan.sequence, basis)
                if basis is not None
                else planned.source
            ),
            source_value=source_value,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof=proof,
            detail="the product value differs from the value the plan copied",
        )

    if value is None:
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="explicit_null",
            source_column=planned.source,
            source_value=None,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="rebuild %d" % plan.sequence,
            proof=proof,
            detail="the copied source value is a stored NULL",
        )

    earlier = _earlier_origin(
        trace,
        stage_index=len(trace.plans) - 1,
        key=key,
        column=planned.source,
        journal=journal,
    )
    if earlier is None:
        return Finding(
            key=key,
            column=column,
            value=value,
            value_type=value_type,
            origin="copied",
            source_column=planned.source,
            source_value=source_value,
            identity=identity,
            rebuild=plan.sequence,
            adopted_at="before rebuild 1",
            proof=proof,
            detail="copied directly, without a value change",
        )
    origin, source_column, source_value_out, adopted_at, detail = earlier
    return Finding(
        key=key,
        column=column,
        value=value,
        value_type=value_type,
        origin=origin,
        source_column=source_column,
        source_value=source_value_out,
        identity=identity,
        rebuild=plan.sequence if origin != "rewritten" else None,
        adopted_at=adopted_at,
        proof=proof,
        detail=detail,
    )


def _earlier_origin(
    trace: Trace,
    *,
    stage_index: int,
    key: str,
    column: str,
    journal: list[JournalEvent],
):
    """Trace how ``column`` came to hold its value at ``stage_index``.

    ``stage_index`` counts completed rebuilds: ``0`` is the original table,
    ``1`` is the state immediately before rebuild 2, and so on.  The plan
    that produced ``snapshots[stage_index]`` is therefore
    ``plans[stage_index - 1]``.
    """

    if stage_index <= 0:
        row = trace.snapshots[0].row(key) or {}
        return (
            "copied",
            column,
            row.get(column),
            "before rebuild 1",
            "the value was present in the original table",
        )

    phase = "between rebuild %d and %d" % (stage_index, stage_index + 1)
    snapshot = trace.snapshots[stage_index]
    current = snapshot.row(key) or {}
    value = current.get(column, _MISSING)

    event = _journal_event(journal, key, column, phase)
    if event is not None and _as_text(event.new_value) == _as_text(value):
        detail = "an explicit UPDATE is recorded in the change journal"
        if _as_text(event.old_value) != _as_text(event.new_value):
            detail = (
                "rewritten from %s to %s between rebuilds"
                % (event.old_value, event.new_value)
            )
        return (
            "rewritten",
            column,
            event.new_value,
            phase,
            detail,
        )

    producing = trace.plans[stage_index - 1]
    planned = producing.columns.get(column)
    if planned is None:
        return None
    if planned.derived:
        return (
            "derived",
            source_identity(trace, producing.sequence, planned.source),
            value,
            "rebuild %d" % producing.sequence,
            "computed by %s" % planned.expression,
        )
    if planned.source is None:
        if planned.default is not None:
            return (
                "default",
                None,
                None,
                "rebuild %d" % producing.sequence,
                "supplied by the new column default %s" % planned.default,
            )
        return None

    before = trace.snapshots[stage_index - 1].row(key) or {}
    copied = before.get(planned.source, _MISSING)
    if _as_text(value) != _as_text(copied):
        return (
            "rewritten",
            planned.source,
            copied if copied is not _MISSING else None,
            phase,
            "the snapshot differs from the value this rebuild would copy",
        )
    return _earlier_origin(
        trace,
        stage_index=stage_index - 1,
        key=key,
        column=planned.source,
        journal=journal,
    )


def _journal_event(
    journal: list[JournalEvent], key: str, column: str, phase: str
) -> JournalEvent | None:
    matches = [
        event
        for event in journal
        if event.key == key
        and event.column == column
        and event.phase == phase
    ]
    if not matches:
        return None
    return max(matches, key=lambda event: event.changed_at)


def _identity(trace: Trace, final_column: str) -> tuple[str, ...]:
    """Return the names the final column had before each rebuild."""

    names = [final_column]
    column = final_column
    for plan in reversed(trace.plans):
        planned = plan.columns.get(column)
        if planned is None:
            break
        if planned.source is None:
            names.append("<new %s>" % column)
            break
        column = planned.source
        names.append(column)
    return tuple(reversed(names))


def source_identity(
    trace: Trace, sequence: int, column: str | None
) -> str | None:
    """The name of ``column`` as it existed before rebuild ``sequence``."""

    if column is None:
        return None
    current = column
    for plan in reversed(trace.plans[:sequence]):
        planned = plan.columns.get(current)
        if planned is None or planned.source is None:
            break
        current = planned.source
    return current


# --------------------------------------------------------------------------- #
# statement and schema parsing
# --------------------------------------------------------------------------- #


def _plan_from_statement(
    statement: str,
    snapshot: Snapshot | None,
    *,
    statements: list[str],
    sequence: int,
) -> RebuildPlan | None:
    temp = _temp_table(statement)
    table = _source_table(statement)
    if temp is None or table is None:
        return None
    insert_columns, select_expressions = _parse_insert_select(statement)
    create_sql = _create_before(statements, temp, statement)
    create_columns = _columns_from_create(create_sql)
    columns: dict[str, ColumnPlan] = {}
    for index, insert_column in enumerate(insert_columns):
        expression = (
            select_expressions[index]
            if index < len(select_expressions)
            else None
        )
        source = _expression_source(expression)
        columns[insert_column] = ColumnPlan(
            source=source,
            expression=expression,
            type_=create_columns.get(insert_column, {}).get("type", ""),
            default=create_columns.get(insert_column, {}).get("default"),
            derived=_expression_is_derived(expression),
        )
    for name, details in create_columns.items():
        if name not in columns and details.get("default") is not None:
            columns[name] = ColumnPlan(
                source=None,
                expression=None,
                type_=details.get("type", ""),
                default=details.get("default"),
                derived=False,
            )
    return RebuildPlan(
        sequence=sequence,
        table=table,
        temp_table=temp,
        insert_columns=tuple(insert_columns),
        select_expressions=tuple(select_expressions),
        columns=columns,
        create_sql=create_sql,
        insert_sql=statement,
    )


def _is_rebuild(statement: str) -> bool:
    upper = statement.upper()
    return (
        upper.startswith("INSERT INTO ")
        and _TEMP in statement
        and " SELECT " in upper
    )


def _temp_table(statement: str) -> str | None:
    upper = statement.upper()
    index = upper.find("INSERT INTO ")
    if index == -1:
        return None
    tail = statement[index + len("INSERT INTO ") :]
    name = tail.split("(", 1)[0].strip().split()[0]
    return _unquote(name)


def _source_table(statement: str) -> str | None:
    upper = statement.upper()
    index = upper.rfind(" FROM ")
    if index == -1:
        return None
    name = statement[index + len(" FROM ") :].strip().split()[0]
    name = _unquote(name)
    return None if _TEMP in name else name


def _parse_insert_select(statement: str) -> tuple[list[str], list[str]]:
    upper = statement.upper()
    values_start = statement.find("(", upper.find("INSERT INTO "))
    select_start = upper.find("SELECT ")
    from_index = upper.rfind(" FROM ")
    if values_start == -1 or select_start == -1 or from_index == -1:
        return [], []
    values_end = _matching_paren(statement, values_start)
    if values_end == -1:
        return [], []
    insert_columns = [
        _unquote(part.strip())
        for part in _split_top(statement[values_start + 1 : values_end])
    ]
    select_expressions = [
        part.strip()
        for part in _split_top(statement[select_start + 7 : from_index])
    ]
    return insert_columns, select_expressions


def _expression_is_derived(expression: str | None) -> bool:
    """A bare column reference is a copy; a CAST or computation is derived."""

    if expression is None:
        return False
    core = _strip_alias(expression.strip())
    if core.upper().startswith("CAST("):
        return True
    return any(char in core for char in "()+-*/")


def _derived_basis(trace: Trace, expression: str | None) -> str | None:
    """Find the source column a derived expression reads.

    A ``CAST(x AS type) AS alias`` expression still has ``x`` as its basis;
    a pure function of several columns has no single basis and returns
    ``None``.
    """

    return _expression_source(expression)


def _strip_alias(expression: str) -> str:
    """Remove a top-level ``AS alias`` without splitting inside CAST(...)."""

    depth = 0
    upper = expression.upper()
    for index in range(len(expression) - 2):
        char = expression[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and upper[index : index + 4] == " AS ":
            return expression[:index].strip()
    return expression.strip()


def _expression_source(expression: str | None) -> str | None:
    if expression is None:
        return None
    core = _strip_alias(expression.strip())
    if core.upper().startswith("CAST("):
        open_index = core.upper().find("CAST(") + len("CAST")
        close = _matching_paren(core, open_index)
        if close != -1:
            core = _strip_alias(core[open_index + 1 : close])
    if not core or " " in core or any(char in core for char in "()+-*/"):
        return None
    return _unquote(core.rsplit(".", 1)[-1])


def _columns_from_create(
    statement: str | None,
) -> dict[str, dict[str, str]]:
    if not statement:
        return {}
    start = statement.find("(")
    end = _matching_paren(statement, start)
    if start == -1 or end == -1:
        return {}
    columns: dict[str, dict[str, str]] = {}
    for part in _split_top(statement[start + 1 : end]):
        upper = part.upper()
        if upper.startswith(
            ("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CONSTRAINT", "CHECK")
        ):
            continue
        tokens = part.split(None, 1)
        if len(tokens) < 2:
            continue
        name, definition = _unquote(tokens[0]), tokens[1]
        default = _find_default(definition)
        type_ = definition
        for marker in (" DEFAULT ", " NOT NULL", " NULL", " PRIMARY KEY"):
            index = type_.upper().find(marker)
            if index != -1:
                type_ = type_[:index]
        columns[name] = {"type": type_.strip(), "default": default}
    return columns


def _find_default(definition: str) -> str | None:
    upper = definition.upper()
    index = upper.find(" DEFAULT ")
    if index == -1:
        return None
    tail = definition[index + len(" DEFAULT ") :].strip()
    if tail.startswith("("):
        close = _matching_paren(tail, 0)
        return tail[: close + 1] if close != -1 else None
    return tail.split()[0].rstrip(";,")


def _create_before(
    statements: list[str], temp_table: str, insert_statement: str
) -> str | None:
    for statement in reversed(statements):
        if statement == insert_statement:
            continue
        if statement.upper().startswith("CREATE TABLE "):
            name = _unquote(
                statement[len("CREATE TABLE ") :].split("(", 1)[0]
            )
            if name == temp_table:
                return statement
    return None


# --------------------------------------------------------------------------- #
# reading and formatting
# --------------------------------------------------------------------------- #


def _read_keys(
    connection,
    table: str,
    columns: tuple[str, ...],
    keys: list[Any],
    key_column: str,
) -> tuple[list[tuple[Any, ...]], int, int]:
    rows: list[tuple[Any, ...]] = []
    statements = 0
    for chunk in _chunks(keys):
        placeholders = ", ".join("?" for _ in chunk)
        result = connection.exec_driver_sql(
            "SELECT * FROM %s WHERE %s IN (%s) ORDER BY %s"
            % (
                _quote(table),
                _quote(key_column),
                placeholders,
                _quote(key_column),
            ),
            tuple(chunk),
        )
        rows.extend(tuple(row) for row in result.fetchall())
        statements += 1
    return rows, len(rows), statements


def _snapshot(
    connection,
    table: str,
    *,
    stage: str,
    key_column: str,
    sample_keys: Iterable[Any],
) -> Snapshot:
    inspector = inspect(connection)
    columns = tuple(
        column["name"] for column in inspector.get_columns(table)
    )
    key = key_column if key_column in columns else columns[0]
    keys = list(sample_keys)
    if keys:
        rows: list[tuple[Any, ...]] = []
        for chunk in _chunks(keys):
            placeholders = ", ".join("?" for _ in chunk)
            result = connection.exec_driver_sql(
                "SELECT * FROM %s WHERE %s IN (%s) ORDER BY %s"
                % (_quote(table), _quote(key), placeholders, _quote(key)),
                tuple(chunk),
            )
            rows.extend(tuple(row) for row in result.fetchall())
    else:
        rows = [
            tuple(row)
            for row in connection.exec_driver_sql(
                "SELECT * FROM %s ORDER BY %s" % (_quote(table), _quote(key))
            ).fetchall()
        ]
    return Snapshot(
        stage=stage,
        table=table,
        key_column=key,
        columns=columns,
        rows=tuple(rows),
        read_rows=len(rows),
    )


def _plan_schema(plan: RebuildPlan) -> dict[str, str]:
    return {name: column.type_ for name, column in plan.columns.items()}


def _chunks(values: Iterable[Any], size: int = _CHUNK):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _statements(sql: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    for char in sql:
        current.append(char)
        if char == ";":
            statements.append("".join(current).strip())
            current = []
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def _split_top(fragment: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in fragment:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def _matching_paren(fragment: str, start: int) -> int:
    if start < 0:
        return -1
    depth = 0
    for index in range(start, len(fragment)):
        if fragment[index] == "(":
            depth += 1
        elif fragment[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _quote(name: str) -> str:
    return '"%s"' % name.replace('"', '""')


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'`":
        return name[1:-1]
    return name[1:-1] if name[:1] == "[" else name


def _trigger_name(table: str, column: str) -> str:
    return "_batch_provenance_%s_%s" % (
        re.sub(r"[^A-Za-z0-9_]", "_", table),
        re.sub(r"[^A-Za-z0-9_]", "_", column),
    )


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _json(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _literal(default: str) -> Any:
    value = default.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    if value.lower() in ("null", "none"):
        return None
    for kind in (int, float):
        try:
            return kind(value)
        except ValueError:
            pass
    return value


_MISSING = object()
