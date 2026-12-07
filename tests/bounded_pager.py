from datetime import date
from datetime import datetime
from datetime import timedelta
from functools import reduce
import operator
import sqlite3

from peewee import DateField
from peewee import DateTimeField
from peewee import IntegerField
from peewee import TextField
from peewee import Tuple
from peewee import SQL
from playhouse.bounded_pager import BoundedPager
from playhouse.bounded_pager import BoundedPagerError
from playhouse.bounded_pager import InvalidKey
from playhouse.bounded_pager import NULL_KEYS_MATCH
from playhouse.bounded_pager import NULL_KEYS_REJECT
from playhouse.bounded_pager import QuotaExceeded
from playhouse.bounded_pager import _connection_quota
from playhouse.bounded_pager import _NULL_SENTINEL

from .base import BaseTestCase
from .base import TestModel


QUOTA = 12


class Fact(TestModel):
    site = TextField(null=True)
    doc_no = TextField(null=True)
    day = DateField()
    amount = IntegerField()
    happened = DateTimeField()
    state = TextField()


def fact_rows():
    """Facts deliberately containing ties and cross-key collisions.

    * ``T*`` keys repeat across blocks and each key has multiple facts.
    * Rows 0-5 share the same day/amount but differ in time, and rows 6-7
      share day/amount/time and are only separated by the real primary key.
    * ``NULL`` site keys share a day/amount/time tie with a non-null row.
    """
    base = datetime(2024, 1, 1, 0, 0)
    data = []
    for i in range(8):
        data.append(dict(
            site='T%d' % (i % 3), doc_no='D%d' % (i % 3),
            day=date(2024, 1, 1), amount=10,
            happened=base + timedelta(minutes=i),
            state='posted'))
    data.extend([
        dict(site='T0', doc_no='D0', day=date(2024, 1, 1), amount=10,
             happened=base + timedelta(minutes=6), state='posted'),
        dict(site='T1', doc_no='D1', day=date(2024, 1, 1), amount=10,
             happened=base + timedelta(minutes=6), state='posted'),
        dict(site='T0', doc_no='D0', day=date(2024, 1, 2), amount=5,
             happened=base + timedelta(minutes=1), state='void'),
        dict(site=None, doc_no='N1', day=date(2024, 1, 2), amount=5,
             happened=base, state='posted'),
        dict(site=None, doc_no='N2', day=date(2024, 1, 2), amount=5,
             happened=base, state='posted'),
        dict(site='T2', doc_no='D2', day=date(2024, 1, 2), amount=5,
             happened=base, state='posted'),
        dict(site='T3', doc_no='D3', day=date(2024, 1, 3), amount=1,
             happened=base, state='posted'),
    ])
    return data


def seed_facts(database):
    with database.atomic():
        for row in fact_rows():
            Fact.insert(**row).execute()


ORDER = (Fact.day, Fact.amount, Fact.happened)
KEY = (Fact.site, Fact.doc_no)


class TestBoundedPager(BaseTestCase):
    database = Fact._meta.database

    def setUp(self):
        super(TestBoundedPager, self).setUp()
        self._original_quota = _connection_quota(self.database)
        self.database.drop_tables([Fact], safe=True)
        self.database.create_tables([Fact])
        seed_facts(self.database)

    def tearDown(self):
        conn = self.database.connection()
        if hasattr(conn, 'setlimit'):
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER,
                          self._original_quota)
        self.database.drop_tables([Fact], safe=True)
        super(TestBoundedPager, self).tearDown()

    def set_quota(self, quota=QUOTA):
        conn = self.database.connection()
        if not hasattr(conn, 'setlimit'):
            self.skipTest('driver does not support connection.setlimit()')
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, quota)
        self.assertEqual(_connection_quota(self.database), quota)

    def reference_rows(self, keys, where=None):
        # Deliberately a single large statement, for use only during testing.
        # NULL key components are compared with IS NULL (row-value IN would
        # not match them, which is awkward to express and needlessly subtle).
        conn = self.database.connection()
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766)
        try:
            key_conditions = []
            for key in keys:
                parts = []
                for field, value in zip(KEY, key):
                    parts.append(field.is_null() if value is None
                                 else field == value)
                key_conditions.append(reduce(operator.and_, parts))
            query = (Fact
                     .select()
                     .where(reduce(operator.or_, key_conditions))
                     .order_by(Fact.day, Fact.amount, Fact.happened, Fact.id))
            if where is not None:
                query = query.where(*where)
            return [row.id for row in query.execute()]
        finally:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, QUOTA)

    def test_load_receipt_and_bounded_statements(self):
        self.set_quota()
        blocks = [
            [('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2')],
            [('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2')],
            [('T3', 'D3')],
        ]
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            where=(Fact.state == 'posted'))
        receipt = pager.load(blocks)

        self.assertEqual(receipt.input_rows, 7)
        self.assertEqual(receipt.valid_rows, 7)
        self.assertEqual(receipt.temp_rows, 4)
        self.assertEqual(receipt.duplicate_rows, 3)
        self.assertEqual(receipt.rejected_null_rows, 0)
        self.assertEqual(receipt.key_lower, ('T0', 'D0'))
        self.assertEqual(receipt.key_upper, ('T3', 'D3'))
        self.assertEqual(receipt.quota, QUOTA)

        # Every statement stays under the live connection limit.  With two
        # key columns and a quota of 12, each insert chunk holds six keys.
        self.assertEqual(receipt.chunk_rows, 6)
        self.assertEqual(receipt.chunks, 2)
        for stmt in receipt.statements:
            self.assertLessEqual(stmt.param_count, QUOTA)
            self.assertEqual(stmt.quota, QUOTA)

    def test_two_pages_with_ties_and_cross_block_duplicates(self):
        self.set_quota()
        blocks = [
            [('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2'), ('T0', 'D0')],
            [('T1', 'D1'), ('T2', 'D2'), ('T3', 'D3'), ('T1', 'D1')],
        ]
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            where=(Fact.state == 'posted'))
        pager.load(blocks)

        pages = []
        cursor = None
        while True:
            page = pager.page(2, cursor=cursor)
            pages.append(page)
            if not page.has_more:
                break
            cursor = page.next_cursor

        # Eleven posted facts; pages of two therefore require six requests.
        self.assertEqual(len(pages), 6)
        for page in pages:
            self.assertLessEqual(page.returned_rows, 2)
            self.assertLessEqual(page.fetched_rows, 3)
            for stmt in page.statements:
                self.assertLessEqual(stmt.param_count, QUOTA)

        ids = [row.id for page in pages for row in page.rows]
        self.assertEqual(len(ids), len(set(ids)))
        expected = self.reference_rows(
            [('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2'), ('T3', 'D3')],
            where=(Fact.state == 'posted',))
        self.assertEqual(ids, expected)

        # The first two pages must be the exact prefix of the reference list,
        # including the boundary tie.
        self.assertEqual(ids[:4], expected[:4])
        self.assertTrue(pages[0].has_more and pages[1].has_more)

        # Every page boundary is a strict continuation: the first row of page
        # N+1 is ordered after the last row of page N on the database's full
        # (report fields + real primary key) ordering.
        for previous, current in zip(pages, pages[1:]):
            prev = previous.rows[-1]
            curr = current.rows[0]
            prev_key = (prev.day, prev.amount, prev.happened, prev.id)
            curr_key = (curr.day, curr.amount, curr.happened, curr.id)
            self.assertGreater(curr_key, prev_key)
            self.assertGreater(current.fetched_lower, previous.next_cursor)

        # The tie rows on day=2024-01-01 amount=10 happened=00:06 are adjacent
        # and ordered by the real primary key, even across the page boundary.
        tie_ids = [row.id for row in Fact.select().where(
            Fact.day == date(2024, 1, 1), Fact.amount == 10,
            Fact.happened == datetime(2024, 1, 1, 0, 6),
            Tuple(Fact.site, Fact.doc_no).in_(
                [('T0', 'D0'), ('T1', 'D1')])).order_by(Fact.id)]
        positions = [ids.index(tid) for tid in tie_ids]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual([ids[i] for i in positions], tie_ids)

        # A page statement uses: business filter (1) + cursor row value (4) +
        # limit (1).  The first page has no cursor, so it uses even fewer.
        # The page statement spends its bound parameters only on the business
        # filter + cursor row value; the limit is rendered inline.
        self.assertEqual(pages[0].statements[0].param_count, 1)
        self.assertEqual(pages[1].statements[0].param_count, 5)

    def test_ties_broken_by_real_primary_key(self):
        # Facts with day=2024-01-01, amount=10, happened=00:06 belong to two
        # keys.  There are three such facts, two of which collide completely
        # on the report fields and must be ordered by the real primary key.
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT)
        pager.load([[('T0', 'D0'), ('T1', 'D1')]])
        tie_q = (Fact
                 .select()
                 .where(
                     Fact.day == date(2024, 1, 1),
                     Fact.amount == 10,
                     Fact.happened == datetime(2024, 1, 1, 0, 6),
                     Tuple(Fact.site, Fact.doc_no).in_(
                         [('T0', 'D0'), ('T1', 'D1')]))
                 .order_by(Fact.id))
        tie_ids = [row.id for row in tie_q]
        self.assertEqual(len(tie_ids), 3)

        page = pager.page(100)
        seen = [row.id for row in page.rows]
        positions = [seen.index(tid) for tid in tie_ids]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual([seen[i] for i in positions], tie_ids)

    def test_null_keys_match(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_MATCH,
            where=(Fact.state == 'posted'))
        receipt = pager.load([[('T0', 'D0'), (None, 'N1')]])
        self.assertEqual(receipt.input_rows, 2)
        self.assertEqual(receipt.valid_rows, 2)
        self.assertEqual(receipt.temp_rows, 2)
        # A NULL component sorts first, so the lower key begins with NULL.
        self.assertEqual(receipt.key_lower, (None, 'N1'))
        self.assertEqual(receipt.key_upper, ('T0', 'D0'))

        page = pager.page(100)
        sites = set(row.site for row in page.rows)
        self.assertIn(None, sites)
        null_rows = [row.id for row in page.rows if row.site is None]
        self.assertEqual(len(null_rows), 1)
        expected = self.reference_rows(
            [('T0', 'D0'), (None, 'N1')],
            where=(Fact.state == 'posted',))
        self.assertEqual([row.id for row in page.rows], expected)
        self.assertEqual(page.statements[0].param_count, 1)

    def test_null_keys_match_sentinel_collision(self):
        # A real empty-string key is distinct from a NULL key only because the
        # temporary table also stores a null flag.
        self.set_quota()
        self.database.execute_sql(
            'INSERT INTO "fact" (site, doc_no, day, amount, happened, '
            'state) VALUES (?, ?, ?, ?, ?, ?)',
            (_NULL_SENTINEL, 'N1', '2024-01-02', 5, '2024-01-01 00:00:00',
             'posted'))
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_MATCH,
            where=(Fact.state == 'posted'))
        receipt = pager.load([[(None, 'N1'), (_NULL_SENTINEL, 'N1')]])
        self.assertEqual(receipt.temp_rows, 2)

    def test_null_keys_reject(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            where=(Fact.state == 'posted'))
        receipt = pager.load([
            [('T0', 'D0'), (None, 'N1')],
            [(None, 'N2'), ('T1', 'D1')],
        ])
        self.assertEqual(receipt.input_rows, 4)
        self.assertEqual(receipt.valid_rows, 2)
        self.assertEqual(receipt.rejected_null_rows, 2)
        self.assertEqual(receipt.temp_rows, 2)
        self.assertEqual(receipt.key_lower, ('T0', 'D0'))
        self.assertEqual(receipt.key_upper, ('T1', 'D1'))

        page = pager.page(100)
        self.assertEqual(set(row.site for row in page.rows), set(['T0', 'T1']))

    def test_null_policy_is_required(self):
        with self.assertRaises(ValueError):
            BoundedPager(self.database, Fact, KEY, ORDER, None)

    def test_over_quota_statement_is_refused(self):
        # A two-column key with null flags needs four parameters per key.
        # With an explicit budget of three, even one key cannot be inserted;
        # the pager refuses it before sending anything to SQLite.
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_MATCH, quota=3)
        with self.assertRaises(QuotaExceeded):
            pager.load([[('T0', 'D0')]])
        self.assertEqual(self.database.execute_sql(
            'SELECT name FROM sqlite_temp_master WHERE name=?',
            (pager._temp_name,)).fetchall(), [])

    def test_invalid_key_drops_partial_table(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            table_name='bp_isolation')
        with self.assertRaises(InvalidKey):
            pager.load([[('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2')],
                        [('T3', 'D3'), (None,)]])

        self.assertFalse(pager.loaded)
        self.assertEqual(self.database.execute_sql(
            'SELECT name FROM sqlite_temp_master WHERE name=?',
            ('bp_isolation',)).fetchall(), [])

        # The next query on the same connection must not see leftover keys.
        pager.load([[('T3', 'D3')]])
        page = pager.page(100)
        self.assertEqual([row.site for row in page.rows], ['T3'])

        # And an independent pager using the same connection starts empty too.
        other = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            table_name='bp_isolation_other')
        other.load([[('T1', 'D1')]])
        self.assertEqual(set(row.site for row in other.page(100).rows),
                         set(['T1']))
        other.close()

    def test_input_generator_failure_drops_partial_table(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            table_name='bp_generator')

        def blocks():
            yield [('T0', 'D0'), ('T1', 'D1')]
            raise RuntimeError('producer failed')

        with self.assertRaises(RuntimeError):
            pager.load(blocks())
        self.assertFalse(pager.loaded)
        self.assertEqual(self.database.execute_sql(
            'SELECT name FROM sqlite_temp_master WHERE name=?',
            ('bp_generator',)).fetchall(), [])

    def test_works_inside_manual_commit(self):
        self.set_quota()
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_REJECT, table_name='bp_manual')
        with self.database.manual_commit():
            receipt = pager.load([[('T3', 'D3')]])
            self.assertEqual(receipt.temp_rows, 1)
            page = pager.page(100)
            self.assertEqual(set(row.site for row in page.rows), set(['T3']))
        pager.close()

    def test_load_replaces_prior_keys(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            table_name='bp_reload')
        pager.load([[('T0', 'D0'), ('T1', 'D1')]])
        first = set(r.site for r in pager.page(100).rows)
        self.assertEqual(first, set(['T0', 'T1']))

        pager.load([[('T3', 'D3')]])
        self.assertEqual([r.site for r in pager.page(100).rows], ['T3'])

    def test_close_drops_temp_table(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            table_name='bp_close')
        pager.load([[('T3', 'D3')]])
        self.assertTrue(self.database.execute_sql(
            'SELECT name FROM sqlite_temp_master WHERE name=?',
            ('bp_close',)).fetchall())
        pager.close()
        self.assertEqual(self.database.execute_sql(
            'SELECT name FROM sqlite_temp_master WHERE name=?',
            ('bp_close',)).fetchall(), [])
        with self.assertRaises(BoundedPagerError):
            pager.page(10)

    def test_existing_business_filters_preserved(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, KEY, ORDER, NULL_KEYS_REJECT,
            where=[Fact.state == 'posted',
                   Fact.happened >= datetime(2024, 1, 1, 0, 2),
                   Fact.happened < datetime(2024, 1, 1, 0, 5)])
        pager.load([[('T0', 'D0'), ('T1', 'D1'), ('T2', 'D2')]])
        page = pager.page(100)
        self.assertEqual(len(page.rows), 3)
        self.assertEqual([row.happened.minute for row in page.rows],
                         [2, 3, 4])
        # The business filters are preserved; the limit is inline, so only
        # the state and the two time bounds are bound parameters.
        self.assertEqual(page.statements[0].param_count, 3)

    def test_ordering_must_be_ascending(self):
        with self.assertRaises(ValueError):
            BoundedPager(self.database, Fact, KEY, (Fact.day.desc(),),
                         NULL_KEYS_REJECT)

    def test_cursor_validation(self):
        self.set_quota()
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_REJECT)
        pager.load([[('T0', 'D0')]])
        with self.assertRaises(ValueError):
            pager.page(2, cursor=(date(2024, 1, 1),))
        with self.assertRaises(ValueError):
            pager.page(2, cursor='not-a-cursor')

    def test_no_keys_loaded(self):
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_REJECT)
        with self.assertRaises(BoundedPagerError):
            pager.page(10)

    def test_empty_load(self):
        self.set_quota()
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_REJECT)
        receipt = pager.load([])
        self.assertEqual(receipt.input_rows, 0)
        self.assertEqual(receipt.temp_rows, 0)
        self.assertIsNone(receipt.key_lower)
        self.assertIsNone(receipt.key_upper)
        page = pager.page(10)
        self.assertEqual(page.rows, [])
        self.assertFalse(page.has_more)
        self.assertIsNone(page.next_cursor)

    def test_empty_page_stops_pagination(self):
        # Keys exist but the business filter excludes every matching fact.
        self.set_quota()
        pager = BoundedPager(self.database, Fact, KEY, ORDER,
                             NULL_KEYS_REJECT,
                             where=(Fact.state == 'missing'))
        pager.load([[('T0', 'D0')]])
        page = pager.page(10)
        self.assertEqual(page.rows, [])
        self.assertEqual(page.fetched_rows, 0)
        self.assertFalse(page.has_more)

    def test_single_component_key(self):
        self.set_quota()
        pager = BoundedPager(
            self.database, Fact, (Fact.site,), ORDER, NULL_KEYS_REJECT,
            where=(Fact.state == 'posted'))
        receipt = pager.load([[('T0',), ('T1',), ('T0',)]])
        self.assertEqual(receipt.input_rows, 3)
        self.assertEqual(receipt.temp_rows, 2)
        self.assertEqual(receipt.duplicate_rows, 1)
        page = pager.page(100)
        self.assertEqual(set(row.site for row in page.rows),
                         set(['T0', 'T1']))


class TestBoundedPagerUnsupported(BaseTestCase):
    def test_getlimit_required(self):
        class FakeDb(object):
            def connection(self):
                return object()

            def execute_sql(self, sql, params=None):
                raise AssertionError('should not execute SQL')

        with self.assertRaises(QuotaExceeded):
            _connection_quota(FakeDb())
