"""Durable SQLite ledger for the night-shift workflow.

Everything a supervisor needs to audit after a restart lives here: editions,
subjob results, trigger runs, receipts, the published parent tables, the
current pointer per day and an append-only event log.

The store is deliberately independent of Huey's own storage.  Huey's result
store is read-once and would race between the scheduler and a manual re-run;
this ledger uses transactional compare-and-set so the parent table is
published exactly once no matter which trigger gets there first.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid

from typing import Any
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional

from nightshift.model import canonical_json
from nightshift.model import Edition
from nightshift.model import EditionSlot
from nightshift.model import ParentEdition
from nightshift.model import Publication
from nightshift.model import Subjob
from nightshift.model import TriggerRun


SCHEMA = """\
create table if not exists editions (
    edition_id text primary key,
    day text not null,
    area text not null,
    input_fingerprint text not null,
    records_json text,
    complete integer not null,
    note text not null default '',
    created_at text not null
);
create index if not exists editions_day_area
    on editions (day, area, created_at);

create table if not exists parent_editions (
    parent_edition_id text primary key,
    day text not null,
    label text not null,
    note text not null default '',
    slots_json text not null,
    created_at text not null
);
create index if not exists parent_editions_day
    on parent_editions (day, created_at);

create table if not exists trigger_runs (
    run_id text primary key,
    day text not null,
    parent_edition_id text not null,
    trigger text not null,
    status text not null,
    note text not null default '',
    created_at text not null,
    updated_at text not null
);
create index if not exists trigger_runs_day
    on trigger_runs (day, parent_edition_id, created_at);

create table if not exists subjobs (
    subjob_id text primary key,
    day text not null,
    area text not null,
    edition_id text not null,
    input_fingerprint text not null,
    status text not null,
    records_json text,
    sha256 text,
    record_count integer,
    complete integer not null,
    fetched_by_run text not null,
    fetched_at text not null,
    last_error text
);
create index if not exists subjobs_day_area
    on subjobs (day, area, fetched_at);

create table if not exists subjob_receipts (
    receipt_id text primary key,
    run_id text not null,
    area text not null,
    subjob_id text not null,
    kind text not null,
    reused integer not null,
    reader_called integer not null,
    detail_json text not null default '{}',
    created_at text not null
);
create index if not exists subjob_receipts_day
    on subjob_receipts (run_id, area);

create table if not exists publications (
    publication_id text primary key,
    day text not null,
    parent_edition_id text not null,
    fingerprint text not null,
    slots_json text not null,
    payload_json text not null,
    published_at text not null,
    published_by_run text not null,
    published_by_trigger text not null
);
create unique index if not exists publications_once
    on publications (day, parent_edition_id);

create table if not exists publish_receipts (
    receipt_id text primary key,
    run_id text not null,
    kind text not null,
    publication_id text,
    run_status text not null,
    missing_json text not null default '[]',
    detail_json text not null default '{}',
    created_at text not null
);
create index if not exists publish_receipts_day
    on publish_receipts (run_id, created_at);

create table if not exists day_current (
    day text primary key,
    publication_id text not null,
    updated_at text not null
);

create table if not exists workflow_events (
    event_id integer primary key autoincrement,
    occurred_at text not null,
    day text,
    run_id text,
    event_type text not null,
    payload_json text not null default '{}'
);
create index if not exists workflow_events_day
    on workflow_events (day, event_id);
"""


def _now() -> str:
    # Microsecond precision keeps audit ordering stable inside one second.
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime()) + (
        '.%06dZ' % (int(time.time() * 1000000) % 1000000))


def _new_id(prefix: str) -> str:
    return '%s-%s' % (prefix, uuid.uuid4().hex[:16])


class NightshiftStore(object):
    """Transactional store shared by the scheduler and manual triggers."""

    def __init__(self, path: str = ':memory:', timeout: float = 10.0):
        self.path = path
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.RLock()
        self._initialize()

    # -- connection handling -------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self.timeout,
                               isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if self.path != ':memory:':
            conn.execute('pragma journal_mode=wal')
            conn.execute('pragma synchronous=normal')
        else:
            conn.execute('pragma journal_mode=memory')
        conn.execute('pragma foreign_keys=on')
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            self._local.conn = None
            conn.close()

    def _initialize(self) -> None:
        with self._lock:
            conn = self.conn
            conn.executescript(SCHEMA)

    def _transaction(self):
        return _Transaction(self)

    # -- event log -----------------------------------------------------------

    def emit(self, event_type: str, day: Optional[str] = None,
             run_id: Optional[str] = None, **payload: Any) -> int:
        with self._transaction() as curs:
            return self._emit(curs, event_type, day, run_id, payload)

    def _emit(self, curs, event_type, day, run_id, payload) -> int:
        result = curs.execute(
            'insert into workflow_events '
            '(occurred_at, day, run_id, event_type, payload_json) '
            'values (?, ?, ?, ?, ?)',
            (_now(), day, run_id, event_type, canonical_json(payload)))
        return result.lastrowid

    # -- editions ------------------------------------------------------------

    def define_edition(self, edition_id: str, day: str, area: str,
                       input_fingerprint: str,
                       records: Optional[Iterable[Dict[str, Any]]],
                       complete: bool, note: str = '') -> Edition:
        records_list = None if records is None else [dict(r) for r in records]
        with self._transaction() as curs:
            curs.execute(
                'insert into editions (edition_id, day, area, '
                'input_fingerprint, records_json, complete, note, created_at) '
                'values (?, ?, ?, ?, ?, ?, ?, ?) '
                'on conflict (edition_id) do update set '
                'day=excluded.day, area=excluded.area, '
                'input_fingerprint=excluded.input_fingerprint, '
                'records_json=excluded.records_json, '
                'complete=excluded.complete, note=excluded.note, '
                'created_at=excluded.created_at',
                (edition_id, day, area, input_fingerprint,
                 None if records_list is None else canonical_json(records_list),
                 int(bool(complete)), note, _now()))
            edition = self._edition_row(curs.execute(
                'select * from editions where edition_id = ?',
                (edition_id,)).fetchone())
            self._emit(curs, 'edition_defined', day, None, {
                'edition_id': edition_id, 'area': area,
                'input_fingerprint': input_fingerprint,
                'complete': complete, 'readable': edition.readable,
                'record_count': len(edition.records or ()),
            })
        return edition

    def get_edition(self, edition_id: str) -> Optional[Edition]:
        row = self.conn.execute(
            'select * from editions where edition_id = ?',
            (edition_id,)).fetchone()
        return None if row is None else self._edition_row(row)

    def editions_for(self, day: str, area: Optional[str] = None
                     ) -> List[Edition]:
        sql = 'select * from editions where day = ?'
        params = [day]
        if area is not None:
            sql += ' and area = ?'
            params.append(area)
        sql += ' order by created_at, edition_id'
        return [self._edition_row(row) for row in
                self.conn.execute(sql, params)]

    @staticmethod
    def _edition_row(row) -> Edition:
        records = None
        if row['records_json'] is not None:
            records = json.loads(row['records_json'])
        return Edition(
            edition_id=row['edition_id'],
            day=row['day'],
            area=row['area'],
            input_fingerprint=row['input_fingerprint'],
            records=records,
            complete=bool(row['complete']),
            note=row['note'],
            created_at=row['created_at'])

    # -- parent editions -----------------------------------------------------

    def define_parent_edition(
            self, parent_edition_id: str, day: str, label: str,
            slots: Iterable[EditionSlot], note: str = '') -> ParentEdition:
        slot_map = {slot.area: slot for slot in slots}
        with self._transaction() as curs:
            curs.execute(
                'insert into parent_editions (parent_edition_id, day, label, '
                'note, slots_json, created_at) values (?, ?, ?, ?, ?, ?) '
                'on conflict (parent_edition_id) do update set '
                'day=excluded.day, label=excluded.label, note=excluded.note, '
                'slots_json=excluded.slots_json, '
                'created_at=excluded.created_at',
                (parent_edition_id, day, label, note,
                 canonical_json({area: slot.to_dict()
                                 for area, slot in sorted(slot_map.items())}),
                 _now()))
            parent = self._parent_row(curs.execute(
                'select * from parent_editions where parent_edition_id = ?',
                (parent_edition_id,)).fetchone())
            self._emit(curs, 'parent_edition_defined', day, None, {
                'parent_edition_id': parent_edition_id,
                'label': label,
                'slots': [slot.to_dict() for slot in parent.slots.values()],
            })
        return parent

    def get_parent_edition(self, parent_edition_id: str
                           ) -> Optional[ParentEdition]:
        row = self.conn.execute(
            'select * from parent_editions where parent_edition_id = ?',
            (parent_edition_id,)).fetchone()
        return None if row is None else self._parent_row(row)

    def _parent_row(self, row) -> ParentEdition:
        raw = json.loads(row['slots_json'])
        slots = {area: EditionSlot(**info) for area, info in raw.items()}
        return ParentEdition(
            parent_edition_id=row['parent_edition_id'],
            day=row['day'],
            label=row['label'],
            note=row['note'],
            slots=slots,
            created_at=row['created_at'])

    # -- trigger runs --------------------------------------------------------

    def start_run(self, day: str, parent_edition_id: str, trigger: str,
                  run_id: Optional[str] = None,
                  note: str = '') -> TriggerRun:
        run_id = run_id or _new_id('RUN')
        now = _now()
        with self._transaction() as curs:
            existing = curs.execute(
                'select * from trigger_runs where run_id = ?',
                (run_id,)).fetchone()
            if existing is not None:
                raise ValueError('run id %r is already in use' % run_id)
            curs.execute(
                'insert into trigger_runs (run_id, day, '
                'parent_edition_id, trigger, status, note, created_at, '
                'updated_at) values (?, ?, ?, ?, ?, ?, ?, ?)',
                (run_id, day, parent_edition_id, trigger, 'started', note,
                 now, now))
            self._emit(curs, 'run_started', day, run_id, {
                'parent_edition_id': parent_edition_id,
                'trigger': trigger,
            })
            row = curs.execute(
                'select * from trigger_runs where run_id = ?',
                (run_id,)).fetchone()
        return self._run_row(row)

    def set_run_status(self, run_id: str, status: str, note: str = ''
                       ) -> TriggerRun:
        with self._transaction() as curs:
            curs.execute(
                'update trigger_runs set status = ?, note = ?, '
                'updated_at = ? where run_id = ?',
                (status, note, _now(), run_id))
            row = curs.execute('select * from trigger_runs where run_id = ?',
                               (run_id,)).fetchone()
            if row is None:
                raise KeyError('unknown run %r' % run_id)
            self._emit(curs, 'run_status', row['day'], run_id, {
                'status': status, 'note': note,
            })
        return self._run_row(row)

    def get_run(self, run_id: str) -> Optional[TriggerRun]:
        row = self.conn.execute(
            'select * from trigger_runs where run_id = ?',
            (run_id,)).fetchone()
        return None if row is None else self._run_row(row)

    def runs_for(self, day: str, parent_edition_id: Optional[str] = None
                 ) -> List[TriggerRun]:
        sql = 'select * from trigger_runs where day = ?'
        params = [day]
        if parent_edition_id is not None:
            sql += ' and parent_edition_id = ?'
            params.append(parent_edition_id)
        sql += ' order by created_at, run_id'
        return [self._run_row(row) for row in
                self.conn.execute(sql, params)]

    @staticmethod
    def _run_row(row) -> TriggerRun:
        return TriggerRun(
            run_id=row['run_id'],
            day=row['day'],
            parent_edition_id=row['parent_edition_id'],
            trigger=row['trigger'],
            status=row['status'],
            note=row['note'],
            created_at=row['created_at'],
            updated_at=row['updated_at'])

    # -- subjobs -------------------------------------------------------------

    def find_verified_subjob(self, day: str, area: str, edition_id: str,
                             input_fingerprint: str) -> Optional[Subjob]:
        """A reusable subjob must match the exact edition and input."""
        row = self.conn.execute(
            'select * from subjobs where day = ? and area = ? and '
            'edition_id = ? and input_fingerprint = ? and status = ? '
            'and complete = 1 and sha256 is not null '
            'order by fetched_at desc limit 1',
            (day, area, edition_id, input_fingerprint, 'verified')).fetchone()
        return None if row is None else self._subjob_row(row)

    def create_subjob(self, day: str, area: str, edition_id: str,
                      input_fingerprint: str, status: str,
                      records: Optional[Iterable[Dict[str, Any]]],
                      sha256: Optional[str], record_count: Optional[int],
                      complete: bool, fetched_by_run: str,
                      last_error: Optional[str] = None) -> Subjob:
        subjob_id = _new_id('SUB')
        fetched_at = _now()
        records_list = None if records is None else [dict(r) for r in records]
        with self._transaction() as curs:
            curs.execute(
                'insert into subjobs (subjob_id, day, area, edition_id, '
                'input_fingerprint, status, records_json, sha256, '
                'record_count, complete, fetched_by_run, fetched_at, '
                'last_error) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (subjob_id, day, area, edition_id, input_fingerprint, status,
                 None if records_list is None else canonical_json(records_list),
                 sha256, record_count, int(bool(complete)), fetched_by_run,
                 fetched_at, last_error))
            self._emit(curs, 'subjob_fetched', day, fetched_by_run, {
                'subjob_id': subjob_id, 'area': area,
                'edition_id': edition_id, 'status': status,
                'record_count': record_count, 'complete': complete,
            })
            row = curs.execute('select * from subjobs where subjob_id = ?',
                               (subjob_id,)).fetchone()
        return self._subjob_row(row)

    def get_subjob(self, subjob_id: str) -> Optional[Subjob]:
        row = self.conn.execute(
            'select * from subjobs where subjob_id = ?',
            (subjob_id,)).fetchone()
        return None if row is None else self._subjob_row(row)

    def subjobs_for(self, day: str) -> List[Subjob]:
        return [self._subjob_row(row) for row in self.conn.execute(
            'select * from subjobs where day = ? order by fetched_at, '
            'subjob_id', (day,))]

    @staticmethod
    def _subjob_row(row) -> Subjob:
        records = None
        if row['records_json'] is not None:
            records = json.loads(row['records_json'])
        return Subjob(
            subjob_id=row['subjob_id'],
            day=row['day'],
            area=row['area'],
            edition_id=row['edition_id'],
            input_fingerprint=row['input_fingerprint'],
            status=row['status'],
            records=records,
            sha256=row['sha256'],
            record_count=row['record_count'],
            complete=bool(row['complete']),
            fetched_by_run=row['fetched_by_run'],
            fetched_at=row['fetched_at'],
            last_error=row['last_error'])

    # -- receipts ------------------------------------------------------------

    def record_subjob_receipt(self, run_id: str, area: str, subjob: Subjob,
                              kind: str, reused: bool, reader_called: bool,
                              detail: Optional[Dict[str, Any]] = None
                              ) -> str:
        receipt_id = _new_id('RCP-SUB')
        with self._transaction() as curs:
            curs.execute(
                'insert into subjob_receipts (receipt_id, run_id, area, '
                'subjob_id, kind, reused, reader_called, detail_json, '
                'created_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (receipt_id, run_id, area, subjob.subjob_id, kind,
                 int(bool(reused)), int(bool(reader_called)),
                 canonical_json(detail or {}), _now()))
            self._emit(curs, 'subjob_receipt', subjob.day, run_id, {
                'receipt_id': receipt_id, 'area': area, 'kind': kind,
                'reused': reused, 'reader_called': reader_called,
                'subjob_id': subjob.subjob_id,
            })
        return receipt_id

    def subjob_receipts_for(self, run_id: Optional[str] = None,
                            day: Optional[str] = None
                            ) -> List[Dict[str, Any]]:
        if run_id is not None:
            rows = self.conn.execute(
                'select r.*, s.day from subjob_receipts r '
                'join subjobs s on s.subjob_id = r.subjob_id '
                'where r.run_id = ? order by r.created_at, r.receipt_id',
                (run_id,)).fetchall()
        else:
            rows = self.conn.execute(
                'select r.*, s.day from subjob_receipts r '
                'join subjobs s on s.subjob_id = r.subjob_id '
                'where s.day = ? order by r.created_at, r.receipt_id',
                (day,)).fetchall()
        out = []
        for row in rows:
            subjob = self.get_subjob(row['subjob_id'])
            out.append({
                'receipt_id': row['receipt_id'],
                'run_id': row['run_id'],
                'area': row['area'],
                'kind': row['kind'],
                'reused': bool(row['reused']),
                'reader_called': bool(row['reader_called']),
                'subjob': subjob.to_dict() if subjob else None,
                'detail': json.loads(row['detail_json']),
                'created_at': row['created_at'],
            })
        return out

    def record_publish_receipt(self, run_id: str, kind: str,
                               publication: Optional[Publication],
                               run_status: str,
                               missing_areas: Iterable[str] = (),
                               detail: Optional[Dict[str, Any]] = None) -> str:
        receipt_id = _new_id('RCP-PUB')
        with self._transaction() as curs:
            curs.execute(
                'insert into publish_receipts (receipt_id, run_id, kind, '
                'publication_id, run_status, missing_json, detail_json, '
                'created_at) values (?, ?, ?, ?, ?, ?, ?, ?)',
                (receipt_id, run_id, kind,
                 publication.publication_id if publication else None,
                 run_status, canonical_json(list(missing_areas)),
                 canonical_json(detail or {}), _now()))
            self._emit(curs, 'publish_receipt', None, run_id, {
                'receipt_id': receipt_id, 'kind': kind,
                'publication_id': publication.publication_id
                    if publication else None,
                'run_status': run_status,
            })
        return receipt_id

    def publish_receipts_for(self, run_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            'select * from publish_receipts where run_id = ? '
            'order by created_at, receipt_id', (run_id,)).fetchall()
        out = []
        for row in rows:
            publication = None
            if row['publication_id']:
                publication = self.get_publication(row['publication_id'])
            out.append({
                'receipt_id': row['receipt_id'],
                'run_id': row['run_id'],
                'kind': row['kind'],
                'run_status': row['run_status'],
                'missing_areas': json.loads(row['missing_json']),
                'detail': json.loads(row['detail_json']),
                'publication': publication.to_dict() if publication else None,
                'created_at': row['created_at'],
            })
        return out

    # -- publication ---------------------------------------------------------

    def get_publication(self, publication_id: str) -> Optional[Publication]:
        row = self.conn.execute(
            'select * from publications where publication_id = ?',
            (publication_id,)).fetchone()
        return None if row is None else self._publication_row(row)

    def current_publication(self, day: str,
                            parent_edition_id: Optional[str] = None
                            ) -> Optional[Publication]:
        if parent_edition_id is None:
            row = self.conn.execute(
                'select p.* from publications p join day_current c '
                'on c.publication_id = p.publication_id where c.day = ?',
                (day,)).fetchone()
        else:
            row = self.conn.execute(
                'select * from publications where day = ? and '
                'parent_edition_id = ?',
                (day, parent_edition_id)).fetchone()
        return None if row is None else self._publication_row(row)

    def publication_for(self, day: str, parent_edition_id: str
                        ) -> Optional[Publication]:
        row = self.conn.execute(
            'select * from publications where day = ? and '
            'parent_edition_id = ?', (day, parent_edition_id)).fetchone()
        return None if row is None else self._publication_row(row)

    def commit_publication(self, day: str, parent_edition_id: str,
                           fingerprint: str,
                           slots: Dict[str, Dict[str, Any]],
                           payload: Dict[str, Any], run_id: str,
                           trigger: str) -> Optional[Publication]:
        """Atomically publish the parent table for ``day``.

        Returns the publication if this call won the race, or ``None`` when a
        different trigger already published a table for the day.  The unique
        index on ``publications(day)`` makes this a single-writer operation.
        """
        publication_id = _new_id('PUB')
        published_at = _now()
        try:
            with self._transaction() as curs:
                curs.execute(
                    'insert into publications (publication_id, day, '
                    'parent_edition_id, fingerprint, slots_json, payload_json, '
                    'published_at, published_by_run, published_by_trigger) '
                    'values (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (publication_id, day, parent_edition_id, fingerprint,
                     canonical_json(slots), canonical_json(payload),
                     published_at, run_id, trigger))
                curs.execute(
                    'insert into day_current (day, publication_id, updated_at) '
                    'values (?, ?, ?) on conflict (day) do update set '
                    'publication_id=excluded.publication_id, '
                    'updated_at=excluded.updated_at',
                    (day, publication_id, published_at))
                self._emit(curs, 'publication_committed', day, run_id, {
                    'publication_id': publication_id,
                    'parent_edition_id': parent_edition_id,
                    'fingerprint': fingerprint,
                    'trigger': trigger,
                })
        except sqlite3.IntegrityError:
            return None
        return self.get_publication(publication_id)

    @staticmethod
    def _publication_row(row) -> Publication:
        return Publication(
            publication_id=row['publication_id'],
            day=row['day'],
            parent_edition_id=row['parent_edition_id'],
            fingerprint=row['fingerprint'],
            slots=json.loads(row['slots_json']),
            payload=json.loads(row['payload_json']),
            published_at=row['published_at'],
            published_by_run=row['published_by_run'],
            published_by_trigger=row['published_by_trigger'])

    # -- audit ---------------------------------------------------------------

    def events(self, day: Optional[str] = None) -> List[Dict[str, Any]]:
        if day is None:
            rows = self.conn.execute(
                'select * from workflow_events order by event_id').fetchall()
        else:
            rows = self.conn.execute(
                'select * from workflow_events where day = ? '
                'order by event_id', (day,)).fetchall()
        return [{
            'event_id': row['event_id'],
            'occurred_at': row['occurred_at'],
            'day': row['day'],
            'run_id': row['run_id'],
            'event_type': row['event_type'],
            'payload': json.loads(row['payload_json']),
        } for row in rows]


class _Transaction(object):
    def __init__(self, store: NightshiftStore):
        self.store = store
        self.conn = None

    def __enter__(self):
        self.conn = self.store.conn
        self.conn.execute('begin immediate')
        return self.conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.conn.execute('commit')
        else:
            self.conn.execute('rollback')
        return False
