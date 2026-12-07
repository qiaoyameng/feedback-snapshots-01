"""
Chain between JSONField-stored step parameters and a legacy row format.

The collection database keeps per-step parameters as a JSON array in a
JSONField. The review side exchanges selected array members as legacy
rows - one row per (record, index) - and later restores the small change
described by a receipt of per-key operations, using partial JSON updates
so members that were not selected are never rewritten.
"""

from collections import namedtuple

from peewee import MySQLDatabase
from peewee import PostgresqlDatabase
from peewee import fn

__all__ = [
    'APPLIED',
    'PENDING',
    'MISSING',
    'NULL',
    'STRING',
    'NUMBER',
    'OP_SET',
    'OP_DELETE',
    'LegacyRow',
    'StaleReceipt',
    'export_rows',
    'apply_receipt',
]

# Legacy row categories.
MISSING = 'missing'  # No member at the index.
NULL = 'null'  # Explicit JSON null.
STRING = 'string'  # JSON string.
NUMBER = 'number'  # JSON number.

# Receipt operations.
OP_SET = 'set'  # Write a scalar at the index.
OP_DELETE = 'delete'  # Remove the member at the index.

# Outcomes of apply_receipt().
APPLIED = 'applied'
PENDING = 'pending'

# A legacy row: record number, actual index along the JSON path, the
# category of the member, and its (nullable) scalar value.
LegacyRow = namedtuple('LegacyRow', ('record', 'index', 'category', 'scalar'))


class StaleReceipt(Exception):
    """The document no longer matches the export the receipt came from."""


_TYPE_TO_CATEGORY = {
    'integer': NUMBER, 'real': NUMBER,  # SQLite.
    'number': NUMBER,  # PostgreSQL.
    'INTEGER': NUMBER, 'DOUBLE': NUMBER, 'DECIMAL': NUMBER,  # MySQL.
    'text': STRING, 'string': STRING, 'STRING': STRING,
    'null': NULL, 'NULL': NULL,
}


def _categorize(json_type):
    if json_type is None:
        return MISSING
    try:
        return _TYPE_TO_CATEGORY[json_type]
    except KeyError:
        raise ValueError('unsupported JSON type at array index: %r'
                         % (json_type,))


def _passthrough(value):
    return value


def _type_expression(model, field, index):
    # A real JSON-type query at the array index. python_value() keeps the
    # model cursor from re-interpreting the type name through the JSONField
    # converter, which would read the string 'null' back as JSON.
    database = model._meta.database
    if isinstance(database, PostgresqlDatabase):
        expr = fn.jsonb_typeof(field[index])
    elif isinstance(database, MySQLDatabase):
        expr = fn.json_type(field[index])
    else:
        expr = fn.json_type(field, '$[%d]' % index)
    return expr.python_value(_passthrough)


def export_rows(model, field, record, indexes):
    """Export the members at `indexes` of one record's JSON array as legacy
    rows, in index order, using real JSONField queries."""
    indexes = list(indexes)
    pk = model._meta.primary_key
    columns = []
    for index in indexes:
        columns.append(field[index].alias('scalar_%d' % index))
        columns.append(_type_expression(model, field, index)
                       .alias('jtype_%d' % index))
    row = model.select(*columns).where(pk == record).get()
    legacy_rows = []
    for index in indexes:
        category = _categorize(getattr(row, 'jtype_%d' % index))
        scalar = (getattr(row, 'scalar_%d' % index)
                  if category in (STRING, NUMBER) else None)
        legacy_rows.append(LegacyRow(record, index, category, scalar))
    return legacy_rows


def apply_receipt(model, field, record, exported, receipt):
    """Apply a receipt of (index, operation, scalar) triples to one record.

    `exported` holds the legacy rows the receipt was built from; only keys
    selected there are eligible, and each operation is checked against its
    exported row right before it runs. If the member at the index no
    longer matches the export - e.g. an earlier delete in the same receipt
    shifted the array, or another writer filled a previously-missing slot
    - the record's changes are rolled back and the record is reported
    PENDING for re-review. Members without an operation are never
    rewritten.
    """
    selected = dict((row.index, row) for row in exported)
    pk = model._meta.primary_key
    database = model._meta.database
    try:
        with database.atomic():
            for index, operation, scalar in receipt:
                expected = selected.get(index)
                if expected is None:
                    continue  # Key not selected in the original receipt.
                current = export_rows(model, field, record, (index,))[0]
                if ((current.category, current.scalar) !=
                        (expected.category, expected.scalar)):
                    raise StaleReceipt(
                        'record %r index %d: export said %s/%r, found %s/%r'
                        % (record, index, expected.category, expected.scalar,
                           current.category, current.scalar))
                if operation == OP_SET:
                    change = field[index].set(scalar)
                elif operation == OP_DELETE:
                    change = field[index].remove()
                else:
                    raise ValueError('unknown receipt operation: %r'
                                     % (operation,))
                model.update({field: change}).where(pk == record).execute()
    except StaleReceipt:
        return PENDING
    return APPLIED
