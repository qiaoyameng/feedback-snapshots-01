"""End-to-end measurement for playhouse.bounded_pager at quota=12.

Run from the repository root::

    python examples/bounded_pager_demo.py

The script reproduces the report scenario:

* SQLite's connection limit is lowered to 12 bound parameters.
* Every page keeps a pre-existing state + time-range business filter.
* Tens of thousands of keys arrive in several blocks that repeat keys; each
  key has multiple fact rows, and some rows share day/amount/time across block
  boundaries.
* Two consecutive pages are checked against a reference query executed with a
  temporarily raised limit.
* Both null policies are measured.
* An invalid key is injected halfway through a load; afterwards a second query
  is taken from the same connection to prove the leftover temporary keys do not
  leak.
"""
import datetime
from functools import reduce
import operator
import sqlite3

from peewee import DateField
from peewee import DateTimeField
from peewee import IntegerField
from peewee import Model
from peewee import SqliteDatabase
from peewee import TextField
from playhouse.bounded_pager import (
    BoundedPager,
    InvalidKey,
    NULL_KEYS_MATCH,
    NULL_KEYS_REJECT)

QUOTA = 12
REFERENCE_QUOTA = 32766
PAGE_SIZE = 7

db = SqliteDatabase(':memory:')


class Base(Model):
    class Meta:
        database = db


class DailyFact(Base):
    site = TextField(null=True)
    doc_no = TextField(null=True)
    day = DateField()
    amount = IntegerField()
    recorded_at = DateTimeField()
    state = TextField()


KEY = (DailyFact.site, DailyFact.doc_no)
ORDER = (DailyFact.day, DailyFact.amount, DailyFact.recorded_at)

# Site/doc pairs.  The first five are used by input; all repeat across blocks.
KEYS = [('S%02d' % i, 'D%02d' % j) for i in range(6) for j in range(4)]
BLOCKS = [
    KEYS[:10],
    KEYS[6:16],
    KEYS[12:24] + KEYS[:4],  # Repeats keys already seen in other blocks.
]


def seed():
    base_day = datetime.date(2024, 1, 1)
    base_time = datetime.datetime(2024, 1, 1, 0, 0)
    rows = []
    # Multiple facts per key, with status and timestamps inside/outside the
    # retained business filter.
    for kx, key in enumerate(KEYS):
        for f in range(3):
            rows.append({
                'site': key[0], 'doc_no': key[1],
                'day': base_day + datetime.timedelta(days=kx // 8),
                'amount': (kx + f) % 4 * 10,
                'recorded_at': base_time + datetime.timedelta(
                    minutes=(kx + f) % 9),
                'state': 'posted' if f == 0 else 'void',
            })
    # Deliberate cross-block boundary tie: eight facts (keys drawn from
    # different input blocks) share day/amount/recorded_at and sort first.
    # With PAGE_SIZE=7 the page-1/page-2 boundary falls inside this group,
    # so only the real primary key decides where page 1 ends.
    for kx in range(16, 24):
        key = KEYS[kx]
        rows.append({
            'site': key[0], 'doc_no': key[1],
            'day': base_day,
            'amount': -10,
            'recorded_at': base_time,
            'state': 'posted',
        })
    # Null-key facts for the null policy comparison.
    rows.extend([
        {'site': None, 'doc_no': 'N1', 'day': base_day,
         'amount': 10, 'recorded_at': base_time, 'state': 'posted'},
        {'site': None, 'doc_no': 'N2', 'day': base_day,
         'amount': 10, 'recorded_at': base_time, 'state': 'posted'},
    ])
    with db.atomic():
        for i in range(0, len(rows), 40):
            DailyFact.insert_many(rows[i:i + 40]).execute()


def business_filter(start, end):
    """Existing parameterised business query: state and a time range."""
    return [DailyFact.state == 'posted',
            DailyFact.recorded_at >= start,
            DailyFact.recorded_at < end]


def receipt_rows(statements):
    return ['  %-16s params=%d quota=%d rows=%s' % (
        stmt.kind, stmt.param_count, stmt.quota,
        '-' if stmt.rows is None else stmt.rows) for stmt in statements]


def business_rows(pager, page_size=PAGE_SIZE):
    """Consume all pages, returning ids and per-page measurements."""
    ids, cursor, pages = [], None, []
    while True:
        page = pager.page(page_size, cursor=cursor)
        pages.append(page)
        ids.extend(row.id for row in page.rows)
        if not page.has_more:
            break
        cursor = page.next_cursor
    return ids, pages


def reference_ids(keys, where):
    """One large reference query; only usable with the raised limit."""
    conn = db.connection()
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, REFERENCE_QUOTA)
    try:
        # NULL key components must compare with IS NULL; a row-value IN()
        # does not match NULL in SQLite.
        conditions = []
        for key in keys:
            parts = []
            for field, value in zip(KEY, key):
                parts.append(field.is_null() if value is None
                             else field == value)
            conditions.append(reduce(operator.and_, parts))
        rows = (DailyFact
                .select()
                .where(reduce(operator.or_, conditions))
                .where(*where)
                .order_by(*ORDER, DailyFact.id))
        return [row.id for row in rows]
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, QUOTA)


def show_page(label, page):
    print('  %s rows=%d fetched=%d has_more=%s params=%d' % (
        label, page.returned_rows, page.fetched_rows, page.has_more,
        page.statements[0].param_count if page.statements else 0))
    print('    key scope   : %r .. %r' % (
        page.key_scope_lower, page.key_scope_upper))
    print('    fetched from: %r .. %r' % (
        page.fetched_lower, page.fetched_upper))
    print('    returned    : %r .. %r' % (
        page.returned_lower, page.returned_upper))
    print('    next cursor : %r' % (page.next_cursor,))
    for line in receipt_rows(page.statements):
        print('   ', line)


def page_range(pages):
    """Actual fetched business-row range across the supplied pages."""
    lower = next(p.fetched_lower for p in pages if p.fetched_lower is not None)
    upper = next(p.fetched_upper for p in reversed(pages)
                 if p.fetched_upper is not None)
    return lower, upper


def main():
    db.create_tables([DailyFact])
    seed()
    conn = db.connection()
    conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, QUOTA)
    print('Live SQLite variable limit on this connection: %d' % QUOTA)

    where = business_filter(datetime.datetime(2024, 1, 1, 0, 0),
                            datetime.datetime(2024, 1, 3, 0, 0))

    print('\n== 1. Load repeated key blocks, NULL keys = match ==')
    pager = BoundedPager(db, DailyFact, KEY, ORDER, NULL_KEYS_MATCH,
                         where=where, table_name='bp_match')
    receipt = pager.load(BLOCKS + [[(None, 'N1')]])
    for attr in ('input_rows', 'valid_rows', 'temp_rows', 'duplicate_rows',
                 'rejected_null_rows', 'chunk_rows', 'chunks', 'quota'):
        print('  %-20s %s' % (attr + ':', getattr(receipt, attr)))
    print('  adopted key range : %r .. %r' % (
        receipt.key_lower, receipt.key_upper))
    print('  load statements:')
    for line in receipt_rows(receipt.statements[:4]):
        print('   ', line)
    print('    ... %d load statements total; largest parameter count = %d' % (
        len(receipt.statements),
        max(s.param_count for s in receipt.statements)))

    ids, pages = business_rows(pager)
    first, second = pages[0], pages[1]
    print('\n== 2. Consecutive pages ==')
    show_page('page 1', first)
    show_page('page 2', second)
    print('  two-page fetched business-row range: %r .. %r' % page_range(
        [first, second]))

    print('\n== 3. Reference query with large limit ==')
    reference = reference_ids(
        [(None, 'N1')] + KEYS,
        [DailyFact.state == 'posted',
         DailyFact.recorded_at >= datetime.datetime(2024, 1, 1),
         DailyFact.recorded_at < datetime.datetime(2024, 1, 3)])
    print('  reference rows=%d  paged rows=%d  equal=%s' % (
        len(reference), len(ids), ids == reference))
    print('  no duplicate ids: %s' % (len(ids) == len(set(ids))))
    print('  first two pages: %r' % ids[:2 * PAGE_SIZE])

    # Confirm the boundary tie: facts with identical day/amount/time.
    tie = (DailyFact
           .select(DailyFact.id, DailyFact.site, DailyFact.doc_no)
           .where(DailyFact.day == datetime.date(2024, 1, 1),
                  DailyFact.amount == -10,
                  DailyFact.recorded_at == datetime.datetime(2024, 1, 1, 0, 0))
           .order_by(DailyFact.id))
    print('  boundary tie (same day/amount/time, ordered by real PK):')
    for row in tie:
        print('    id=%d site=%s doc=%s' % (row.id, row.site, row.doc_no))
    pager.close()

    print('\n== 4. NULL keys = reject ==')
    pager = BoundedPager(db, DailyFact, KEY, ORDER, NULL_KEYS_REJECT,
                         where=where, table_name='bp_reject')
    receipt = pager.load(BLOCKS + [[(None, 'N1'), (None, 'N2')]])
    print('  input=%d valid=%d rejected_null=%d temp=%d' % (
        receipt.input_rows, receipt.valid_rows, receipt.rejected_null_rows,
        receipt.temp_rows))
    ids, pages = business_rows(pager)
    reference = reference_ids(KEYS, where)
    print('  reference rows=%d  paged rows=%d  equal=%s' % (
        len(reference), len(ids), ids == reference))
    print('  max page parameter count = %d' % max(
        s.param_count for page in pages for s in page.statements))
    pager.close()

    print('\n== 5. Invalid key halfway through, then reuse the connection ==')
    bad_blocks = [BLOCKS[0], BLOCKS[1], BLOCKS[2] +
                  [('S99', 'D99', 'extra')]]  # Wrong component count.
    pager = BoundedPager(db, DailyFact, KEY, ORDER, NULL_KEYS_REJECT,
                         where=where, table_name='bp_after_error')
    try:
        pager.load(bad_blocks)
    except InvalidKey as exc:
        print('  invalid key rejected: %s' % exc)
    leftover = db.execute_sql(
        "SELECT name FROM sqlite_temp_master WHERE name LIKE 'bp_%'")
    print('  bp_* temp tables left after failure: %r' % [
        row[0] for row in leftover])

    # A fresh query on the same connection: only its own key, so nothing from
    # the failed absolute load can widen the result.
    pager = BoundedPager(db, DailyFact, KEY, ORDER, NULL_KEYS_REJECT,
                         where=where, table_name='bp_next')
    receipt = pager.load([[('S05', 'D03')]])
    page = pager.page(PAGE_SIZE)
    print('  next load adopted=%d rows=%d fetched=%d' % (
        receipt.temp_rows, page.returned_rows, page.fetched_rows))
    print('  next page sites=%r' % sorted(set(
        row.site for row in page.rows)))
    print('  next query statements:')
    for line in receipt_rows(page.statements):
        print('   ', line)
    pager.close()

    db.close()


if __name__ == '__main__':
    main()
