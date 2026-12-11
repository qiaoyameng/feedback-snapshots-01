"""工单 SQLite 存储层。

设计要点：
- 业务身份是 ``(intake_no, workshop)``，同号跨车间是两张不同的工单。
- "是否做过"全部由 SQL 的 status 过滤完成，不再把全表读进 Python 再辨认。
- 领取/入仓/零结果/坏行都是状态机迁移，迁移条件写在 WHERE 里，
  中断恢复时重复调用不会产生重复入仓或重复派单。
"""

from contextlib import contextmanager
import json
import sqlite3


STATUS_NEW = 'new'
STATUS_CLAIMED = 'claimed'
STATUS_STORED = 'stored'
STATUS_COMPLETE_ZERO = 'complete_zero'
STATUS_BAD = 'bad'

PENDING_STATUSES = (STATUS_NEW, STATUS_CLAIMED)
TERMINAL_STATUSES = (STATUS_STORED, STATUS_COMPLETE_ZERO, STATUS_BAD)

DEFAULT_BATCH_SIZE = 200


class WorkOrderStore(object):
    def __init__(self, path):
        self.path = path
        self._conn = sqlite3.connect(
            path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('pragma journal_mode=wal')
        self._conn.execute('pragma foreign_keys=on')
        self.query_log = []
        self._initialize_schema()

    def close(self):
        self._conn.close()

    @contextmanager
    def _transaction(self):
        try:
            self._conn.execute('begin immediate')
            yield self._conn
        except Exception:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def _log(self, op, rowcount, params=None):
        self.query_log.append({'op': op, 'rows': rowcount,
                               'params': params or []})

    def _initialize_schema(self):
        with self._transaction() as conn:
            conn.execute(
                'create table if not exists work_orders ('
                'id integer primary key autoincrement, '
                'intake_no text not null, '
                'workshop text not null, '
                'priority integer not null, '
                'status text not null, '
                'detail text not null default \'\', '
                'note text not null default \'\', '
                'updated_at text not null default (datetime(\'now\')), '
                'unique(intake_no, workshop))')
            conn.execute(
                'create index if not exists idx_work_orders_pick '
                'on work_orders (status, priority desc, intake_no asc, '
                'workshop asc)')
            conn.execute(
                'create table if not exists bad_rows ('
                'id integer primary key autoincrement, '
                'intake_no text, workshop text, priority text, '
                'payload text not null, reason text not null, '
                'source text not null default \'\', '
                'resolved integer not null default 0, '
                'received_at text not null default (datetime(\'now\')))')
            conn.execute(
                'create table if not exists history_facts ('
                'intake_no text not null, workshop text not null, '
                'raw_status text not null, '
                'mapped_status text not null, '
                'detail text not null default \'\', '
                'source text not null default \'legacy_report\', '
                'recorded_at text not null default (datetime(\'now\')), '
                'primary key (intake_no, workshop)) without rowid')

    # ------------------------------------------------------------------
    # 导入
    # ------------------------------------------------------------------
    def import_rows(self, rows, source=''):
        """批量导入工单。

        结构完整的行按身份 UPSERT，已存在的身份不会被重新激活；
        坏行（缺受理号/车间、priority 非整数）进 ``bad_rows`` 留证。
        返回 ``(新增, 已存在忽略, 坏行)`` 计数。
        """
        inserted = ignored = bad = 0
        good_rows = []
        bad_payloads = []
        for raw in rows:
            parsed = self._parse_row(raw)
            if parsed is None:
                bad_payloads.append(
                    (raw, '字段不完整或 priority 非法', source))
                bad += 1
                continue
            good_rows.append(parsed)

        with self._transaction() as conn:
            for intake_no, workshop, priority, detail in good_rows:
                cursor = conn.execute(
                    'insert or ignore into work_orders '
                    '(intake_no, workshop, priority, status, detail) '
                    'values (?, ?, ?, ?, ?)',
                    (intake_no, workshop, priority, STATUS_NEW, detail))
                if cursor.rowcount == 1:
                    inserted += 1
                else:
                    ignored += 1
            for raw, reason, src in bad_payloads:
                self._insert_bad_row(conn, raw, reason, src)
        self._log('import_rows', inserted + ignored + bad,
                  [inserted, ignored, bad])
        return inserted, ignored, bad

    @staticmethod
    def _parse_row(raw):
        if isinstance(raw, dict):
            intake_no = raw.get('intake_no')
            workshop = raw.get('workshop')
            priority = raw.get('priority', 0)
            detail = raw.get('detail', '') or ''
        else:
            try:
                intake_no, workshop, priority = raw[0], raw[1], raw[2]
            except (IndexError, TypeError):
                return None
            detail = raw[3] if len(raw) > 3 and raw[3] is not None else ''
        if intake_no is None or workshop is None:
            return None
        intake_no = str(intake_no).strip()
        workshop = str(workshop).strip()
        if not intake_no or not workshop:
            return None
        try:
            priority = int(priority)
        except (TypeError, ValueError):
            return None
        return intake_no, workshop, priority, str(detail)

    def _record_bad_row(self, raw, reason, source=''):
        with self._transaction() as conn:
            self._insert_bad_row(conn, raw, reason, source)

    @staticmethod
    def _insert_bad_row(conn, raw, reason, source):
        if isinstance(raw, dict):
            intake_no = raw.get('intake_no')
            workshop = raw.get('workshop')
            priority = raw.get('priority')
        else:
            intake_no = raw[0] if len(raw) > 0 else None
            workshop = raw[1] if len(raw) > 1 else None
            priority = raw[2] if len(raw) > 2 else None
        payload = json.dumps(raw, ensure_ascii=False, default=str)
        conn.execute(
            'insert into bad_rows (intake_no, workshop, priority, '
            'payload, reason, source) values (?, ?, ?, ?, ?, ?)',
            (None if intake_no is None else str(intake_no),
             None if workshop is None else str(workshop),
             None if priority is None else str(priority),
             payload, reason, source))

    def list_bad_rows(self, include_resolved=False):
        sql = 'select * from bad_rows'
        if not include_resolved:
            sql += ' where resolved = 0'
        sql += ' order by id'
        rows = self._conn.execute(sql).fetchall()
        self._log('list_bad_rows', len(rows))
        return [dict(row) for row in rows]

    def mark_bad(self, intake_no, workshop, reason, source='manual'):
        """把已入库的工单判为坏行，原行保留为 bad 并另存补核凭据。"""
        with self._transaction() as conn:
            row = conn.execute(
                'select intake_no, workshop, priority, detail, status '
                'from work_orders where intake_no = ? and workshop = ?',
                (intake_no, workshop)).fetchone()
            if row is None:
                return False
            conn.execute(
                'update work_orders set status = ?, note = ?, '
                'updated_at = datetime(\'now\') '
                'where intake_no = ? and workshop = ?',
                (STATUS_BAD, reason, intake_no, workshop))
            conn.execute(
                'insert into bad_rows (intake_no, workshop, priority, '
                'payload, reason, source) values (?, ?, ?, ?, ?, ?)',
                (intake_no, workshop, str(row['priority']),
                 json.dumps(dict(row), ensure_ascii=False), reason, source))
        self._log('mark_bad', 1, [intake_no, workshop])
        return True

    def requeue_bad(self, intake_no, workshop, bad_row_id=None):
        """补核通过后把坏行重新放回待处理，并把凭据标记为已处理。"""
        with self._transaction() as conn:
            cursor = conn.execute(
                'update work_orders set status = ?, note = \'\', '
                'updated_at = datetime(\'now\') '
                'where intake_no = ? and workshop = ? and status = ?',
                (STATUS_NEW, intake_no, workshop, STATUS_BAD))
            if cursor.rowcount != 1:
                return False
            if bad_row_id is None:
                conn.execute(
                    'update bad_rows set resolved = 1 '
                    'where intake_no = ? and workshop = ? and resolved = 0',
                    (intake_no, workshop))
            else:
                conn.execute(
                    'update bad_rows set resolved = 1 where id = ?',
                    (bad_row_id,))
        self._log('requeue_bad', 1, [intake_no, workshop])
        return True

    # ------------------------------------------------------------------
    # 夜间分拣：只把真正待处理的身份交给 Python
    # ------------------------------------------------------------------
    def claim_next_batch(self, batch_size=DEFAULT_BATCH_SIZE):
        """一个事务内选出并领取下一批候选。

        只扫描 new/claimed 状态（走 status 索引），20 万历史终态行不会
        进入结果；返回给 Python 的行数恒 ``<= batch_size``。
        排序即正式派发顺序：priority 降序、受理号升序（纯数字按数值，
        其余按文本）、车间升序。
        """
        with self._transaction() as conn:
            rows = conn.execute(
                'select intake_no, workshop, priority from work_orders '
                'where status in (?, ?) '
                'order by priority desc, '
                'case when intake_no glob \'[0-9]*\' '
                'and intake_no not glob \'*[^0-9]*\' '
                'then cast(intake_no as integer) end, '
                'intake_no asc, workshop asc '
                'limit ?',
                (STATUS_NEW, STATUS_CLAIMED, batch_size)).fetchall()
            candidates = [tuple(row) for row in rows]
            for intake_no, workshop, _ in candidates:
                conn.execute(
                    'update work_orders set status = ?, '
                    'updated_at = datetime(\'now\') '
                    'where intake_no = ? and workshop = ? '
                    'and status in (?, ?)',
                    (STATUS_CLAIMED, intake_no, workshop,
                     STATUS_NEW, STATUS_CLAIMED))
        self._log('claim_next_batch', len(candidates),
                  ['batch_size=%s' % batch_size])
        return candidates

    def confirm_stored(self, intake_no, workshop):
        """正式入仓确认。仅 claimed 可迁移，重复确认返回 False。"""
        with self._transaction() as conn:
            cursor = conn.execute(
                'update work_orders set status = ?, '
                'updated_at = datetime(\'now\') '
                'where intake_no = ? and workshop = ? and status = ?',
                (STATUS_STORED, intake_no, workshop, STATUS_CLAIMED))
            changed = cursor.rowcount == 1
        self._log('confirm_stored', 1 if changed else 0,
                  [intake_no, workshop])
        return changed

    def mark_zero(self, identities):
        """完整查过且结果为零的身份组：标记终态，不再派空任务。"""
        identities = list(identities)
        changed = 0
        with self._transaction() as conn:
            for intake_no, workshop in identities:
                cursor = conn.execute(
                    'update work_orders set status = ?, '
                    'updated_at = datetime(\'now\') '
                    'where intake_no = ? and workshop = ? '
                    'and status in (?, ?)',
                    (STATUS_COMPLETE_ZERO, intake_no, workshop,
                     STATUS_NEW, STATUS_CLAIMED))
                changed += cursor.rowcount
        self._log('mark_zero', changed, [len(identities)])
        return changed

    # ------------------------------------------------------------------
    # 历史事实（旧格式三列报表）
    # ------------------------------------------------------------------
    def record_history_fact(self, intake_no, workshop, raw_status,
                            mapped_status, detail='', source='legacy_report'):
        with self._transaction() as conn:
            conn.execute(
                'insert or replace into history_facts '
                '(intake_no, workshop, raw_status, mapped_status, detail, '
                'source) values (?, ?, ?, ?, ?, ?)',
                (intake_no, workshop, raw_status, mapped_status,
                 detail, source))
            if mapped_status == STATUS_STORED:
                conn.execute(
                    'update work_orders set status = ?, '
                    'updated_at = datetime(\'now\') '
                    'where intake_no = ? and workshop = ? and status in (?, ?)',
                    (STATUS_STORED, intake_no, workshop,
                     STATUS_NEW, STATUS_CLAIMED))
        self._log('record_history_fact', 1, [intake_no, workshop])

    def read_history_facts(self):
        rows = self._conn.execute(
            'select intake_no, workshop, raw_status, mapped_status, detail, '
            'source from history_facts order by intake_no, workshop').fetchall()
        self._log('read_history_facts', len(rows))
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 核对
    # ------------------------------------------------------------------
    def status_counts(self):
        rows = self._conn.execute(
            'select status, count(*) as n from work_orders '
            'group by status').fetchall()
        counts = {row['status']: row['n'] for row in rows}
        self._log('status_counts', sum(counts.values()))
        return counts

    def total_count(self):
        n = self._conn.execute(
            'select count(*) from work_orders').fetchone()[0]
        self._log('total_count', n)
        return n

    def get_status(self, intake_no, workshop):
        row = self._conn.execute(
            'select status from work_orders where intake_no = ? '
            'and workshop = ?', (intake_no, workshop)).fetchone()
        return None if row is None else row['status']
