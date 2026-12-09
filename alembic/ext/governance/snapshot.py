"""Scoped, provenance-bearing schema snapshots.

A :class:`SchemaSnapshot` reflects only the namespaces covered by one
approved :class:`~.scope.ScopeGate`.  Reflection goes through Alembic's
own :class:`~alembic.autogenerate.compare.util._InspectorConv`, so the
exact same cached inspector can later drive an autogenerate run without
a second round trip.

Every reflected table is recorded as :class:`TableEvidence`: its real
structure, how it was reflected and a structural checksum.  The whole
snapshot is itself checksummed, which is what lets an old report be
replayed against the structure captured at the time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
import functools
from typing import Any
from typing import Callable
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy import inspect
from sqlalchemy import MetaData
from sqlalchemy import Table

from ...autogenerate.compare.util import _INSP_KEYS
from ...autogenerate.compare.util import _InspectorConv
from .authorization import digest
from .scope import qualified_name

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine import Dialect
    from sqlalchemy.engine import Inspector

    from ...migration import MigrationContext
    from .scope import ScopeGate

#: Reflection methods that touch per-table structure.  Listing methods
#: (``get_schema_names`` / ``get_table_names``) are counted separately.
_REFLECTION_METHOD_PREFIXES = ("get_", "get_multi_")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReflectionBudget:
    """Counts reflection calls and real SQL round trips.

    Two counters are maintained:

    * :attr:`calls` counts Python-level ``get_*`` inspector calls,
      including ones served by Alembic's pre-cache;
    * :attr:`sql_round_trips` counts actual ``before_cursor_execute``
      events, i.e. real database traffic.  A scoped autogenerate run
      that reuses this review's inspector adds zero SQL round trips.

    It also models how many calls an unscoped review of the same
    database would issue, using the same 50% heuristic as
    :meth:`~alembic.autogenerate.compare.util._InspectorConv._pre_cache`.
    """

    def __init__(self, connection: Connection, inspector: Inspector) -> None:
        self._inspector = inspector
        self._connection = connection
        self.calls = 0
        self.sql_round_trips = 0
        self.by_method: dict[str, int] = {}
        self._wrap()
        event.listen(connection, "before_cursor_execute", self._count_sql)

    def detach(self) -> None:
        """Unregister the SQL counter from the shared connection.

        The inspector method counters stay in place (they are harmless
        thin wrappers), but the connection event is removed so repeated
        reviews on one connection do not accumulate listeners.
        """

        event.remove(
            self._connection, "before_cursor_execute", self._count_sql
        )

    def _count_sql(
        self,
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        self.sql_round_trips += 1

    def _wrap(self) -> None:
        inspector = self._inspector
        for attr in dir(inspector):
            if not attr.startswith(_REFLECTION_METHOD_PREFIXES):
                continue
            if attr in ("get_options",):
                continue
            original = getattr(inspector, attr)
            if not callable(original):
                continue
            setattr(
                inspector,
                attr,
                self._make_counter(attr, original),
            )

    def _make_counter(
        self, name: str, original: Callable[..., Any]
    ) -> Callable[..., Any]:
        @functools.wraps(original)
        def counting(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            self.by_method[name] = self.by_method.get(name, 0) + 1
            return original(*args, **kwargs)

        return counting

    def full_review_estimate(
        self,
        table_counts: dict[str | None, int],
        total_tables: int,
    ) -> int:
        """Estimate the Python call count an unscoped review would issue.

        ``table_counts`` maps every schema in the database to the number
        of tables it holds.  The estimate mirrors
        :meth:`_InspectorConv._pre_cache`: a schema uses one bulk
        ``get_multi_*`` call per reflection category only when the
        dialect overrides the bulk method and more than half of the
        tables would be loaded; otherwise it pays one single-object call
        per table per category.
        """

        inspector = self._inspector
        listing_calls = 1 + len(table_counts)  # schemas + tables per schema
        reflection_calls = 0
        for _schema, count in table_counts.items():
            for key in _INSP_KEYS:
                multi_name = f"get_multi_{key}"
                single_name = f"get_{key}"
                fraction = 1.0 if total_tables else 0.0
                uses_bulk = (
                    fraction > 0.5
                    and inspector.dialect._overrides_default(multi_name)
                )
                if uses_bulk:
                    reflection_calls += 1
                elif inspector.dialect._overrides_default(single_name):
                    reflection_calls += count
        return listing_calls + reflection_calls

    def full_review_sql_estimate(
        self,
        total_tables: int,
        listing_sql: int,
        scoped_structural_sql: int,
        scoped_table_count: int,
    ) -> int:
        """Estimate real SQL round trips for a cold unscoped review.

        Listing cost (schemas + table names) is constant and paid in
        full by either review.  Structural cost scales with the number
        of tables, so the measured per-table SQL cost of the scoped
        reflection is extrapolated over every table in the database.
        """

        if scoped_table_count == 0:
            return listing_sql
        per_table_sql = scoped_structural_sql / scoped_table_count
        structural_estimate = round(per_table_sql * total_tables)
        return listing_sql + structural_estimate

    def ratio_vs_full(self, full_review_calls: int) -> float:
        if not full_review_calls:
            return 0.0
        return self.calls / full_review_calls


@dataclass(frozen=True)
class TableEvidence:
    """The real reflected structure of one table."""

    schema: str | None
    table_name: str
    owner: str
    columns: tuple[tuple[str, str, bool, bool, str | None], ...]
    reflected_by: str
    checksum: str

    @property
    def qualified(self) -> str:
        return qualified_name(self.schema, self.table_name)

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "table_name": self.table_name,
            "qualified_name": self.qualified,
            "owner": self.owner,
            "reflected_by": self.reflected_by,
            "columns": [
                {
                    "name": name,
                    "type": type_text,
                    "nullable": nullable,
                    "primary_key": primary_key,
                    "server_default": server_default,
                }
                for name, type_text, nullable, primary_key, server_default in (
                    self.columns
                )
            ],
            "checksum": self.checksum,
        }


@dataclass(frozen=True)
class SchemaSnapshot:
    """Everything reflected under one approved scope."""

    scope_owner: str
    namespaces: tuple[str | None, ...]
    captured_at: str
    dialect_name: str
    dialect_driver: str
    observed_schemas: tuple[str | None, ...]
    table_counts: dict[str | None, int]
    tables: dict[tuple[str | None, str], TableEvidence]
    reflection_calls: int
    reflection_sql_round_trips: int
    structural_sql_round_trips: int
    reflection_by_method: dict[str, int]
    full_review_call_estimate: int
    full_review_sql_estimate: int
    checksum: str

    @property
    def table_keys(self) -> tuple[tuple[str | None, str], ...]:
        return tuple(sorted(self.tables))

    @property
    def reflection_ratio(self) -> float:
        if not self.full_review_call_estimate:
            return 0.0
        return self.reflection_calls / self.full_review_call_estimate

    @property
    def sql_ratio(self) -> float:
        """Scoped SQL round trips vs the extrapolated full-review cost.

        The full figure extrapolates the scoped review's measured
        per-table structural cost over every table in the database, so
        the fraction stays meaningful on small databases where fixed
        listing cost would otherwise dominate.  Because the full review
        reflects every table the scoped one does and more, this ratio is
        always at most 1 without any artificial capping.
        """

        if not self.full_review_sql_estimate:
            return 0.0
        return (
            self.reflection_sql_round_trips
            / self.full_review_sql_estimate
        )

    def evidence_for(
        self, schema: str | None, table_name: str
    ) -> TableEvidence:
        return self.tables[(schema, table_name)]

    def as_dict(self) -> dict[str, object]:
        return {
            "scope_owner": self.scope_owner,
            "namespaces": list(self.namespaces),
            "captured_at": self.captured_at,
            "dialect": {
                "name": self.dialect_name,
                "driver": self.dialect_driver,
            },
            "observed_schemas": list(self.observed_schemas),
            "table_counts": {
                (schema if schema is not None else ""): count
                for schema, count in sorted(
                    self.table_counts.items(),
                    key=lambda item: item[0] or "",
                )
            },
            "reflection": {
                "calls": self.reflection_calls,
                "sql_round_trips": self.reflection_sql_round_trips,
                "structural_sql_round_trips": (
                    self.structural_sql_round_trips
                ),
                "by_method": dict(sorted(self.reflection_by_method.items())),
                "full_review_call_estimate": self.full_review_call_estimate,
                "full_review_sql_estimate": self.full_review_sql_estimate,
                "ratio_vs_full_review": round(self.reflection_ratio, 6),
                "sql_ratio_vs_full_review": round(self.sql_ratio, 6),
            },
            "tables": [
                self.tables[key].as_dict() for key in self.table_keys
            ],
            "checksum": self.checksum,
        }


@dataclass
class GovernedReview:
    """A scope gate, the inspector it used and the snapshot it produced.

    Holding all three together lets a later scoped autogenerate run
    reuse :attr:`inspector` (and its pre-populated cache) instead of
    reflecting the same tables twice.  :attr:`budget` keeps counting, so
    tests can assert that autogenerate issues no additional reflection.
    """

    gate: ScopeGate
    inspector: Inspector
    snapshot: SchemaSnapshot
    budget: ReflectionBudget


def _column_signature(column: Any) -> tuple[str, str, bool, bool, str | None]:
    server_default = None
    if column.server_default is not None:
        server_default = str(column.server_default.arg)
    return (
        column.name,
        column.type.compile(),
        column.nullable,
        column.primary_key,
        server_default,
    )


def reflect_governed_scope(
    migration_context: MigrationContext,
    gate: ScopeGate,
    *,
    clock: Callable[[], str] = _utc_now,
) -> GovernedReview:
    """Reflect exactly the namespaces covered by ``gate``.

    The returned review carries the reflected :class:`~sqlalchemy.Table`
    objects on its inspector cache, so a subsequent scoped autogenerate
    run reuses the reflection instead of issuing new calls.
    """

    connection: Connection = migration_context.bind
    inspector: Inspector = inspect(connection)
    dialect: Dialect = connection.dialect
    budget = ReflectionBudget(connection, inspector)
    conv = _InspectorConv(inspector)

    observed_schemas = set(inspector.get_schema_names())
    default_schema = dialect.default_schema_name
    observed_schemas.discard(default_schema)
    observed_schemas.add(None)

    in_scope_schemas = sorted(
        (
            schema
            for schema in observed_schemas
            if gate.covers_namespace(schema)
        ),
        key=lambda item: item or "",
    )

    all_table_counts: dict[str | None, int] = {}
    scoped_tables: dict[str | None, list[str]] = {}
    available_by_schema: dict[str | None, set[str]] = {}
    for schema in sorted(observed_schemas, key=lambda item: item or ""):
        available = set(inspector.get_table_names(schema=schema))
        all_table_counts[schema] = len(available)
        available_by_schema[schema] = available
        if schema in in_scope_schemas:
            scoped_tables[schema] = [
                name
                for name in available
                if gate.include_name(
                    name, "table", {"schema_name": schema}
                )
            ]

    # Listing (schema/table names) is complete here and costs the same
    # for a scoped or unscoped review.  Everything below is structural
    # reflection, which the scoped run only pays for in-scope tables.
    listing_sql = budget.sql_round_trips

    reflected_metadata = MetaData()
    evidence: dict[tuple[str | None, str], TableEvidence] = {}
    reflected_by = (
        f"{dialect.name} inspector via "
        f"{_InspectorConv.__module__}.{_InspectorConv.__name__}"
    )
    for schema in in_scope_schemas:
        conv.pre_cache_tables(
            schema, scoped_tables[schema], available_by_schema[schema]
        )
        for table_name in scoped_tables[schema]:
            table = Table(
                table_name, reflected_metadata, schema=schema
            )
            event.listen(
                table,
                "column_reflect",
                migration_context.impl._compat_autogen_column_reflect(
                    inspector
                ),
            )
            conv.reflect_table(table)

            columns = tuple(
                _column_signature(column)
                for column in table.c
                if not column.system
            )
            evidence[(schema, table_name)] = TableEvidence(
                schema=schema,
                table_name=table_name,
                owner=gate.owner,
                columns=columns,
                reflected_by=reflected_by,
                checksum=digest(
                    {
                        "schema": schema,
                        "table_name": table_name,
                        "columns": columns,
                    }
                ),
            )

    structural_sql = budget.sql_round_trips - listing_sql
    total_tables = sum(all_table_counts.values())
    scoped_table_count = len(evidence)
    full_call_estimate = budget.full_review_estimate(
        all_table_counts, total_tables
    )
    full_sql_estimate = budget.full_review_sql_estimate(
        total_tables=total_tables,
        listing_sql=listing_sql,
        scoped_structural_sql=structural_sql,
        scoped_table_count=scoped_table_count,
    )
    namespaces = tuple(
        sorted(gate.namespaces, key=lambda item: item or "")
    )
    checksum = digest(
        {
            "scope_owner": gate.owner,
            "pin": gate.pin.__dict__,
            "namespaces": namespaces,
            "tables": {
                f"{schema or ''}.{name}": item.checksum
                for (schema, name), item in evidence.items()
            },
        }
    )
    # reflection is finished; stop counting on the shared connection while
    # the cached inspector remains available for the autogenerate pass.
    budget.detach()
    return GovernedReview(
        gate=gate,
        inspector=inspector,
        budget=budget,
        snapshot=SchemaSnapshot(
            scope_owner=gate.owner,
            namespaces=namespaces,
            captured_at=clock(),
            dialect_name=dialect.name,
            dialect_driver=dialect.driver,
            observed_schemas=tuple(
                sorted(observed_schemas, key=lambda item: item or "")
            ),
            table_counts=dict(all_table_counts),
            tables=evidence,
            reflection_calls=budget.calls,
            reflection_sql_round_trips=budget.sql_round_trips,
            structural_sql_round_trips=structural_sql,
            reflection_by_method=dict(budget.by_method),
            full_review_call_estimate=full_call_estimate,
            full_review_sql_estimate=full_sql_estimate,
            checksum=checksum,
        ),
    )
