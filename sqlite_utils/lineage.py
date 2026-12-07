"""
Row-level lineage for ``Database.query()`` calls over UNION ALL quantity views.

The application query itself is never altered: it keeps returning only the
columns the view exposes (for the quantity view, ``site`` and ``quantity``),
with its original ``DISTINCT`` / ``WHERE`` / ``ORDER BY`` / ``LIMIT`` shape.

Lineage is observed with a separate *provenance probe* executed through the
same :class:`~sqlite_utils.db.Database` connection, with the same bound
parameters. Every branch of the ``UNION ALL`` is projected with its source
table, source row identity, branch label, the stored raw value and the value
the branch actually yields (which may be the result of a registered
conversion function). Filter-only columns (such as the date column used by
the outer ``WHERE``) are carried alongside the contribution as
``filter_values`` instead of being promoted to output columns.

The probe aggregates provenance per distinct output key with
``GROUP BY`` + ``json_group_array``. Its groups therefore have exactly the
cardinality of the view's ``DISTINCT`` result: source row ids are never added
to the ``DISTINCT`` projection (doing so would split one output row into one
row per source and change the result). Provenance comes from the rows the
probe returns - never from counting calls to a registered function.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Sequence

from .db import Database, quote_identifier

CONTRIBUTIONS_KEY = "contributions"


def _sql_string_literal(value: str) -> str:
    """Render a Python string as a single-quoted SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def _identity_sort_key(row_id: Any) -> tuple[int, str]:
    # Deterministic ordering that mixes integer and text primary keys safely.
    return (0 if isinstance(row_id, int) and not isinstance(row_id, bool) else 1, str(row_id))


@dataclass(frozen=True)
class SourceRef:
    """Identity of one source row that fed an output row."""

    table: str
    row_id: Any
    branch: str

    def to_dict(self) -> dict[str, Any]:
        return {"table": self.table, "row_id": self.row_id, "branch": self.branch}


@dataclass(frozen=True)
class Contribution:
    """One actual source row contributing to a returned view row.

    ``raw_value`` is the value read from the source column. ``quantity`` is
    the value the branch expression produced for that row - for a converted
    branch this is the real result of the registered conversion function as
    evaluated by SQLite. ``filter_values`` holds columns that only participate
    in the outer filter (for example the date column), recorded separately
    from the output columns.
    """

    source: SourceRef
    raw_value: Any
    quantity: Any
    filter_values: dict[str, Any] = field(default_factory=dict)

    @property
    def branch(self) -> str:
        return self.source.branch

    @property
    def source_table(self) -> str:
        return self.source.table

    @property
    def source_row(self) -> Any:
        return self.source.row_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch": self.source.branch,
            "source_table": self.source.table,
            "source_row": self.source.row_id,
            "raw_value": self.raw_value,
            "quantity": self.quantity,
            "filter_values": dict(self.filter_values),
        }


@dataclass(frozen=True)
class RowLineage:
    """Lineage for one row actually returned by the application query."""

    row: dict[str, Any]
    key: tuple[Any, ...]
    contributions: tuple[Contribution, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": dict(self.row),
            "key": list(self.key),
            "contributions": [contribution.to_dict() for contribution in self.contributions],
        }


@dataclass
class LineageReport:
    """Observed output rows aligned with their per-row lineage."""

    view_name: str
    sql: str
    probe_sql: str
    params: dict[str, Any] | Sequence[Any] | None
    rows: list[dict[str, Any]]
    lineages: list[RowLineage]

    def lineage_for(self, **key_values: Any) -> RowLineage:
        """Return the lineage of the output row matching ``key_values``.

        Raises ``KeyError`` when no returned row matches - for example when
        the requested key fell outside the current page.
        """
        for lineage in self.lineages:
            if all(lineage.row.get(key) == value for key, value in key_values.items()):
                return lineage
        raise KeyError(key_values)

    def contributions_for(self, **key_values: Any) -> list[Contribution]:
        return list(self.lineage_for(**key_values).contributions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "view": self.view_name,
            "sql": self.sql,
            "probe_sql": self.probe_sql,
            "params": self.params,
            "rows": [dict(row) for row in self.rows],
            "lineage": [lineage.to_dict() for lineage in self.lineages],
        }


@dataclass(frozen=True)
class LineageBranch:
    """One branch of the source ``UNION ALL``.

    :param label: Stable branch name recorded on every contribution
        (for example ``"direct"`` or ``"converted"``).
    :param table: Source table name.
    :param quantity_expr: SQL expression yielding the branch's quantity,
        e.g. ``"quantity"`` or ``"convert_quantity(raw_quantity)"``.
    :param identity_column: Primary key / rowid column identifying a source
        row.
    :param raw_expr: SQL expression yielding the pre-conversion raw value;
        defaults to ``quantity_expr`` for a direct branch.
    :param filter_columns: Columns carried through the union that are only
        used by the outer filter (for example ``("observed_on",)``).
    """

    label: str
    table: str
    quantity_expr: str
    identity_column: str = "id"
    raw_expr: str | None = None
    filter_columns: tuple[str, ...] = ("observed_on",)

    def raw_expression(self) -> str:
        return self.raw_expr if self.raw_expr is not None else self.quantity_expr

    def union_select(self) -> str:
        """Select list for this branch inside the application view query."""
        select_items = [
            f'{quote_identifier("site")} AS {quote_identifier("site")}',
            f"{self.quantity_expr} AS {quote_identifier('quantity')}",
        ]
        for column in self.filter_columns:
            quoted = quote_identifier(column)
            select_items.append(f"{quoted} AS {quoted}")
        return f"SELECT {', '.join(select_items)} FROM {quote_identifier(self.table)}"

    def provenance_select(self) -> str:
        """Select list for this branch inside the lineage probe."""
        select_items = [
            f"{_sql_string_literal(self.label)} AS {quote_identifier('branch')}",
            f"{_sql_string_literal(self.table)} AS {quote_identifier('source_table')}",
            f"{quote_identifier(self.identity_column)} AS {quote_identifier('source_row')}",
            f'{quote_identifier("site")} AS {quote_identifier("site")}',
            f"({self.quantity_expr}) AS {quote_identifier('quantity')}",
            f"({self.raw_expression()}) AS {quote_identifier('raw_value')}",
        ]
        for column in self.filter_columns:
            quoted = quote_identifier(column)
            select_items.append(f"{quoted} AS {quoted}")
        return f"SELECT {', '.join(select_items)} FROM {quote_identifier(self.table)}"


@dataclass(frozen=True)
class LineageView:
    """Description of the two-branch quantity view and its outer query.

    The generated :meth:`app_sql` is the application's existing sqlite-utils
    query shape: ``UNION ALL`` of the branches, outer filter, ``DISTINCT`` on
    site and quantity, then ordering and bound pagination. :meth:`probe_sql`
    is the lineage recording query that observes provenance without changing
    the application's result cardinality.
    """

    name: str
    branches: tuple[LineageBranch, ...]
    filter_sql: str = "observed_on BETWEEN :date_from AND :date_to"
    order_sql: str = "quantity DESC, site ASC"
    site_column: str = "site"
    quantity_column: str = "quantity"
    limit_param: str | None = "limit"
    offset_param: str | None = "offset"
    union_alias: str = "sources"
    provenance_alias: str = "provenance"

    def _pagination_sql(self) -> str:
        clauses: list[str] = []
        if self.limit_param:
            clauses.append(f"LIMIT :{self.limit_param}")
        if self.offset_param:
            clauses.append(f"OFFSET :{self.offset_param}")
        return " ".join(clauses)

    def app_sql(self) -> str:
        branch_sql = "\n    UNION ALL\n    ".join(branch.union_select() for branch in self.branches)
        pagination = self._pagination_sql()
        sql = (
            "SELECT DISTINCT "
            f"{quote_identifier(self.site_column)}, {quote_identifier(self.quantity_column)}\n"
            f"FROM (\n    {branch_sql}\n) AS {quote_identifier(self.union_alias)}\n"
            f"WHERE {self.filter_sql}\n"
            f"ORDER BY {self.order_sql}"
        )
        if pagination:
            sql += f"\n{pagination}"
        return sql

    def probe_sql(self) -> str:
        branch_sql = "\n    UNION ALL\n    ".join(branch.provenance_select() for branch in self.branches)
        filter_pairs = ", ".join(
            f"{_sql_string_literal(column)}, {quote_identifier(column)}"
            for branch in self.branches
            for column in branch.filter_columns
        )
        filter_object = f"json_object({filter_pairs})" if filter_pairs else "json_object()"
        return (
            f'WITH {quote_identifier(self.provenance_alias)} AS (\n'
            f"    {branch_sql}\n"
            f")\n"
            f"SELECT {quote_identifier(self.site_column)}, {quote_identifier(self.quantity_column)}, "
            f"json_group_array(json_object(\n"
            f"        {_sql_string_literal('branch')}, {quote_identifier('branch')},\n"
            f"        {_sql_string_literal('source_table')}, {quote_identifier('source_table')},\n"
            f"        {_sql_string_literal('source_row')}, {quote_identifier('source_row')},\n"
            f"        {_sql_string_literal('raw_value')}, {quote_identifier('raw_value')},\n"
            f"        {_sql_string_literal('quantity')}, {quote_identifier('quantity')},\n"
            f"        {_sql_string_literal('filter_values')}, {filter_object}\n"
            f"    )) AS {quote_identifier(CONTRIBUTIONS_KEY)}\n"
            f"FROM {quote_identifier(self.provenance_alias)}\n"
            f"WHERE {self.filter_sql}\n"
            f"GROUP BY {quote_identifier(self.site_column)}, {quote_identifier(self.quantity_column)}\n"
            f"ORDER BY {self.order_sql}"
        )


def _contribution_from_probe_item(item: dict[str, Any]) -> Contribution:
    filter_values = item.get("filter_values") or {}
    return Contribution(
        source=SourceRef(
            table=item["source_table"],
            row_id=item["source_row"],
            branch=item["branch"],
        ),
        raw_value=item["raw_value"],
        quantity=item["quantity"],
        filter_values=dict(filter_values),
    )


class LineageRecorder:
    """Record row-level lineage for real ``db.query()`` calls.

    Usage::

        view = LineageView(name="quantity_view", branches=(direct, converted))
        recorder = LineageRecorder(db, view)
        report = recorder.observe({"date_from": ..., "date_to": ...,
                                   "limit": 1, "offset": 0})
        report.lineage_for(site="ST-01", quantity=6)

    The application query is executed through ``Database.query`` exactly as
    the application would call it; the probe is executed the same way against
    the same connection and bound parameters. No expected sources are passed
    in - every contribution is read from SQL results.
    """

    def __init__(self, db: Database, view: LineageView) -> None:
        self.db = db
        self.view = view

    def observe(
        self,
        params: dict[str, Any] | Sequence[Any] | None = None,
        *,
        sql: str | None = None,
    ) -> LineageReport:
        """Run the view query and return its rows with aligned lineage.

        :param params: Bound parameters for both the application query and
            the probe (the probe only references the filter parameters).
        :param sql: Override the application SQL - pass the exact existing
            query string from the application to record lineage for that
            real call. The provenance probe is still built from ``self.view``.
        """
        app_sql = sql if sql is not None else self.view.app_sql()
        rows = list(self.db.query(app_sql, params))
        probe_rows = list(self.db.query(self.view.probe_sql(), params))

        branch_order = {branch.label: index for index, branch in enumerate(self.view.branches)}
        groups: dict[tuple[Any, ...], list[Contribution]] = {}
        for probe_row in probe_rows:
            key = (
                probe_row[self.view.site_column],
                probe_row[self.view.quantity_column],
            )
            contributions = [
                _contribution_from_probe_item(item)
                for item in json.loads(probe_row[CONTRIBUTIONS_KEY])
            ]
            contributions.sort(
                key=lambda contribution: (
                    branch_order.get(contribution.branch, len(branch_order)),
                    _identity_sort_key(contribution.source.row_id),
                )
            )
            groups[key] = contributions

        lineages = [
            RowLineage(
                row=dict(row),
                key=(row[self.view.site_column], row[self.view.quantity_column]),
                contributions=tuple(groups.get(
                    (row[self.view.site_column], row[self.view.quantity_column]), ()
                )),
            )
            for row in rows
        ]
        return LineageReport(
            view_name=self.view.name,
            sql=app_sql,
            probe_sql=self.view.probe_sql(),
            params=params,
            rows=rows,
            lineages=lineages,
        )


def record_lineage(
    db: Database,
    view: LineageView,
    params: dict[str, Any] | Sequence[Any] | None = None,
    *,
    sql: str | None = None,
) -> LineageReport:
    """Convenience functional wrapper around :class:`LineageRecorder`."""
    return LineageRecorder(db, view).observe(params, sql=sql)
