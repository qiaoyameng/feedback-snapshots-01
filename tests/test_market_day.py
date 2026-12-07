import threading

import pytest

from peewee import IntegrityError
from peewee import SqliteDatabase

from market_day import MarketDay
from market_day import MarketDayWriter


SKU = 1


class SQLRecorder:
    """记录真正下发给 SQLite 驱动的语句，用于核验仍是批量 SQL。"""

    def __init__(self, database):
        self.database = database
        self.calls = []

    def __enter__(self):
        original = self.database.execute_sql

        def spy(sql, params=None):
            self.calls.append((sql, params or []))
            return original(sql, params)

        self.database.execute_sql = spy
        return self

    def __exit__(self, *exc):
        del self.database.execute_sql


@pytest.fixture
def writer():
    database = SqliteDatabase(':memory:')
    app = MarketDayWriter(database)
    app.create_table()
    return app


def snapshot(database, sku=SKU):
    cursor = database.execute_sql(
        'SELECT price, price_version, note, note_version '
        'FROM market_day WHERE sku = ?',
        (sku,))
    return cursor.fetchone()


def test_per_column_versions_and_two_connection_staggered_commit(tmp_path):
    path = tmp_path / 'market.db'
    db_a = SqliteDatabase(
        str(path),
        pragmas=(('journal_mode', 'wal'), ('busy_timeout', 15000)))
    db_b = SqliteDatabase(
        str(path),
        pragmas=(('journal_mode', 'wal'), ('busy_timeout', 15000)))
    writer_a = MarketDayWriter(db_a)
    writer_a.create_table()
    writer_b = MarketDayWriter(db_b)

    staged = threading.Event()
    release = threading.Event()

    def other_connection():
        # 该连接更早进入写事务并持有写锁，直到 A 的批次排队后才提交。
        # 外层 atomic 控制提交时机；写入器内部的 atomic 退化为 savepoint。
        with MarketDay.bind_ctx(db_b):
            with db_b.atomic():
                writer_b.submit_rows([{
                    'sku': SKU,
                    'price': 50, 'price_version': 5,
                    # 缓存里的旧说明，版次 8 已落后。
                    'note': '满减', 'note_version': 8,
                }])
                staged.set()
                release.wait(timeout=5)
            # 离开 atomic 时才真正提交。

    thread = threading.Thread(target=other_connection)
    thread.start()
    staged.wait(timeout=5)

    writer_a.submit_full_file([
        {'sku': SKU, 'price': 40, 'price_version': 4}])
    writer_a.submit_incremental([
        {'sku': SKU, 'note': '满减', 'note_version': 8}])
    # 迟到的价格版 3：无权覆盖版 4/5 的价格。
    writer_a.submit_full_file([
        {'sku': SKU, 'price': 30, 'price_version': 3}])
    # 说明版 9 显式清空。
    writer_a.submit_incremental([
        {'sku': SKU, 'note': None, 'note_version': 9}])

    release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()

    with MarketDay.bind_ctx(db_a):
        row = MarketDay.get(MarketDay.sku == SKU)
    assert row.price == 50
    assert row.price_version == 5
    assert row.note is None
    assert row.note_version == 9
    # 原始 SQL 查询与 ORM 结果一致，版次各自可追溯。
    assert snapshot(db_a) == (50, 5, None, 9)


def test_full_file_empty_column_clears_price_but_incremental_keeps_it(writer):
    writer.submit_full_file([
        {'sku': SKU, 'price': 40, 'price_version': 4}])
    writer.submit_incremental([
        {'sku': SKU, 'note': '满减', 'note_version': 8}])
    assert snapshot(writer.database) == (40, 4, '满减', 8)

    # 全量文件空栏是价格清空的显式值。
    writer.submit_full_file([
        {'sku': SKU, 'price': None, 'price_version': 5}])
    assert snapshot(writer.database) == (None, 5, '满减', 8)

    # 增量消息不带价格键时，价格必须保持旧状态（此处仍为 NULL）。
    writer.submit_incremental([
        {'sku': SKU, 'note': '换购', 'note_version': 9}])
    assert snapshot(writer.database) == (None, 5, '换购', 9)


def test_incremental_none_clears_note_and_stale_versions_are_ignored(writer):
    writer.submit_full_file([
        {'sku': SKU, 'price': 40, 'price_version': 4}])
    writer.submit_incremental([
        {'sku': SKU, 'note': '满减', 'note_version': 8}])

    writer.submit_incremental([
        {'sku': SKU, 'note': None, 'note_version': 9}])
    assert snapshot(writer.database) == (40, 4, None, 9)

    # 更旧与相等的说明版次都不能回带值（严格大于才推进）。
    writer.submit_incremental([
        {'sku': SKU, 'note': '复活旧说明', 'note_version': 7}])
    writer.submit_incremental([
        {'sku': SKU, 'note': '同版次也不覆盖', 'note_version': 9}])
    assert snapshot(writer.database) == (40, 4, None, 9)


def test_older_batch_can_introduce_the_other_column_first_time(writer):
    writer.submit_full_file([
        {'sku': SKU, 'price': 50, 'price_version': 5}])
    assert snapshot(writer.database) == (50, 5, None, 0)

    # 迟到的整行批次：价格版 1 已陈旧，但说明是第一次出现（版 2）。
    writer.submit_rows([{
        'sku': SKU,
        'price': 10, 'price_version': 1,
        'note': '首现说明', 'note_version': 2,
    }])
    # 价格保留新版 50/v5，说明按自己的版次首写。
    assert snapshot(writer.database) == (50, 5, '首现说明', 2)


def test_whole_row_entry_advances_each_column_independently(writer):
    writer.submit_rows([{
        'sku': SKU,
        'price': 40, 'price_version': 4,
        'note': '满减', 'note_version': 8,
    }])
    assert snapshot(writer.database) == (40, 4, '满减', 8)

    # 合法的整行更正，两栏版次都更新。
    writer.submit_rows([{
        'sku': SKU,
        'price': 42, 'price_version': 7,
        'note': '新券', 'note_version': 10,
    }])
    assert snapshot(writer.database) == (42, 7, '新券', 10)

    # 说明是缓存旧版、价格是新版：只推进价格列。
    writer.submit_rows([{
        'sku': SKU,
        'price': 45, 'price_version': 11,
        'note': '满减', 'note_version': 8,
    }])
    assert snapshot(writer.database) == (45, 11, '新券', 10)


def test_constraint_failure_is_atomic_and_retransmission_converges(writer):
    writer.submit_full_file([
        {'sku': SKU, 'price': 20, 'price_version': 2}])
    writer.submit_incremental([
        {'sku': SKU, 'note': '促销', 'note_version': 3}])
    confirmed = (20, 2, '促销', 3)
    assert snapshot(writer.database) == confirmed

    bad_batch = [
        {'sku': SKU,
         'price': -1, 'price_version': 4,
         'note': '坏行', 'note_version': 5},
        {'sku': 2,
         'price': 7, 'price_version': 1,
         'note': '同批好行', 'note_version': 1},
    ]
    with pytest.raises(IntegrityError):
        writer.submit_rows(bad_batch)

    # 整批回滚：坏行与同批好行都没有落库，两个来源的已确认版次不变。
    assert snapshot(writer.database) == confirmed
    assert MarketDay.select().where(MarketDay.sku == 2).count() == 0

    # 重传修正后的已确认版本，实际查询与预期一致。
    writer.submit_rows([
        {'sku': SKU,
         'price': 25, 'price_version': 4,
         'note': '更正', 'note_version': 5},
        {'sku': 2,
         'price': 7, 'price_version': 1,
         'note': '同批好行', 'note_version': 1},
    ])
    assert snapshot(writer.database, SKU) == (25, 4, '更正', 5)
    assert snapshot(writer.database, 2) == (7, 1, '同批好行', 1)


def test_bulk_insert_still_emits_real_multirow_batch_sql(writer):
    rows = [
        {'sku': sku, 'price': sku * 10, 'price_version': 1}
        for sku in range(1, 4)
    ]
    with SQLRecorder(writer.database) as recorder:
        statement_count = writer.submit_full_file(rows)

    assert statement_count == 1
    assert len(recorder.calls) == 1
    sql, params = recorder.calls[0]
    # 一条语句带三行 VALUES（两组行间分隔），而不是逐条提交。
    assert sql.count('VALUES') == 1
    assert sql.count('), (') == 2
    # 每行 4 个入参：sku/price/price_version 加 Peewee 自动补的
    # note_version 默认值（不在冲突更新里，不影响说明列）。
    assert len(params) == 12
    # 冲突更新按列自带版次守卫，而不是整行最大版号。
    assert 'ON CONFLICT' in sql
    assert sql.count('CASE WHEN') == 2
    assert 'EXCLUDED."price_version" > "market_day"."price_version"' in sql
    assert 'EXCLUDED."note_version"' not in sql


def test_mixed_shapes_are_grouped_into_separate_batches(writer):
    with SQLRecorder(writer.database) as recorder:
        count = writer.submit_rows([
            {'sku': 1, 'price': 1, 'price_version': 1,
             'note': 'a', 'note_version': 1},
            {'sku': 2, 'price': 2, 'price_version': 1,
             'note': 'b', 'note_version': 1},
        ])
        assert count == 1
        count += writer.submit_incremental([
            {'sku': 1, 'note': 'c', 'note_version': 2},
            {'sku': 2, 'note': 'd', 'note_version': 2},
        ])
    assert count == 2
    sql_texts = [sql for sql, _ in recorder.calls]
    assert all(text.count('VALUES') == 1 for text in sql_texts)
    # 增量批次的 INSERT 列里没有价格“值”列（只可能有自动补默认值的
    # price_version 版次列），说明列在其中。
    incremental_head = sql_texts[1].split('VALUES')[0]
    assert '"price"' not in incremental_head
    assert '"note"' in incremental_head
    assert snapshot(writer.database, 1) == (1, 1, 'c', 2)


def test_batch_size_splits_multirow_statements(writer):
    rows = [
        {'sku': sku, 'price': sku, 'price_version': 1}
        for sku in range(1, 5)
    ]
    app = MarketDayWriter(writer.database, batch_size=2)
    with SQLRecorder(writer.database) as recorder:
        statement_count = app.submit_full_file(rows)
    assert statement_count == 2
    assert len(recorder.calls) == 2
    # 每批 2 行，每行 4 个入参（含自动补的 note_version 默认值）。
    assert all(sql.count('?') == 8 for sql, _ in recorder.calls)


def test_failure_in_a_later_batch_rolls_back_earlier_batches(tmp_path):
    database = SqliteDatabase(str(tmp_path / 'atomic.db'))
    app = MarketDayWriter(database, batch_size=1)
    app.create_table()
    app.submit_full_file([
        {'sku': SKU, 'price': 20, 'price_version': 2}])

    with pytest.raises(IntegrityError):
        # 两行拆成两批：第一批合法、第二批触发 CHECK。
        app.submit_rows([
            {'sku': 2, 'price': 9, 'price_version': 1,
             'note': 'ok', 'note_version': 1},
            {'sku': 3, 'price': -9, 'price_version': 1,
             'note': 'bad', 'note_version': 1},
        ])

    # 整个提交回滚，第一批的 sku=2 也不存在；原状态保持不变。
    assert MarketDay.select().count() == 1
    assert snapshot(database, SKU) == (20, 2, None, 0)


def test_missing_and_unknown_channels_are_rejected(writer):
    with pytest.raises(ValueError):
        writer.submit_full_file([{'price': 1, 'price_version': 1}])
    with pytest.raises(ValueError):
        writer.submit_incremental([{'sku': SKU}])
