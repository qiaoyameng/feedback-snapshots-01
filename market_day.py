"""市场日表的分批入库器。

同一种商品的价格与促销说明由两条相互独立的报送渠道驱动，各自带有
独立的报送版次：

* 全量文件只携带价格（含其版次）。文件中的空栏是价格被显式清空的值，
  而不是“缺字段”。
* 增量消息只携带促销说明（含其版次）。消息缺少价格字段时，价格必须
  保持旧状态；说明本身允许用 ``None`` 显式清空。

入库仍然走 Peewee 的 ``insert_many(...).on_conflict(...)`` 批写，不会退化成
逐条提交。冲突时不再用“整行最大版号”作条件，而是让每一列只与自己的
版次比较：``EXCLUDED.<列版次> > 表内.<列版次>`` 才推进该列，否则保留表内
旧值。因此迟到的旧版批次无法把任何无关列回带成旧值，显式的 ``NULL`` 也能
作为新值正常写入。
"""

from peewee import (
    Case,
    EXCLUDED,
    IntegerField,
    Model,
    SQL,
    TextField,
    chunked,
)

SKU = 'sku'
PRICE = 'price'
PRICE_VERSION = 'price_version'
NOTE = 'note'
NOTE_VERSION = 'note_version'


class MarketDay(Model):
    """同一商品号（``sku``）唯一，价格与说明各带独立版次。"""

    sku = IntegerField(unique=True)
    price = IntegerField(null=True)
    price_version = IntegerField(default=0)
    note = TextField(null=True)
    note_version = IntegerField(default=0)

    class Meta:
        table_name = 'market_day'
        constraints = [SQL('CHECK ("price" IS NULL OR "price" >= 0)')]


def _versioned_update(model, value_name, version_name):
    """构造一个字段对的“按自己版次推进”的 ON CONFLICT 更新映射。

    只有候选行的版次严格更新时才写入候选值（候选值允许是显式 NULL），
    版次相同或更旧则保留表内现值与现版次。
    """
    value_field = getattr(model, value_name)
    version_field = getattr(model, version_name)
    is_newer = getattr(EXCLUDED, version_name) > version_field
    return {
        value_field: Case(
            None,
            [(is_newer, getattr(EXCLUDED, value_name))],
            default=value_field),
        version_field: Case(
            None,
            [(is_newer, getattr(EXCLUDED, version_name))],
            default=version_field),
    }


# 每个可独立推进的字段对：(值列, 版次列)。
_FIELD_PAIRS = (
    (PRICE, PRICE_VERSION),
    (NOTE, NOTE_VERSION),
)


class MarketDayWriter:
    """把报送行按形状分组后，以真实批量 SQL 写入 ``market_day``。

    一次提交中形状相同（携带的字段对集合相同）的行会被合并进同一条
    ``insert_many`` 语句，并按 ``batch_size`` 切批；不同形状各自成批，
    从而让“缺字段”的行根本不会把该字段放进 INSERT 列与冲突更新里。
    """

    def __init__(self, database, model=None, batch_size=100):
        self.database = database
        self.model = model if model is not None else MarketDay
        self.model.bind(database, bind_refs=False, bind_backrefs=False)
        self.batch_size = batch_size

    def create_table(self):
        self.database.create_tables([self.model])

    def submit_full_file(self, rows):
        """全量文件入口：只推进价格列，空栏是显式清空。"""
        return self._flush(self._group(rows, (PRICE,)))

    def submit_incremental(self, events):
        """增量消息入口：只推进说明列，缺价格字段时价格保持旧状态。"""
        return self._flush(self._group(events, (NOTE,)))

    def submit_rows(self, rows):
        """整行入口：两栏都在，但仍各自按自己的版次独立推进。"""
        return self._flush(self._group(rows, (PRICE, NOTE)))

    def _group(self, rows, allowed_fields):
        groups = {}
        for row in rows:
            if SKU not in row:
                raise ValueError('报送行缺少商品号: %r' % (row,))

            carried = []
            fields = [self.model.sku]
            values = [row[SKU]]
            update = {}
            for value_name, version_name in _FIELD_PAIRS:
                if value_name not in allowed_fields:
                    continue
                # 必须显式带键：None 是合法的显式值，缺键则表示该渠道
                # 根本不负责这一字段，整列都不进入本批 SQL。
                if value_name not in row or version_name not in row:
                    continue
                carried.append(value_name)
                fields.append(getattr(self.model, value_name))
                fields.append(getattr(self.model, version_name))
                values.append(row[value_name])
                values.append(row[version_name])
                update.update(
                    _versioned_update(self.model, value_name, version_name))

            if not carried:
                raise ValueError('报送行没有携带任何可写入字段: %r' % (row,))

            shape = frozenset(carried)
            group = groups.get(shape)
            if group is None:
                group = {'fields': fields, 'update': update, 'rows': []}
                groups[shape] = group
            group['rows'].append(tuple(values))
        return groups

    def _flush(self, groups):
        statements = 0
        # 一次提交内的多批要么全部落库、要么整体回滚；若外部已开启事务，
        # atomic() 退化为 savepoint，不会提前提交外层事务。
        with self.database.atomic():
            for group in groups.values():
                for batch in chunked(group['rows'], self.batch_size):
                    query = (
                        self.model
                        .insert_many(batch, fields=group['fields'])
                        .on_conflict(
                            conflict_target=[self.model.sku],
                            update=group['update']))
                    # 显式指定本写入器的连接，避免多个写入器对同一模型
                    # 全局 bind 互相覆盖。
                    query.execute(self.database)
                    statements += 1
        return statements
