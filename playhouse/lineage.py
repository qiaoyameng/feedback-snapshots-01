"""
Column-level lineage for Peewee queries.

When the same physical table is joined several times under different roles
(for example a ``person`` table serving as both the *deliverer* and the
*handler*), storing lineage as ``report_column -> person.name`` is ambiguous:
there is no way to tell which role actually supplied a value.

This module derives lineage from the query Peewee really compiles and the
parameters that are really bound to it.  Every origin is qualified by the SQL
alias of the source it is read through, so two uses of the same physical
column are kept as independent origins::

    OutputLineage.origins == (
        ColumnOrigin(role='deliverer', table='person', column='name'),
        ColumnOrigin(role='handler',   table='person', column='name'),
    )

The analysis is driven by a single instrumented compilation pass, therefore
the emitted SQL, the bound parameters, the rendered predicate fragments and
the lineage graph all describe the exact same execution.  Derived outputs can
be recomputed independently from their recorded origins so that the value
returned by the database can be checked against the lineage explanation.
"""

from dataclasses import dataclass
from dataclasses import field

from peewee import Alias
from peewee import Case
from peewee import Column
from peewee import Context
from peewee import Expression
from peewee import Field
from peewee import FieldAlias
from peewee import Function
from peewee import Join
from peewee import ModelAlias
from peewee import Node
from peewee import NodeList
from peewee import OP
from peewee import SelectBase
from peewee import Source
from peewee import Table
from peewee import Value
from peewee import is_model


class LineageError(Exception):
    pass


def source_key(source):
    """Stable identity of a FROM source.

    A model class and its ``Table`` metadata object are the same source, so
    both resolve to the same key.
    """
    if is_model(source):
        return id(source._meta.table)
    return id(source)


@dataclass(frozen=True)
class ColumnOrigin:
    """A physical column read through a particular query role.

    :param role: SQL alias of the source the column is read through, e.g.
        ``'deliverer'`` or ``'handler'``.
    :param table: physical table name behind the role, e.g. ``'person'``.
    :param column: physical column name, e.g. ``'name'``.
    :param scope: ``'outer'`` for columns of the analyzed query, ``'inner'``
        for columns belonging to a nested sub-query, and ``'outer_key'`` for
        an outer-query column referenced inside a nested sub-query (the
        correlation key).
    """
    role: str
    table: str
    column: str
    scope: str = 'outer'

    @property
    def qualified(self):
        return '%s.%s' % (self.role, self.column)


@dataclass
class ParamEvidence:
    """A single bound parameter with the predicate that consumes it."""
    index: int
    value: object
    predicate_sql: str
    origins: tuple
    scope: str


@dataclass
class SubqueryInfo:
    """Structural facts about a scalar sub-query output, for recomputation."""
    function: str
    table: str
    column: str
    inner_filters: tuple
    outer_keys: tuple


@dataclass
class OutputLineage:
    """Lineage for one column of the query result."""
    name: str
    expression_sql: str
    origins: tuple
    node: object
    derived: bool = False
    subquery: object = None
    column_map: dict = field(default_factory=dict)


@dataclass
class QueryLineage:
    """Full lineage evidence for one compiled query."""
    sql: str
    params: list
    outputs: list
    filters: list
    roles: dict = field(default_factory=dict)

    def output(self, name):
        for output in self.outputs:
            if output.name == name:
                return output
        raise KeyError(name)

    def role_origins(self, role):
        origins = set()
        for output in self.outputs:
            for origin in output.origins:
                if origin.role == role:
                    origins.add(origin)
        return origins


class _CaptureContext(Context):
    """Context recording, for every bound parameter, where it was bound."""

    __slots__ = ('param_events', 'node_stack')

    def __init__(self, **settings):
        super(_CaptureContext, self).__init__(**settings)
        self.param_events = []
        self.node_stack = []

    def sql(self, obj):
        if isinstance(obj, Node):
            self.node_stack.append(obj)
            try:
                return super(_CaptureContext, self).sql(obj)
            finally:
                self.node_stack.pop()
        return super(_CaptureContext, self).sql(obj)

    def value(self, value, converter=None, add_param=True):
        before = len(self._values)
        result = super(_CaptureContext, self).value(value, converter,
                                                     add_param)
        for index in range(before, len(self._values)):
            self.param_events.append({
                'index': index,
                'value': self._values[index],
                'stack': tuple(self.node_stack),
            })
        return result


def _children(node):
    """Yield child nodes in the same order Peewee renders them."""
    if isinstance(node, NodeList):
        for child in node.nodes:
            if isinstance(child, Node):
                yield child
        return
    if isinstance(node, Function):
        for arg in node.arguments:
            if isinstance(arg, Node):
                yield arg
        if node._filter is not None:
            yield node._filter
        if node._order_by:
            for child in node._order_by:
                if isinstance(child, Node):
                    yield child
        return
    if isinstance(node, Case):
        if isinstance(node.predicate, Node):
            yield node.predicate
        for when, then in node.expression_tuples:
            if isinstance(when, Node):
                yield when
            if isinstance(then, Node):
                yield then
        if isinstance(node.default, Node):
            yield node.default
        return
    if isinstance(node, Value):
        if node.values:
            for child in node.values:
                if isinstance(child, Node):
                    yield child
        return
    if isinstance(node, Join):
        for child in (node.lhs, node.rhs, node._on):
            if isinstance(child, Node):
                yield child
        return
    if isinstance(node, SelectBase):
        for child in node._returning:
            if isinstance(child, Node):
                yield child
        for child in node._from_list:
            if isinstance(child, Node):
                yield child
        for attr in ('_where', '_having'):
            child = getattr(node, attr, None)
            if isinstance(child, Node):
                yield child
        if node._group_by:
            for child in node._group_by:
                if isinstance(child, Node):
                    yield child
        if node._order_by:
            for child in node._order_by:
                if isinstance(child, Node):
                    yield child
        return
    if isinstance(node, Expression):
        for child in (node.lhs, node.rhs):
            if isinstance(child, Node):
                yield child
        return
    # WrappedNode (Alias, Cast, Ordering, Negated, ...) and friends.
    child = getattr(node, 'node', None)
    if isinstance(child, Node):
        yield child


class LineageAnalyzer:
    """Analyze a bound Peewee query and produce role-qualified lineage."""

    def __init__(self, database=None):
        self.database = database

    def analyze(self, query):
        database = self.database or query._database
        context = _CaptureContext(**database.get_context_options())
        context.sql(query)
        sql, params = context.query()

        self._ctx = context
        self._db = database
        self._root_select = query
        self._roles = self._collect_roles(query)
        self._from_cache = {}

        outputs = [self._output_lineage(node, position)
                   for position, node in enumerate(query._returning, 1)]
        filters = self._filter_evidence(query)
        return QueryLineage(sql=sql, params=list(params), outputs=outputs,
                            filters=filters, roles=self._roles)

    # -- source / role resolution -------------------------------------------

    def _role_of(self, source):
        manager = self._ctx.alias_manager
        if isinstance(source, ModelAlias):
            return source.alias or manager[source]
        if isinstance(source, Table):
            return manager[source]
        if is_model(source):
            return manager[source._meta.table]
        if isinstance(source, Source):
            return source._alias or manager[source]
        return manager[source]

    def _table_of(self, source):
        if isinstance(source, ModelAlias):
            return source.model._meta.table_name
        if isinstance(source, Table):
            return source._path[-1]
        if is_model(source):
            return source._meta.table_name
        return self._role_of(source)

    def _iter_sources(self, source):
        if isinstance(source, Join):
            for child in self._iter_sources(source.lhs):
                yield child
            for child in self._iter_sources(source.rhs):
                yield child
            return
        yield source
        if isinstance(source, SelectBase):
            for child in source._from_list:
                for nested in self._iter_sources(child):
                    yield nested

    def _collect_roles(self, query):
        roles = {}
        for source in query._from_list:
            for candidate in self._iter_sources(source):
                roles[self._role_of(candidate)] = self._table_of(candidate)
        return roles

    def _source_key(self, source):
        # A model class and its Table are the same FROM source.
        return source_key(source)

    def _from_sources(self, select):
        """Keys of sources introduced directly by this select's FROM clause.

        Sources internal to a nested select are excluded: only the nested
        select itself is a source of its parent.
        """
        if id(select) not in self._from_cache:
            sources = set()

            def walk(source):
                if isinstance(source, Join):
                    walk(source.lhs)
                    walk(source.rhs)
                    return
                sources.add(self._source_key(source))

            for source in select._from_list:
                walk(source)
            self._from_cache[id(select)] = sources
        return self._from_cache[id(select)]

    # -- column origin collection -------------------------------------------

    def _as_column(self, node):
        if isinstance(node, Column):
            return node
        if isinstance(node, FieldAlias):
            return Column(node.source, node.field.column_name)
        if isinstance(node, Field):
            return node.column
        return None

    def _origin(self, column, select_stack):
        source = column.source
        owner = select_stack[-1] if select_stack else self._root_select
        if owner is self._root_select:
            scope = 'outer'
        elif self._source_key(source) in self._from_sources(owner):
            scope = 'inner'
        else:
            scope = 'outer_key'
        return ColumnOrigin(role=self._role_of(source),
                            table=self._table_of(source),
                            column=column.name, scope=scope)

    def _collect_origins(self, root, initial_stack=()):
        origins = []
        seen = set()
        column_map = {}
        select_stack = list(initial_stack)

        def walk(node):
            entering = isinstance(node, SelectBase)
            if entering:
                select_stack.append(node)
            column = self._as_column(node)
            if column is not None:
                origin = self._origin(column, select_stack)
                column_map[(source_key(column.source), column.name)] = origin
                if origin not in seen:
                    seen.add(origin)
                    origins.append(origin)
            for child in _children(node):
                walk(child)
            if entering:
                select_stack.pop()

        walk(root)
        return tuple(origins), column_map

    # -- output lineage ------------------------------------------------------

    def _output_name(self, node, position):
        if isinstance(node, Alias):
            return node._alias
        inner = node.unwrap() if node.is_alias() else node
        if isinstance(inner, Field):
            return inner.name
        if isinstance(inner, SelectBase) and inner._alias:
            return inner._alias
        if isinstance(inner, Function):
            return '%s_%d' % (inner.name.lower(), position)
        return 'col%d' % position

    def _render(self, node):
        fragment = type(self._ctx)(**self._db.get_context_options())
        fragment.alias_manager = self._ctx.alias_manager
        fragment.sql(node)
        return fragment.query()

    def _subquery_info(self, node, origins):
        if not isinstance(node, SelectBase) or not node._returning:
            return None
        projection = node._returning[0]
        if not isinstance(projection, Function) or not projection.arguments:
            return None
        column = self._as_column(projection.arguments[0])
        if column is None:
            return None
        inner_filters = tuple(o for o in origins
                              if o.scope == 'inner' and o.column != column.name)
        outer_keys = tuple(o for o in origins if o.scope == 'outer_key')
        return SubqueryInfo(
            function=projection.name.lower(),
            table=self._table_of(column.source),
            column=column.name,
            inner_filters=inner_filters,
            outer_keys=outer_keys)

    def _output_lineage(self, node, position):
        name = self._output_name(node, position)
        inner = node.unwrap() if node.is_alias() else node
        # Render the underlying expression rather than the output alias, so
        # the evidence shows where an aliased column really comes from.
        expression_sql, _ = self._render(inner)
        origins, column_map = self._collect_origins(node)
        direct = isinstance(inner, (Field, FieldAlias, Column))
        subquery = self._subquery_info(inner, origins) \
            if isinstance(inner, SelectBase) else None
        return OutputLineage(name=name, expression_sql=expression_sql,
                             origins=origins, node=node,
                             derived=not direct, subquery=subquery,
                             column_map=column_map)

    # -- filter / parameter evidence ----------------------------------------

    def _filter_evidence(self, query):
        # Map every expression living inside a WHERE/HAVING clause to the
        # select that owns it and its scope (outer or inner).  Registering the
        # whole predicate tree lets a bound parameter resolve to its deepest
        # predicate rather than to an enclosing AND/OR, while parameters bound
        # inside the projection never match a filter at all.
        filter_owners = {}

        def register(node, select, scope):
            if isinstance(node, Expression):
                filter_owners[id(node)] = (select, scope)
            for child in _children(node):
                register(child, select, scope)

        def nested_selects(source):
            if isinstance(source, SelectBase):
                yield source
            if isinstance(source, Join):
                for child in nested_selects(source.lhs):
                    yield child
                for child in nested_selects(source.rhs):
                    yield child

        def select_nodes(node):
            if isinstance(node, SelectBase):
                yield node
            for child in _children(node):
                for nested in select_nodes(child):
                    yield nested

        def walk_select(select, scope):
            for clause in (select._where, select._having):
                if clause is not None:
                    register(clause, select, scope)
            for source in select._from_list:
                for child in nested_selects(source):
                    walk_select(child, 'inner')
            # Scalar sub-queries may live in the projection (a select keeps
            # its output alias as an attribute, not as an Alias wrapper).
            for projection in select._returning:
                for child in select_nodes(projection):
                    if child is not select:
                        walk_select(child, 'inner')

        walk_select(query, 'outer')

        evidence = []
        seen = set()
        for event in self._ctx.param_events:
            if event['index'] in seen:
                continue
            owner = None
            for node in reversed(event['stack']):
                entry = filter_owners.get(id(node))
                if entry is not None:
                    owner = (node, entry)
                    break
            if owner is None:
                continue
            predicate, (select, scope) = owner
            fragment_sql, _ = self._render(predicate)
            origins, _ = self._collect_origins(
                predicate, initial_stack=(select,))
            seen.add(event['index'])
            evidence.append(ParamEvidence(
                index=event['index'],
                value=event['value'],
                predicate_sql=fragment_sql,
                origins=origins, scope=scope))

        evidence.sort(key=lambda item: item.index)
        return evidence


# -- independent recomputation of derived values -----------------------------


def recompute(lineage, database, row):
    """Recompute every derived output of ``row`` from its recorded origins.

    Simple row-level expressions are evaluated in Python against the values
    of the row.  Scalar aggregate sub-queries are re-issued as independent
    statements built from the lineage facts, binding the correlation key to
    the outer row's value.  Returns ``{output_name: recomputed_value}``.
    """
    output_by_origin = {}
    for output in lineage.outputs:
        # Only direct (non-derived) outputs are authoritative providers of a
        # raw column value; a derived output that shares an origin must not
        # overwrite the mapping, otherwise the correlation key would take
        # the recomputed value instead of the original one.
        if (not output.derived and len(output.origins) == 1
                and output.origins[0].scope == 'outer'):
            origin = output.origins[0]
            output_by_origin[(origin.role, origin.column)] = output.name

    result = {}
    for output in lineage.outputs:
        if not output.derived:
            continue
        if output.subquery is not None:
            result[output.name] = _recompute_subquery(
                output.subquery, database, row, output_by_origin)
        else:
            result[output.name] = _evaluate(output.node, row,
                                            output_by_origin, output)
    return result


def _recompute_subquery(info, database, row, output_by_origin):
    from peewee import fn
    table = Table(info.table)
    aggregate = getattr(fn, info.function)(Column(table, info.column))
    query = table.select(aggregate)
    for inner_filter, outer_key in zip(info.inner_filters,
                                       info.outer_keys):
        value = _row_value(row, outer_key, output_by_origin)
        query = query.where(Column(table, inner_filter.column) == value)
    cursor = database.execute(query)
    return cursor.fetchone()[0]


def _row_value(row, origin, output_by_origin):
    output_name = output_by_origin.get((origin.role, origin.column))
    if output_name is None:
        raise LineageError(
            'Origin %s is not present in the result row and cannot be '
            'recomputed.' % origin.qualified)
    return row[output_name]


def _resolve_origin(column, output):
    origin = output.column_map.get((source_key(column.source), column.name))
    if origin is None:
        raise LineageError('No lineage origin for column %s.%s'
                           % (column.source, column.name))
    return origin


def _evaluate(node, row, output_by_origin, output):
    if not isinstance(node, Node):
        return node
    if isinstance(node, FieldAlias):
        column = Column(node.source, node.field.column_name)
        return _row_value(row, _resolve_origin(column, output),
                          output_by_origin)
    if isinstance(node, Column):
        return _row_value(row, _resolve_origin(node, output),
                          output_by_origin)
    if isinstance(node, Field):
        column = node.column
        return _row_value(row, _resolve_origin(column, output),
                          output_by_origin)
    if isinstance(node, Value):
        return node.value
    if isinstance(node, Alias):
        return _evaluate(node.unwrap(), row, output_by_origin, output)
    if isinstance(node, Expression):
        return _eval_expression(node, row, output_by_origin, output)
    if isinstance(node, Function):
        return _eval_function(node, row, output_by_origin, output)
    if isinstance(node, Case):
        return _eval_case(node, row, output_by_origin, output)
    raise LineageError('Unsupported derived expression: %r' % node)


def _eval_expression(node, row, output_by_origin, output):
    lhs = _evaluate(node.lhs, row, output_by_origin, output)
    rhs = _evaluate(node.rhs, row, output_by_origin, output)
    operators = {
        OP.ADD: lambda a, b: a + b,
        OP.SUB: lambda a, b: a - b,
        OP.MUL: lambda a, b: a * b,
        OP.DIV: lambda a, b: a / b,
        OP.CONCAT: lambda a, b: '%s%s' % (a, b),
    }
    if node.op not in operators:
        raise LineageError(
            'Unsupported operator for recomputation: %s' % node.op)
    return operators[node.op](lhs, rhs)


def _eval_function(node, row, output_by_origin, output):
    args = [_evaluate(arg, row, output_by_origin, output)
            for arg in node.arguments]
    name = node.name.lower()
    if name == 'coalesce':
        for arg in args:
            if arg is not None:
                return arg
        return None
    if name == 'lower':
        return args[0].lower()
    if name == 'upper':
        return args[0].upper()
    raise LineageError(
        'Unsupported function for recomputation: %s' % node.name)


def _eval_case(node, row, output_by_origin, output):
    for when, then in node.expression_tuples:
        if _evaluate(when, row, output_by_origin, output):
            return _evaluate(then, row, output_by_origin, output)
    if node.default is not None:
        return _evaluate(node.default, row, output_by_origin, output)
    return None


# -- evidence report ---------------------------------------------------------


def _origin_label(origin):
    tag = '' if origin.scope == 'outer' else '[%s]' % origin.scope
    return '%s%s.%s' % (origin.role, tag, origin.column)


def evidence_report(lineage, rows=None, recomputed=None):
    """Render the compiled query and its lineage evidence as plain text.

    The report pairs, for every output, the rendered expression with its
    role-qualified origins, lists every bound parameter with the predicate
    that consumes it, and (optionally) places the returned rows next to the
    independently recomputed derived values.
    """
    lines = []
    lines.append('SQL: %s' % lineage.sql)
    lines.append('PARAMS: %r' % (lineage.params,))
    lines.append('ROLES: %s' % ', '.join(
        '%s -> %s' % (role, table)
        for role, table in sorted(lineage.roles.items())))
    lines.append('OUTPUTS:')
    for output in lineage.outputs:
        kind = 'derived' if output.derived else 'direct'
        origins = ', '.join(_origin_label(o) for o in output.origins)
        lines.append('  %s (%s): %s' % (output.name, kind, origins))
        lines.append('      sql: %s' % output.expression_sql)
    if lineage.filters:
        lines.append('FILTERS:')
        for item in lineage.filters:
            origins = ', '.join(_origin_label(o) for o in item.origins)
            lines.append('  #%d %r via %s (%s) on %s' % (
                item.index, item.value, item.scope, origins,
                item.predicate_sql))
    if rows is not None:
        lines.append('ROWS:')
        for position, row in enumerate(rows):
            lines.append('  [%d] returned: %r' % (position, dict(row)))
            if recomputed is not None and position < len(recomputed):
                lines.append('      recomputed: %r' % recomputed[position])
    return '\n'.join(lines)


def verify(lineage, database, rows):
    """Execute-derived outputs are recomputed and checked against each row.

    Returns ``(recomputed_per_row, mismatches)`` where ``mismatches`` is a
    list of ``(row_index, output_name, returned, recomputed)`` tuples.
    """
    recomputed = [recompute(lineage, database, row) for row in rows]
    mismatches = []
    for position, (row, rec) in enumerate(zip(rows, recomputed)):
        for name, value in rec.items():
            returned = row[name]
            if returned != value:
                mismatches.append((position, name, returned, value))
    return recomputed, mismatches
