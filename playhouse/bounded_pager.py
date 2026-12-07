"""Bounded, temporary-table backed paging for SQLite reports.

SQLite limits the number of bound parameters that can appear in a single
statement on a connection.  The limit is a run-time property of the connection
(``SQLITE_LIMIT_VARIABLE_NUMBER``), so a report that filters on tens of
thousands of composite keys cannot simply build one giant ``IN (...)``
predicate.

This module implements a small pager for that situation:

* Keys are streamed into a connection-local temporary table in chunks whose
  size is derived from the connection's actual variable limit.
* Repeated keys (including keys repeated across input blocks) are de-duplicated
  by a unique index on the temporary table, rather than in Python.
* The report query joins its normal business filters (for example status and
  time range) with an ``EXISTS`` test against the key table.  A key may match
  many fact rows without duplicating them.
* Pages use keyset (seek) pagination by the requested database ordering plus
  the model's real primary key.  Only one page (plus a single look-ahead row)
  is read back into Python; no full result set is materialised.
* Empty key components are handled according to an explicit caller policy:
  either they match ``NULL`` (using null flags in the temporary table), or they
  are rejected and recorded in the load receipt.
* A failed load (for example an invalid key encountered half-way through the
  input) drops its temporary table before propagating the error, so a later
  load on the same connection cannot inherit stale keys.

The module is SQLite-specific.  It uses SQLite row values for keyset
comparisons and temporary tables for key de-duplication.
"""
import collections
import sqlite3
import uuid

from peewee import Ordering
from peewee import SQL
from peewee import Table
from peewee import Tuple
from peewee import fn


__all__ = [
    'BoundedPager',
    'BoundedPagerError',
    'InvalidKey',
    'LoadReceipt',
    'NULL_KEYS_MATCH',
    'NULL_KEYS_REJECT',
    'Page',
    'QueryStat',
    'QuotaExceeded',
    'bounded_page',
]


NULL_KEYS_MATCH = 'match'
NULL_KEYS_REJECT = 'reject'
_NULL_POLICIES = (NULL_KEYS_MATCH, NULL_KEYS_REJECT)
# A NULL key needs a concrete placeholder in the typed key column; the null
# flag, not the placeholder value, is what distinguishes NULL in the join.
_NULL_SENTINEL = ''

# SQLITE_LIMIT_VARIABLE_NUMBER is 9 in the SQLite C API.  It is not exposed by
# every Python SQLite wrapper, but the stdlib sqlite3 module has provided the
# connection.getlimit()/setlimit() methods since Python 3.11.
SQLITE_LIMIT_VARIABLE_NUMBER = getattr(
    sqlite3, 'SQLITE_LIMIT_VARIABLE_NUMBER', 9)


class BoundedPagerError(Exception):
    pass


class QuotaExceeded(BoundedPagerError):
    pass


class InvalidKey(BoundedPagerError, ValueError):
    pass


QueryStat = collections.namedtuple(
    'QueryStat', ('kind', 'sql', 'params', 'param_count', 'quota', 'rows'))

LoadReceipt = collections.namedtuple(
    'LoadReceipt', (
        'table_name', 'null_keys', 'input_rows', 'valid_rows', 'temp_rows',
        'duplicate_rows', 'rejected_null_rows', 'chunk_rows', 'chunks',
        'key_lower', 'key_upper', 'quota', 'statements'))

Page = collections.namedtuple(
    'Page', (
        'rows', 'null_keys', 'table_name', 'quota', 'key_scope_lower',
        'key_scope_upper', 'fetched_lower', 'fetched_upper',
        'returned_lower', 'returned_upper', 'next_cursor', 'fetched_rows',
        'returned_rows', 'has_more', 'statements'))


def _connection_quota(database):
    """Return the *live* bound-parameter limit of the connection."""
    try:
        conn = database.connection()
    except Exception:
        raise QuotaExceeded('Unable to obtain a database connection to read '
                            'the SQLite variable limit.')

    getlimit = getattr(conn, 'getlimit', None)
    if getlimit is None:
        raise QuotaExceeded(
            'This SQLite driver does not expose connection.getlimit(); '
            'pass quota= explicitly if the real limit is known.')

    try:
        quota = getlimit(SQLITE_LIMIT_VARIABLE_NUMBER)
    except Exception as exc:
        raise QuotaExceeded('Unable to read SQLite variable limit: %s' % exc)
    if not quota or quota < 1:
        raise QuotaExceeded('SQLite reported an invalid variable limit: %r' %
                            (quota,))
    return int(quota)


def _ensure_policy(value):
    if value not in _NULL_POLICIES:
        raise ValueError('null_keys must be one of %r, got %r.' %
                         (_NULL_POLICIES, value))
    return value


def _field_db_type(database, field):
    ctx = database.get_sql_context()
    sql, params = ctx.sql(field.ddl_datatype(ctx)).query()
    if params:
        raise ValueError('Unexpected parameters in type declaration for %s.'
                         % field.name)
    return sql or 'TEXT'


def _quote_name(name):
    return '"%s"' % name.replace('"', '""')


class BoundedPager(object):
    """Load composite keys into a temporary table and fetch bounded pages.

    :param database: A :class:`~peewee.SqliteDatabase` (or compatible driver).
    :param model: The model whose facts are being paged.
    :param key_fields: Fields forming the report key, e.g. ``(Fact.site,
        Fact.doc)``.
    :param order_by: Database fields that define the global report ordering.
        Ordering expressions must be ascending.  The model's real primary key
        is appended automatically so rows that compare equal on all report
        fields still have a stable, unique order.
    :param where: Optional peewee expressions applied to every page.  Existing
        parameterised business filters (status, time range, ...) are preserved.
    :param null_keys: Required.  ``NULL_KEYS_MATCH`` treats a ``None`` key
        component as matching ``NULL`` in the fact table; ``NULL_KEYS_REJECT``
        omits such keys and records the count in the load receipt.
    :param table_name: Optional temporary-table name.  A unique name is
        generated when omitted.  Temporary tables are connection-local.
    :param quota: Optional explicit parameter limit.  By default the live
        limit of the connection is read for every statement via
        ``connection.getlimit()``.  Supplying this is only necessary for a
        driver that does not expose that API.

    The pager is reusable.  Calling :meth:`load` again first drops the previous
    temporary table; :meth:`close` also drops it.  A failed load always drops
    its partially-populated table.
    """

    def __init__(self, database, model, key_fields, order_by, null_keys,
                 where=None, table_name=None, quota=None):
        self.database = database
        self.model = model
        self.key_fields = tuple(key_fields)
        if not self.key_fields:
            raise ValueError('key_fields cannot be empty.')

        if not isinstance(order_by, (list, tuple)):
            order_by = (order_by,) if order_by is not None else ()
        self.order_by = tuple(order_by)
        self.where = where
        self.null_keys = _ensure_policy(null_keys)
        self._quota_override = None if quota is None else int(quota)
        if self._quota_override is not None and self._quota_override < 1:
            raise ValueError('quota must be positive.')

        self._temp_name = table_name or '_pw_bp_%s' % uuid.uuid4().hex[:12]
        self._temp_index = '%s_u' % self._temp_name
        self._table = None
        self._created = False
        self._loaded = False
        self._key_lower = None
        self._key_upper = None
        self._fields = self._normalize_order_fields()
        self._pk_fields = self._normalize_primary_key()
        self._all_order_fields = self._fields + tuple(
            field for field in self._pk_fields
            if not any(self._same_field(field, existing)
                       for existing in self._fields))
        self._statements = []

        for field in self.key_fields:
            if not hasattr(field, 'column_name') or \
               not hasattr(field, 'model'):
                raise ValueError('key_fields must be bound peewee Field '
                                 'instances.')
            if field.model is not model:
                raise ValueError(
                    'key field %r does not belong to %s.' % (field, model))
        for field in self._all_order_fields:
            if field.model is not model:
                raise ValueError(
                    'ordering field %r does not belong to %s.' % (field, model))

    # -- configuration -----------------------------------------------------

    @staticmethod
    def _same_field(a, b):
        # Field.__eq__ builds a SQL expression, so comparing fields with == or
        # using them as set/dict keys would not do what we want here.
        return (a.model is b.model and a.name == b.name and
                a.column_name == b.column_name)

    def _normalize_order_fields(self):
        fields = []
        for item in self.order_by:
            if isinstance(item, Ordering):
                if (item.direction or 'ASC').upper() != 'ASC':
                    raise ValueError(
                        'BoundedPager only supports ascending order fields; '
                        'got %r.' % item)
                item = item.node
            if not hasattr(item, 'column_name') or not hasattr(item, 'model'):
                raise ValueError('order_by must contain bound peewee Field '
                                 'instances; got %r.' % (item,))
            if item.null:
                raise ValueError(
                    'Keyset paging requires non-null ordering fields; %s '
                    'is nullable.' % item.name)
            if not any(self._same_field(item, field) for field in fields):
                fields.append(item)
        if not fields:
            raise ValueError('order_by cannot be empty.')
        return tuple(fields)

    def _normalize_primary_key(self):
        pk = self.model._meta.primary_key
        if pk is False:
            raise ValueError(
                'BoundedPager requires the model to have a real primary key '
                'to break ties deterministically.')
        pk_fields = self.model._meta.get_primary_keys()
        for field in pk_fields:
            if field.null:
                raise ValueError('Primary-key ordering fields may not be '
                                 'nullable.')
        return tuple(pk_fields)

    def _quota(self):
        """Pick the effective quota, never exceeding the live connection."""
        live = None
        try:
            live = _connection_quota(self.database)
        except QuotaExceeded:
            if self._quota_override is None:
                raise
        if live is None:
            return self._quota_override
        if self._quota_override is not None:
            # A caller-supplied budget can be lower than the connection, but it
            # must never cause us to emit a statement above the live limit.
            return min(self._quota_override, live)
        return live

    def _record(self, kind, sql, params, quota, rows=None):
        statement = QueryStat(kind, sql, tuple(params or ()),
                              len(params or ()), quota, rows)
        self._statements.append(statement)
        return statement

    def _check_quota(self, sql, params, quota):
        count = len(params or ())
        if count > quota:
            raise QuotaExceeded(
                'Statement needs %d bound parameters but the connection limit '
                'is %d.\nSQL: %s' % (count, quota, sql))

    # -- temporary table management ---------------------------------------

    def _key_columns(self):
        columns = []
        for idx, field in enumerate(self.key_fields):
            columns.append(('k%d' % idx, field))
        if self.null_keys == NULL_KEYS_MATCH:
            for idx, field in enumerate(self.key_fields):
                columns.append(('n%d' % idx, None))
        return columns

    def _create_table(self):
        ctx = self.database.get_sql_context()
        parts = []
        for name, field in self._key_columns():
            if field is None:
                col_type = 'INTEGER'
                collation = None
            else:
                col_type = _field_db_type(self.database, field) or 'TEXT'
                collation = field.collation
            ddl = '%s %s' % (_quote_name(name), col_type)
            if collation:
                # Match the fact column's comparison/collation semantics when
                # joining and when enforcing key uniqueness in the temp table.
                ddl += ' COLLATE %s' % collation
            parts.append(ddl)
        sql = 'CREATE TEMP TABLE %s (%s)' % (
            _quote_name(self._temp_name), ', '.join(parts))
        quota = self._quota()
        self.database.execute_sql(sql)
        # The table now exists and belongs to this pager.  Any later failure
        # (including the unique-index CREATE below) must drop it.
        self._created = True
        self._record('create-temp-table', sql, (), quota, 0)

        columns = [name for name, _ in self._key_columns()]
        idx_parts = ', '.join(_quote_name(name) for name in columns)
        index_sql = 'CREATE UNIQUE INDEX %s ON %s (%s)' % (
            _quote_name(self._temp_index), _quote_name(self._temp_name),
            idx_parts)
        self.database.execute_sql(index_sql)
        self._record('create-temp-index', index_sql, (), quota, 0)

        self._table = Table(
            self._temp_name, columns=columns, _database=self.database)

    def _drop_table(self):
        sql = 'DROP TABLE IF EXISTS %s' % _quote_name(self._temp_name)
        self.database.execute_sql(sql)
        # Reset ownership only after a successful drop.  If the drop fails the
        # pager retains ownership, so a later close()/load() retries it rather
        # than leaving a stale, partially-populated table behind.
        self._table = None
        self._created = False
        self._loaded = False
        self._key_lower = None
        self._key_upper = None

    def close(self):
        """Drop the temporary key table, if one exists."""
        if self._table is not None or self._created:
            self._drop_table()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @property
    def loaded(self):
        return self._loaded

    # -- key loading -------------------------------------------------------

    def _iter_blocks(self, blocks):
        """Yield ``(block_index, key_index, key)`` for nested key blocks."""
        for block_index, block in enumerate(blocks):
            for key_index, key in enumerate(block):
                yield block_index, key_index, key

    def _validate_key(self, key, block_index, key_index):
        if not isinstance(key, (tuple, list)):
            raise InvalidKey(
                'Key at block %d, position %d must be a tuple/list, got %r.' %
                (block_index, key_index, key))
        if len(key) != len(self.key_fields):
            raise InvalidKey(
                'Key at block %d, position %d has %d components; expected %d: '
                '%r.' % (block_index, key_index, len(key),
                         len(self.key_fields), key))
        return tuple(key)

    def _key_params(self, key):
        # Parameter order must match the column order from _key_columns():
        # all key values first, then (in MATCH mode) all null flags.
        params = []
        for field, value in zip(self.key_fields, key):
            params.append(_NULL_SENTINEL if value is None
                          else field.db_value(value))
        if self.null_keys == NULL_KEYS_MATCH:
            params.extend(1 if value is None else 0 for value in key)
        return params

    def _load_chunk(self, chunk):
        column_names = [name for name, _ in self._key_columns()]
        placeholders = '(%s)' % ', '.join('?' for _ in column_names)
        sql = 'INSERT OR IGNORE INTO %s (%s) VALUES %s' % (
            _quote_name(self._temp_name),
            ', '.join(_quote_name(name) for name in column_names),
            ', '.join(placeholders for _ in chunk))
        params = []
        for key in chunk:
            params.extend(self._key_params(key))
        quota = self._quota()
        self._check_quota(sql, params, quota)
        # SQLite reports the number of successfully inserted rows here, so the
        # count is not inflated by keys that already exist.
        cursor = self.database.execute_sql(sql, params)
        inserted = cursor.rowcount
        self._record('insert-keys', sql, params, quota, inserted)
        return inserted

    def _temp_row_count(self, quota):
        sql = 'SELECT COUNT(*) FROM %s' % _quote_name(self._temp_name)
        cursor = self.database.execute_sql(sql)
        value = cursor.fetchone()[0]
        self._record('count-keys', sql, (), quota, value)
        return value

    def load(self, blocks):
        """Stream key blocks into a fresh temporary table.

        ``blocks`` is an iterable of blocks; each block is an iterable of key
        tuples.  Blocks may repeat keys - they are de-duplicated in the
        database.  This method returns a :class:`LoadReceipt`.

        A malformed key raises :class:`InvalidKey`; the partial temporary table
        is dropped before the exception is raised.

        The table is populated inside a transaction, so a failure never commits
        a partially-loaded key set.
        """
        # Never leave a prior load's keys behind, even after a failed load.
        self.close()
        self._statements = []
        self._loaded = False

        quota = self._quota()
        columns = self._key_columns()
        per_key = len(columns)
        chunk_size = quota // per_key
        if chunk_size < 1:
            raise QuotaExceeded(
                'The connection bound-parameter limit (%d) cannot hold even '
                'one key with %d columns.' % (quota, per_key))

        input_rows = 0
        valid_rows = 0
        rejected_null_rows = 0
        chunks = 0

        try:
            txn = self.database.atomic()
            # A manual-commit block already owns the transaction boundary;
            # use a savepoint there so a failed load can still be rolled back.
            if self.database.in_transaction():
                txn = self.database.savepoint()
            with txn:
                self._create_table()

                pending = []
                for block_index, key_index, raw_key in self._iter_blocks(
                        blocks):
                    key = self._validate_key(raw_key, block_index, key_index)
                    input_rows += 1

                    if self.null_keys == NULL_KEYS_REJECT and \
                       any(value is None for value in key):
                        rejected_null_rows += 1
                        continue
                    valid_rows += 1
                    pending.append(key)
                    if len(pending) == chunk_size:
                        self._load_chunk(pending)
                        chunks += 1
                        pending = []

                if pending:
                    self._load_chunk(pending)
                    chunks += 1
        except Exception:
            # Only drop a table we successfully created.  A failed CREATE may
            # be a name collision with another pager, whose table must not be
            # touched; SQLite rolls back a CREATE performed inside atomic().
            if self._created:
                try:
                    self._drop_table()
                except Exception:
                    pass
            raise

        temp_rows = self._temp_row_count(quota)
        key_lower, key_upper = self._key_range(quota)
        # In MATCH mode the null flags are part of the unique key, so a
        # sentinel value can never disguise a distinct (value, null) pair.
        duplicate_rows = max(0, valid_rows - temp_rows)
        self._key_lower = key_lower
        self._key_upper = key_upper
        self._loaded = True

        return LoadReceipt(
            self._temp_name, self.null_keys, input_rows, valid_rows,
            temp_rows, duplicate_rows, rejected_null_rows, chunk_size,
            chunks, key_lower, key_upper, quota, tuple(self._statements))

    def _key_range(self, quota):
        """Return the first/last adopted key, reconstructed from the temp."""
        names = [name for name, _ in self._key_columns()]
        n_keys = len(self.key_fields)

        def build_order(lower):
            # For the lower bound, NULLs sort first; for the upper bound they
            # sort last.  Values within a null-class sort ascending/descending.
            if self.null_keys == NULL_KEYS_MATCH:
                flags = ['DESC' if lower else 'ASC'] * n_keys
            else:
                flags = None
            values = ['ASC' if lower else 'DESC'] * n_keys
            parts = []
            for idx in range(n_keys):
                if flags is not None:
                    parts.append(('n%d' % idx, flags[idx]))
                parts.append(('k%d' % idx, values[idx]))
            return parts

        def fetch(lower):
            order = build_order(lower)
            order_sql = ', '.join('%s %s' % (_quote_name(name), direction)
                                  for name, direction in order)
            sql = 'SELECT %s FROM %s ORDER BY %s LIMIT 1' % (
                ', '.join(_quote_name(name) for name in names),
                _quote_name(self._temp_name), order_sql)
            cursor = self.database.execute_sql(sql)
            row = cursor.fetchone()
            self._record('key-range', sql, (), quota, 1 if row else 0)
            if not row:
                return None
            values = dict(zip(names, row))
            key = []
            for idx, field in enumerate(self.key_fields):
                if self.null_keys == NULL_KEYS_MATCH and \
                   values['n%d' % idx]:
                    key.append(None)
                else:
                    key.append(field.python_value(values['k%d' % idx]))
            return tuple(key)

        return fetch(True), fetch(False)

    # -- key predicate -----------------------------------------------------

    def _key_condition(self):
        table = self._table
        accum = None
        for idx, field in enumerate(self.key_fields):
            key_column = getattr(table, 'k%d' % idx)
            if self.null_keys == NULL_KEYS_MATCH:
                flag = getattr(table, 'n%d' % idx)
                cond = (((flag == SQL('0')) & (field == key_column)) |
                        ((flag == SQL('1')) & field.is_null()))
            else:
                cond = field == key_column
            accum = cond if accum is None else accum & cond
        # MATCH mode stores nulls under a sentinel value; the null flag is
        # what actually distinguishes a NULL from the sentinel value itself.
        return accum

    def _key_exists(self):
        # A plain EXISTS avoids fanning out when one key matches several facts.
        return fn.EXISTS(
            self._table.select(SQL('1')).where(self._key_condition()))

    # -- paging ------------------------------------------------------------

    def _cursor_values(self, cursor):
        if cursor is None:
            return None
        if isinstance(cursor, (str, bytes)):
            raise ValueError('cursor must be a sequence of ordering values.')
        try:
            values = tuple(cursor)
        except TypeError:
            raise ValueError('cursor must be a sequence of ordering values.')
        if len(values) != len(self._all_order_fields):
            raise ValueError(
                'cursor has %d values; expected %d (order fields plus '
                'primary key).' % (len(values), len(self._all_order_fields)))
        return values

    def _build_query(self, page_size, cursor):
        if not self._loaded:
            raise BoundedPagerError('No keys are loaded; call load() first.')

        fields = self._all_order_fields
        query = self.model.select().where(self._key_exists())
        if self.where is not None:
            if isinstance(self.where, (list, tuple)):
                query = query.where(*self.where)
            else:
                query = query.where(self.where)

        values = self._cursor_values(cursor)
        if values is not None:
            query = query.where(Tuple(*fields) > Tuple(
                *(field.to_value(value) for field, value in zip(fields,
                                                                values))))
        # LIMIT is an integer validated above; render it inline so that the
        # page statement spends all of its parameter budget on the cursor and
        # the caller's business filters.
        query = query.order_by(*fields).limit(SQL('%d' % (page_size + 1)))
        return query

    def _row_bound(self, row):
        return tuple(getattr(row, field.name)
                     for field in self._all_order_fields)

    @property
    def adopted_scope(self):
        """First/last adopted key, or ``(None, None)`` before any load."""
        if not self._loaded:
            return None, None
        return self._key_lower, self._key_upper

    def page(self, page_size=100, cursor=None):
        """Fetch one bounded page.

        At most ``page_size + 1`` fact rows are read from the database; the
        extra row is used only to determine ``has_more``.  The returned
        :class:`Page` includes:

        * ``key_scope_lower`` / ``key_scope_upper`` - the full range of keys
          actually adopted by the last load (the widest bound any page may
          touch);
        * ``fetched_lower`` / ``fetched_upper`` - the first and last business
          rows this call actually read from the database, in database order
          fields plus the real primary key;
        * ``returned_lower`` / ``returned_upper`` - the same bounds restricted
          to the rows handed back (the look-ahead row is excluded);
        * ``next_cursor`` - cursor for the following page, present only when
          ``has_more`` is true;
        * ``statements`` - one receipt per statement, with its actual bound
          parameter count.
        """
        if page_size < 1:
            raise ValueError('page_size must be positive.')
        if not self._loaded:
            raise BoundedPagerError('No keys are loaded; call load() first.')

        self._statements = []
        query = self._build_query(page_size, cursor)
        sql, params = self.database.get_sql_context().sql(query).query()
        quota = self._quota()
        self._check_quota(sql, params, quota)

        cursor_obj = self.database.execute_sql(sql, params)
        wrapper = query._get_cursor_wrapper(cursor_obj)
        rows = list(wrapper)
        fetched = len(rows)
        self._record('select-page', sql, params, quota, fetched)

        returned = rows[:page_size]
        has_more = fetched > page_size

        fetched_lower = self._row_bound(rows[0]) if rows else None
        fetched_upper = self._row_bound(rows[-1]) if rows else None
        returned_lower = self._row_bound(returned[0]) if returned else None
        returned_upper = self._row_bound(returned[-1]) if returned else None
        next_cursor = returned_upper if has_more else None

        scope_lower, scope_upper = self.adopted_scope

        return Page(
            returned, self.null_keys, self._temp_name, quota,
            scope_lower, scope_upper, fetched_lower, fetched_upper,
            returned_lower, returned_upper, next_cursor, fetched,
            len(returned), has_more, tuple(self._statements))


def bounded_page(database, model, key_fields, order_by, blocks, page_size=100,
                 cursor=None, null_keys=NULL_KEYS_REJECT, where=None):
    """Convenience wrapper: load keys, fetch one page, then drop the table.

    Use :class:`BoundedPager` directly when fetching several pages from the
    same key set; this helper is for a single bounded page and cleans up
    before returning.
    """
    pager = BoundedPager(
        database, model, key_fields, order_by, null_keys, where=where)
    try:
        pager.load(blocks)
        return pager.page(page_size, cursor=cursor)
    finally:
        pager.close()
