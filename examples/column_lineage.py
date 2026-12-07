"""
Role-qualified column lineage example.

A single ``person`` table plays two roles in a sales report: the *deliverer*
and the *handler*.  Both are joined through separate aliases, so storing
lineage as only ``report_column -> person.name`` cannot tell the two apart.

This example uses ``playhouse.lineage`` to:

1. Compile the report the way Peewee really binds it and record, per output,
   which role supplies each value and which outer key drives each filter.
2. Keep the two roles independent even when one derived output reads the same
   physical column through both aliases.
3. Recompute the derived outputs and check them against the returned rows.
4. Rebuild the report with the two aliases joined in the opposite order and
   show that the lineage (and the outer-key attribution) follows the new
   binding.
"""

from peewee import CharField
from peewee import DateField
from peewee import ForeignKeyField
from peewee import IntegerField
from peewee import Model
from peewee import SqliteDatabase
from peewee import fn

from playhouse.lineage import LineageAnalyzer
from playhouse.lineage import evidence_report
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


def build_data():
    database.connect(reuse_if_open=True)
    database.create_tables([Person, SalesOrder])
    zhang = Person.create(name='张三')
    li = Person.create(name='李四')
    wang = Person.create(name='王五')
    SalesOrder.create(deliverer=zhang, handler=li,
                      order_date='2026-11-01', amount=100)
    SalesOrder.create(deliverer=zhang, handler=wang,
                      order_date='2026-12-05', amount=200)
    SalesOrder.create(deliverer=li, handler=zhang,
                      order_date='2026-12-07', amount=300)
    return zhang


def deliverer_driven_report():
    # person AS deliverer -> sales_order -> person AS handler.
    deliverer = Person.alias('deliverer')
    handler = Person.alias('handler')
    latest_handled = (SalesOrder
                      .select(fn.MAX(SalesOrder.order_date))
                      .where(SalesOrder.handler == deliverer.id)
                      .alias('latest_handled'))
    return (deliverer
            .select(deliverer.id,
                    deliverer.name.alias('deliverer_name'),
                    handler.name.alias('handler_name'),
                    (deliverer.name.concat('|').concat(handler.name))
                    .alias('pair'),
                    latest_handled)
            .join(SalesOrder,
                  on=(SalesOrder.deliverer == deliverer.id))
            .join(handler, on=(handler.id == SalesOrder.handler))
            .where(deliverer.name == '张三')
            .order_by(deliverer.id, handler.id))


def handler_driven_report():
    # Same aliases, opposite JOIN order:
    # person AS handler -> sales_order -> person AS deliverer.
    handler = Person.alias('handler')
    deliverer = Person.alias('deliverer')
    latest_delivered = (SalesOrder
                        .select(fn.MAX(SalesOrder.order_date))
                        .where(SalesOrder.deliverer == handler.id)
                        .alias('latest_delivered'))
    return (handler
            .select(handler.id,
                    handler.name.alias('handler_name'),
                    deliverer.name.alias('deliverer_name'),
                    latest_delivered)
            .join(SalesOrder, on=(SalesOrder.handler == handler.id))
            .join(deliverer, on=(deliverer.id == SalesOrder.deliverer))
            .where(handler.name == '李四')
            .order_by(handler.id))


def run(title, query):
    print('=' * 72)
    print(title)
    print('=' * 72)
    lineage = LineageAnalyzer(database).analyze(query)
    rows = list(query.dicts())
    recomputed, mismatches = verify(lineage, database, rows)
    print(evidence_report(lineage, rows, recomputed))
    print('mismatches:', mismatches)
    print()


if __name__ == '__main__':
    build_data()
    run('Report A: deliverer-driven JOIN order', deliverer_driven_report())
    run('Report B: handler-driven JOIN order (aliases swapped)',
        handler_driven_report())
