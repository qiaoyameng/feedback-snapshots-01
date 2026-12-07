"""
Regression tests for role-qualified column lineage (playhouse.lineage).

The same physical ``person`` table is joined twice under two roles
(deliverer / handler).  The tests assert that the lineage derived from the
query Peewee actually compiles keeps the two roles independent, identifies the
outer key driving each filter, and can recompute derived outputs so they can
be checked against the rows the database really returns.

A second regression swaps the JOIN order of the two aliases and verifies that
the lineage (and the outer-key attribution) follows the new binding rather
than the physical table name.
"""

import unittest

from peewee import CharField
from peewee import DateField
from peewee import ForeignKeyField
from peewee import IntegerField
from peewee import Model
from peewee import SqliteDatabase
from peewee import fn

from playhouse.lineage import ColumnOrigin
from playhouse.lineage import LineageAnalyzer
from playhouse.lineage import evidence_report
from playhouse.lineage import recompute
from playhouse.lineage import verify


database = SqliteDatabase(':memory:')


class Person(Model):
    name = CharField()

    class Meta:
        database = database
        table_name = 'person'


class SalesOrder(Model):
    deliverer = ForeignKeyField(Person, field=Person.id)
    handler = ForeignKeyField(Person, field=Person.id)
    order_date = DateField()
    amount = IntegerField()

    class Meta:
        database = database
        table_name = 'sales_order'


class LineageTestCase(unittest.TestCase):
    def setUp(self):
        database.connect(reuse_if_open=True)
        database.create_tables([Person, SalesOrder])
        self.zhang = Person.create(name='张三')
        self.li = Person.create(name='李四')
        self.wang = Person.create(name='王五')
        SalesOrder.create(deliverer=self.zhang, handler=self.li,
                          order_date='2026-11-01', amount=100)
        SalesOrder.create(deliverer=self.zhang, handler=self.wang,
                          order_date='2026-12-05', amount=200)
        SalesOrder.create(deliverer=self.li, handler=self.zhang,
                          order_date='2026-12-07', amount=300)

    def tearDown(self):
        database.drop_tables([SalesOrder, Person])
        database.close()

    def _analyze(self, query):
        return LineageAnalyzer(database).analyze(query)

    def _query(self):
        deliverer = Person.alias('deliverer')
        handler = Person.alias('handler')
        latest = (SalesOrder
                  .select(fn.MAX(SalesOrder.order_date))
                  .where(SalesOrder.handler == deliverer.id)
                  .alias('latest_handled'))
        query = (deliverer
                 .select(deliverer.id,
                         deliverer.name.alias('deliverer_name'),
                         handler.name.alias('handler_name'),
                         (deliverer.name.concat('|').concat(handler.name))
                         .alias('pair'),
                         latest,
                         (deliverer.id * 10).alias('derived_x'))
                 .join(SalesOrder,
                       on=(SalesOrder.deliverer == deliverer.id))
                 .join(handler, on=(handler.id == SalesOrder.handler))
                 .where(deliverer.name == '张三')
                 .order_by(deliverer.id, handler.id))
        return query, deliverer, handler, latest

    def test_compiled_sql_matches_bound_query(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        bound_sql, bound_params = query.sql()
        self.assertEqual(lineage.sql, bound_sql)
        self.assertEqual(lineage.params, bound_params)

    def test_roles_resolve_to_same_physical_table(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        self.assertEqual(lineage.roles['deliverer'], 'person')
        self.assertEqual(lineage.roles['handler'], 'person')
        self.assertEqual(lineage.roles['t1'], 'sales_order')

    def test_same_column_keeps_independent_role_origins(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)

        deliverer_name = lineage.output('deliverer_name').origins
        handler_name = lineage.output('handler_name').origins
        self.assertEqual(deliverer_name, (
            ColumnOrigin('deliverer', 'person', 'name', 'outer'),))
        self.assertEqual(handler_name, (
            ColumnOrigin('handler', 'person', 'name', 'outer'),))

        # A single derived output reading the same physical column through
        # both roles must retain both origins, not collapse to the table.
        pair = lineage.output('pair')
        self.assertTrue(pair.derived)
        self.assertEqual(set(pair.origins), {
            ColumnOrigin('deliverer', 'person', 'name', 'outer'),
            ColumnOrigin('handler', 'person', 'name', 'outer'),
        })

    def test_filter_identifies_outer_key_and_bound_param(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        self.assertEqual(len(lineage.filters), 1)
        evidence = lineage.filters[0]
        self.assertEqual(evidence.scope, 'outer')
        self.assertEqual(evidence.value, '张三')
        self.assertEqual(evidence.origins, (
            ColumnOrigin('deliverer', 'person', 'name', 'outer'),))
        self.assertIn('"deliverer"."name"', evidence.predicate_sql)
        # The parameter position corresponds to the real bound params list.
        self.assertEqual(lineage.params[evidence.index], evidence.value)

    def test_scalar_subquery_origin_and_correlation_key(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        output = lineage.output('latest_handled')
        self.assertTrue(output.derived)
        # The aggregate column and its inner filter belong to the sub-query.
        self.assertIn(
            ColumnOrigin('t1', 'sales_order', 'order_date', 'inner'),
            output.origins)
        self.assertIn(
            ColumnOrigin('t1', 'sales_order', 'handler_id', 'inner'),
            output.origins)
        # The correlation references an outer-query role key.
        self.assertIn(
            ColumnOrigin('deliverer', 'person', 'id', 'outer_key'),
            output.origins)
        info = output.subquery
        self.assertEqual(info.function, 'max')
        self.assertEqual(info.table, 'sales_order')
        self.assertEqual(info.column, 'order_date')
        self.assertEqual(info.outer_keys, (
            ColumnOrigin('deliverer', 'person', 'id', 'outer_key'),))

    def test_recompute_matches_returned_rows(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        rows = list(query.dicts())
        self.assertEqual(len(rows), 2)
        recomputed, mismatches = verify(lineage, database, rows)
        self.assertEqual(mismatches, [])
        for row, rec in zip(rows, recomputed):
            self.assertEqual(rec['pair'], row['pair'])
            self.assertEqual(rec['derived_x'], row['derived_x'])
            self.assertEqual(rec['latest_handled'], row['latest_handled'])
        # Spot-check the actual recomputed values.
        self.assertEqual(recomputed[0]['pair'], '张三|李四')
        self.assertEqual(recomputed[0]['derived_x'], self.zhang.id * 10)
        self.assertEqual(recomputed[0]['latest_handled'], '2026-12-07')

    def test_swapped_join_order_flips_roles_and_outer_key(self):
        # Rebuild the report starting from the handler side, so the two
        # person aliases appear in the opposite JOIN order.
        handler = Person.alias('handler')
        deliverer = Person.alias('deliverer')
        latest = (SalesOrder
                  .select(fn.MAX(SalesOrder.order_date))
                  .where(SalesOrder.deliverer == handler.id)
                  .alias('latest_delivered'))
        query = (handler
                 .select(handler.id,
                         handler.name.alias('handler_name'),
                         deliverer.name.alias('deliverer_name'),
                         latest)
                 .join(SalesOrder,
                       on=(SalesOrder.handler == handler.id))
                 .join(deliverer,
                       on=(deliverer.id == SalesOrder.deliverer))
                 .where(handler.name == '李四')
                 .order_by(handler.id))

        lineage = self._analyze(query)
        sql, _ = query.sql()
        self.assertEqual(lineage.sql, sql)

        # The driving table now appears first and the filter rides on it.
        self.assertLess(sql.index('"person" AS "handler"'),
                        sql.index('"person" AS "deliverer"'))
        evidence = lineage.filters[0]
        self.assertEqual(evidence.value, '李四')
        self.assertEqual(evidence.origins, (
            ColumnOrigin('handler', 'person', 'name', 'outer'),))

        output = lineage.output('latest_delivered')
        self.assertEqual(output.subquery.outer_keys, (
            ColumnOrigin('handler', 'person', 'id', 'outer_key'),))
        self.assertIn(
            ColumnOrigin('t1', 'sales_order', 'deliverer_id', 'inner'),
            output.origins)

        rows = list(query.dicts())
        recomputed, mismatches = verify(lineage, database, rows)
        self.assertEqual(mismatches, [])
        self.assertEqual(recomputed[0]['latest_delivered'], '2026-12-07')

    def test_two_alias_lineage_are_distinct_across_orders(self):
        # The same physical column (person.name) must resolve to a different
        # role depending on which alias binds it, in both JOIN orderings.
        query_a, _, _, _ = self._query()
        lineage_a = self._analyze(query_a)
        self.assertEqual(
            lineage_a.output('deliverer_name').origins[0].role, 'deliverer')
        self.assertEqual(
            lineage_a.output('handler_name').origins[0].role, 'handler')

        handler = Person.alias('handler')
        deliverer = Person.alias('deliverer')
        query_b = (handler
                   .select(handler.name.alias('handler_name'),
                           deliverer.name.alias('deliverer_name'))
                   .join(SalesOrder,
                         on=(SalesOrder.handler == handler.id))
                   .join(deliverer,
                         on=(deliverer.id == SalesOrder.deliverer))
                   .where(handler.name == '李四'))
        lineage_b = self._analyze(query_b)
        self.assertEqual(
            lineage_b.output('handler_name').origins[0].role, 'handler')
        self.assertEqual(
            lineage_b.output('deliverer_name').origins[0].role, 'deliverer')

    def test_evidence_report_lists_every_output_and_filter(self):
        query, _, _, _ = self._query()
        lineage = self._analyze(query)
        rows = list(query.dicts())
        recomputed = [recompute(lineage, database, row) for row in rows]
        report = evidence_report(lineage, rows, recomputed)
        self.assertIn('deliverer -> person', report)
        self.assertIn('handler -> person', report)
        self.assertIn('pair (derived)', report)
        self.assertIn("'张三'", report)
        self.assertIn('recomputed', report)

    def test_inner_subquery_literal_filter_kept_in_inner_scope(self):
        deliverer = Person.alias('deliverer')
        latest = (SalesOrder
                  .select(fn.MAX(SalesOrder.order_date))
                  .where((SalesOrder.handler == deliverer.id)
                         & (SalesOrder.amount > 50))
                  .alias('latest'))
        query = (deliverer
                 .select(deliverer.id, latest)
                 .where(deliverer.name == '张三'))
        lineage = self._analyze(query)

        scopes = {(f.index, f.scope) for f in lineage.filters}
        # The literal bound inside the sub-query is inner; the outer driver
        # filter stays outer even though the literal is emitted first.
        self.assertEqual(dict((f.index, f.scope) for f in lineage.filters),
                         {0: 'inner', 1: 'outer'})
        inner = next(f for f in lineage.filters if f.index == 0)
        self.assertEqual(inner.value, 50)
        self.assertEqual(inner.origins, (
            ColumnOrigin('t1', 'sales_order', 'amount', 'inner'),))

        output = lineage.output('latest')
        self.assertIn(
            ColumnOrigin('t1', 'sales_order', 'amount', 'inner'),
            output.origins)
        self.assertIn(
            ColumnOrigin('deliverer', 'person', 'id', 'outer_key'),
            output.origins)

    def test_compound_where_attributes_each_param_once(self):
        deliverer = Person.alias('deliverer')
        query = (deliverer
                 .select(deliverer.id)
                 .where((deliverer.name == '张三')
                        & (deliverer.id.in_([1, 2])))
                 .where(deliverer.id > 0))
        lineage = self._analyze(query)
        # One evidence per bound parameter; enclosing AND predicates must not
        # double-count the same parameter.
        indices = [f.index for f in lineage.filters]
        self.assertEqual(indices, sorted(indices))
        self.assertEqual(len(indices), len(set(indices)))
        self.assertEqual([f.value for f in lineage.filters],
                         ['张三', 1, 2, 0])
        self.assertTrue(all(f.scope == 'outer' for f in lineage.filters))

    def test_projection_literal_is_not_treated_as_filter(self):
        deliverer = Person.alias('deliverer')
        query = (deliverer
                 .select(deliverer.id,
                         (deliverer.id * 10).alias('derived_x'))
                 .where(deliverer.name == '张三'))
        lineage = self._analyze(query)
        # The first bound value (10) belongs to the projection expression, so
        # the only filter evidence is the outer name predicate.
        self.assertEqual(lineage.params[0], 10)
        self.assertEqual(len(lineage.filters), 1)
        self.assertEqual(lineage.filters[0].value, '张三')
        self.assertEqual(lineage.filters[0].origins, (
            ColumnOrigin('deliverer', 'person', 'name', 'outer'),))


if __name__ == '__main__':
    unittest.main()
