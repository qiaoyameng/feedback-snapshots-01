"""
Monthly plan 7: regional result inbox and Huey-backed verification.

The operations story behind this module:

* "Plan 7" is a monthly plan that runs on the 7th.  Every run fetches
  records for regions (north / south) under a concrete scope edition.
* Each regional fetch is a real Huey task.  Its result is stored by Huey
  under a deterministic task id derived from the *full* task parameters
  ``(plan, month, region, scope)`` -- never from the plan name alone.
  The legacy system keeps calling every edition "plan 7", so a name-only
  duty page cannot tell an old scope from the expanded new scope.
* The inbox (the "receipt entry") records arrivals and verifies them by
  reading the actual Huey result at the parameter-derived task id.  A
  legal empty result for the old north scope stays queryable, but it can
  never prove that the expanded north scope is also empty: the two scopes
  have different task ids and different Huey results.
* The south scope and its inputs did not change, so its Huey result is
  reused for the new edition instead of calling the south task again.
* A current published version exists only after every slot of the current
  monthly edition is verified against Huey -- in the story, after the
  expanded north scope confirms its two records.
* ``resume`` models a handover landing between "new north result is
  readable" and "formal publication is not yet confirmed".  It only
  completes the unfinished publication: verified region results are
  reused, unchanged regions are not re-invoked, and other months (last
  month's nine north records) can never be folded into the publication.

The module depends only on the Huey package and the Python standard
library.  Use ``MemoryHuey(immediate=True)`` for tests (tasks execute
through the real Huey execution path and the result is really stored)
and ``SqliteHuey(immediate=True, immediate_use_memory=False,
filename=...)`` for a durable, cross-process inbox.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from huey.api import Huey
from huey.api import MemoryHuey
from huey.api import SqliteHuey
from huey.constants import EmptyData


PLAN_NUMBER = 7
PLAN_NAME = '7'

NORTH = 'north'
SOUTH = 'south'

SCOPE_ORIGINAL = 'original'
SCOPE_EXPANDED = 'expanded'
SCOPE_STANDARD = 'standard'

KIND_INITIAL = 'initial'
KIND_LATE = 'late'
KIND_CORRECTION = 'correction'

STATUS_MISSING = 'missing'
STATUS_READY = 'ready'
STATUS_VERIFIED = 'verified'
STATUS_MISMATCH = 'mismatch'
STATUS_PUBLISHED = 'published'
STATUS_EMPTY = 'verified_empty'
STATUS_UNPUBLISHED = 'ready_unpublished'

_MONTH_RE = None


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), default=str)


def fingerprint_records(records: Iterable[Dict[str, Any]]) -> str:
    """Stable sha256 fingerprint of a regional result payload."""
    return hashlib.sha256(
        canonical_json(list(records)).encode('utf-8')).hexdigest()


def validate_month(month: str) -> str:
    try:
        parsed = _dt.datetime.strptime(month, '%Y-%m')
    except (TypeError, ValueError) as exc:
        raise ValueError('month must be "YYYY-MM", got %r' % (month,)) from exc
    if parsed.strftime('%Y-%m') != month:
        raise ValueError('month must be "YYYY-MM", got %r' % (month,))
    return month


@dataclasses.dataclass(frozen=True)
class RegionRef:
    """The full real task parameters identifying one regional run."""

    month: str
    region: str
    scope: str
    plan: int = PLAN_NUMBER

    def __post_init__(self) -> None:
        validate_month(self.month)
        if not self.region:
            raise ValueError('region is required')
        if not self.scope:
            raise ValueError('scope is required')

    @property
    def task_id(self) -> str:
        return region_task_id(self.month, self.region, self.scope, self.plan)

    @property
    def identity(self) -> Tuple[int, str, str, str]:
        return (self.plan, self.month, self.region, self.scope)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


def region_task_id(month: str, region: str, scope: str,
                   plan: int = PLAN_NUMBER) -> str:
    """Deterministic Huey task id for the real plan/month/region/scope params."""
    return 'plan7:%s:%s:%s:%s' % (plan, validate_month(month), region, scope)


def parse_region_task_id(task_id: str) -> RegionRef:
    parts = task_id.split(':')
    if len(parts) != 5 or parts[0] != 'plan7':
        raise ValueError('not a plan-7 task id: %r' % (task_id,))
    return RegionRef(month=parts[2], region=parts[3], scope=parts[4],
                    plan=int(parts[1]))


class RecordSource:
    """Source of regional records.  Implementors fetch with real parameters."""

    def fetch(self, ref: RegionRef) -> List[Dict[str, Any]]:
        raise NotImplementedError


class DictRecordSource(RecordSource):
    """In-memory parameter-keyed source used by tests and the story demo."""

    def __init__(self, data: Optional[Dict[RegionRef, List[Dict[str, Any]]]] = None):
        self._data: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for ref, records in (data or {}).items():
            self.add(ref.month, ref.region, ref.scope, records)

    def add(self, month: str, region: str, scope: str,
            records: List[Dict[str, Any]]) -> 'DictRecordSource':
        key = (validate_month(month), region, scope)
        self._data[key] = [dict(row) for row in records]
        return self

    def fetch(self, ref: RegionRef) -> List[Dict[str, Any]]:
        key = (ref.month, ref.region, ref.scope)
        if key not in self._data:
            return []
        return [dict(row) for row in self._data[key]]


class CountingRecordSource(RecordSource):
    """Wrap a source and count actual fetches per parameter identity."""

    def __init__(self, inner: RecordSource):
        self.inner = inner
        self.calls: Dict[Tuple[int, str, str, str], int] = {}
        self.total_calls = 0
        self._lock = threading.Lock()

    def fetch(self, ref: RegionRef) -> List[Dict[str, Any]]:
        with self._lock:
            self.calls[ref.identity] = self.calls.get(ref.identity, 0) + 1
            self.total_calls += 1
        return self.inner.fetch(ref)

    def call_count(self, month: str, region: str, scope: str,
                   plan: int = PLAN_NUMBER) -> int:
        return self.calls.get((plan, month, region, scope), 0)

    def reset(self) -> None:
        with self._lock:
            self.calls.clear()
            self.total_calls = 0


def story_record_source() -> CountingRecordSource:
    """The exact narrative fixture: last month north 9; this month old north 0;
    south unchanged; expanded north confirms 2."""
    source = DictRecordSource()

    source.add('2026-11', NORTH, SCOPE_ORIGINAL, [
        {'record_id': 'N11-%02d' % i, 'month': '2026-11',
         'region': NORTH, 'scope': SCOPE_ORIGINAL, 'line': i, 'quantity': 1}
        for i in range(1, 10)
    ])

    # The original north scope for the current month is a legitimate empty run.
    source.add('2026-12', NORTH, SCOPE_ORIGINAL, [])

    # South scope and inputs are unchanged; its result stays reusable.
    source.add('2026-12', SOUTH, SCOPE_STANDARD, [
        {'record_id': 'S12-%02d' % i, 'month': '2026-12',
         'region': SOUTH, 'scope': SCOPE_STANDARD, 'line': i, 'quantity': 2}
        for i in range(1, 6)
    ])

    # Operations expanded only this month's north scope; the new scope confirms 2.
    source.add('2026-12', NORTH, SCOPE_EXPANDED, [
        {'record_id': 'N12E-01', 'month': '2026-12',
         'region': NORTH, 'scope': SCOPE_EXPANDED, 'line': 1, 'quantity': 1},
        {'record_id': 'N12E-02', 'month': '2026-12',
         'region': NORTH, 'scope': SCOPE_EXPANDED, 'line': 2, 'quantity': 1},
    ])

    return CountingRecordSource(source)


@dataclasses.dataclass
class Observation:
    """What the real Huey result store holds for one parameter identity."""

    ref: RegionRef
    task_id: str
    present: bool
    records: Optional[List[Dict[str, Any]]]
    count: Optional[int]
    fingerprint: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'ref': self.ref.to_dict(),
            'task_id': self.task_id,
            'present': self.present,
            'count': self.count,
            'fingerprint': self.fingerprint,
            'records': self.records,
        }


@dataclasses.dataclass
class Verification:
    ref: RegionRef
    task_id: str
    present: bool
    observed_count: Optional[int]
    declared_count: Optional[int]
    expected_count: Optional[int]
    fingerprint: Optional[str]
    ok: bool
    reasons: List[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'ref': self.ref.to_dict(),
            'task_id': self.task_id,
            'present': self.present,
            'observed_count': self.observed_count,
            'declared_count': self.declared_count,
            'expected_count': self.expected_count,
            'fingerprint': self.fingerprint,
            'ok': self.ok,
            'reasons': self.reasons,
        }


@dataclasses.dataclass(frozen=True)
class Slot:
    region: str
    scope: str
    expected_count: Optional[int] = None
    required: bool = True

    def ref(self, month: str, plan: int = PLAN_NUMBER) -> RegionRef:
        return RegionRef(month=month, region=self.region, scope=self.scope,
                         plan=plan)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class Edition:
    plan: int
    month: str
    edition_no: int
    slots: List[Slot]
    current: bool = False
    note: str = ''

    @property
    def edition_id(self) -> str:
        return 'P%s-%s-v%s' % (self.plan, self.month, self.edition_no)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'plan': self.plan,
            'month': self.month,
            'edition_no': self.edition_no,
            'edition_id': self.edition_id,
            'current': self.current,
            'note': self.note,
            'slots': [slot.to_dict() for slot in self.slots],
        }


@dataclasses.dataclass
class Receipt:
    receipt_id: str
    ref: RegionRef
    kind: str
    declared_count: Optional[int]
    verified: bool
    received_at: str
    note: str = ''
    verification: Optional[Verification] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'receipt_id': self.receipt_id,
            'ref': self.ref.to_dict(),
            'kind': self.kind,
            'declared_count': self.declared_count,
            'verified': self.verified,
            'received_at': self.received_at,
            'note': self.note,
            'verification': self.verification.to_dict()
            if self.verification else None,
        }


@dataclasses.dataclass
class Publication:
    publication_id: str
    plan: int
    month: str
    edition_no: int
    fingerprint: str
    slots: List[Dict[str, Any]]
    published_at: str
    already_active: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


class PublicationBlocked(RuntimeError):
    def __init__(self, month: str, edition_no: int, reasons: List[str]):
        self.month = month
        self.edition_no = edition_no
        self.reasons = reasons
        super().__init__('publication for %s v%s blocked: %s' %
                         (month, edition_no, '; '.join(reasons)))


class Plan7State:
    """Durable workflow ledger: editions, region states, receipts,
    publications and an append-only event log (stdlib sqlite3)."""

    def __init__(self, path: str = ':memory:'):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._initialize()

    def _initialize(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                create table if not exists editions (
                    plan integer not null,
                    month text not null,
                    edition_no integer not null,
                    current integer not null default 0,
                    slots_json text not null,
                    note text not null default '',
                    created_at text not null,
                    primary key (plan, month, edition_no)
                );
                create table if not exists region_state (
                    plan integer not null,
                    month text not null,
                    region text not null,
                    scope text not null,
                    task_id text not null,
                    status text not null,
                    count integer,
                    fingerprint text,
                    receipt_id text,
                    verified integer not null default 0,
                    invocations integer not null default 0,
                    updated_at text not null,
                    primary key (plan, month, region, scope)
                );
                create table if not exists receipts (
                    receipt_id text primary key,
                    plan integer not null,
                    month text not null,
                    region text not null,
                    scope text not null,
                    kind text not null,
                    declared_count integer,
                    task_id text not null,
                    observed_count integer,
                    verified integer not null,
                    fingerprint text,
                    note text not null default '',
                    received_at text not null
                );
                create table if not exists publications (
                    publication_id text primary key,
                    plan integer not null,
                    month text not null,
                    edition_no integer not null,
                    fingerprint text not null,
                    payload_json text not null,
                    status text not null,
                    published_at text not null
                );
                create table if not exists plan_current (
                    plan integer not null,
                    month text not null,
                    publication_id text not null,
                    updated_at text not null,
                    primary key (plan, month)
                );
                create table if not exists workflow_events (
                    event_id integer primary key autoincrement,
                    occurred_at text not null,
                    plan integer,
                    month text,
                    event_type text not null,
                    payload_json text
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def add_event(self, event_type: str, month: Optional[str] = None,
                  plan: Optional[int] = PLAN_NUMBER,
                  payload: Optional[Dict[str, Any]] = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                'insert into workflow_events '
                '(occurred_at, plan, month, event_type, payload_json) '
                'values (?, ?, ?, ?, ?)',
                (utc_now_iso(), plan, month, event_type,
                 canonical_json(payload or {})))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_events(self, month: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if month is None:
                rows = self._conn.execute(
                    'select * from workflow_events order by event_id').fetchall()
            else:
                rows = self._conn.execute(
                    'select * from workflow_events where month = ? '
                    'order by event_id', (month,)).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            item['payload'] = json.loads(item.pop('payload_json') or '{}')
            events.append(item)
        return events

    # -- editions ---------------------------------------------------------

    def save_edition(self, edition: Edition) -> Edition:
        with self._lock:
            if edition.current:
                self._conn.execute(
                    'update editions set current = 0 '
                    'where plan = ? and month = ?',
                    (edition.plan, edition.month))
            self._conn.execute(
                'insert into editions (plan, month, edition_no, current, '
                'slots_json, note, created_at) values (?, ?, ?, ?, ?, ?, ?) '
                'on conflict(plan, month, edition_no) do update set '
                'current = excluded.current, slots_json = excluded.slots_json, '
                'note = excluded.note',
                (edition.plan, edition.month, edition.edition_no,
                 1 if edition.current else 0,
                 json.dumps([s.to_dict() for s in edition.slots],
                            ensure_ascii=False),
                 edition.note, utc_now_iso()))
            self._conn.commit()
        return edition

    def get_edition(self, month: str, edition_no: Optional[int] = None,
                    plan: int = PLAN_NUMBER) -> Optional[Edition]:
        with self._lock:
            if edition_no is None:
                row = self._conn.execute(
                    'select * from editions where plan = ? and month = ? '
                    'and current = 1', (plan, month)).fetchone()
                if row is None:
                    row = self._conn.execute(
                        'select * from editions where plan = ? and month = ? '
                        'order by edition_no desc limit 1',
                        (plan, month)).fetchone()
            else:
                row = self._conn.execute(
                    'select * from editions where plan = ? and month = ? '
                    'and edition_no = ?', (plan, month, edition_no)).fetchone()
        return self._edition_from_row(row) if row else None

    def list_editions(self, month: str, plan: int = PLAN_NUMBER) -> List[Edition]:
        with self._lock:
            rows = self._conn.execute(
                'select * from editions where plan = ? and month = ? '
                'order by edition_no', (plan, month)).fetchall()
        return [self._edition_from_row(row) for row in rows]

    @staticmethod
    def _edition_from_row(row: sqlite3.Row) -> Edition:
        slots = [Slot(region=item['region'], scope=item['scope'],
                      expected_count=item.get('expected_count'),
                      required=item.get('required', True))
                 for item in json.loads(row['slots_json'])]
        return Edition(plan=row['plan'], month=row['month'],
                       edition_no=row['edition_no'], slots=slots,
                       current=bool(row['current']), note=row['note'])

    # -- region state ----------------------------------------------------

    def upsert_region(self, ref: RegionRef, status: str,
                     count: Optional[int], fingerprint: Optional[str],
                     receipt_id: Optional[str] = None,
                     verified: Optional[bool] = None,
                     increment_invocations: bool = False) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                'select invocations, verified from region_state '
                'where plan = ? and month = ? and region = ? and scope = ?',
                ref.identity).fetchone()
            invocations = int(row['invocations']) if row else 0
            if increment_invocations:
                invocations += 1
            if verified is None:
                verified_flag = int(row['verified']) if row else 0
            else:
                verified_flag = 1 if verified else 0
            self._conn.execute(
                'insert into region_state (plan, month, region, scope, '
                'task_id, status, count, fingerprint, receipt_id, verified, '
                'invocations, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?, '
                '?, ?, ?) on conflict(plan, month, region, scope) do update '
                'set task_id = excluded.task_id, status = excluded.status, '
                'count = excluded.count, fingerprint = excluded.fingerprint, '
                'receipt_id = coalesce(excluded.receipt_id, region_state.receipt_id), '
                'verified = excluded.verified, invocations = excluded.invocations, '
                'updated_at = excluded.updated_at',
                (ref.plan, ref.month, ref.region, ref.scope, ref.task_id,
                 status, count, fingerprint, receipt_id, verified_flag,
                 invocations, utc_now_iso()))
            self._conn.commit()
        return self.get_region(ref)

    def get_region(self, ref: RegionRef) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                'select * from region_state where plan = ? and month = ? '
                'and region = ? and scope = ?', ref.identity).fetchone()
        return dict(row) if row else None

    def list_regions(self, month: str, plan: int = PLAN_NUMBER) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                'select * from region_state where plan = ? and month = ? '
                'order by region, scope', (plan, month)).fetchall()
        return [dict(row) for row in rows]

    # -- receipts ---------------------------------------------------------

    def insert_receipt(self, receipt: Receipt) -> None:
        verification = receipt.verification
        with self._lock:
            self._conn.execute(
                'insert into receipts (receipt_id, plan, month, region, scope, '
                'kind, declared_count, task_id, observed_count, verified, '
                'fingerprint, note, received_at) '
                'values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (receipt.receipt_id, receipt.ref.plan, receipt.ref.month,
                 receipt.ref.region, receipt.ref.scope, receipt.kind,
                 receipt.declared_count, receipt.ref.task_id,
                 verification.observed_count if verification else None,
                 1 if receipt.verified else 0,
                 verification.fingerprint if verification else None,
                 receipt.note, receipt.received_at))
            self._conn.commit()

    def list_receipts(self, month: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if month is None:
                rows = self._conn.execute(
                    'select * from receipts order by received_at').fetchall()
            else:
                rows = self._conn.execute(
                    'select * from receipts where month = ? order by received_at',
                    (month,)).fetchall()
        return [dict(row) for row in rows]

    # -- publications -----------------------------------------------------

    def insert_publication(self, publication: Publication,
                           payload: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                'insert into publications (publication_id, plan, month, '
                'edition_no, fingerprint, payload_json, status, published_at) '
                'values (?, ?, ?, ?, ?, ?, ?, ?)',
                (publication.publication_id, publication.plan,
                 publication.month, publication.edition_no,
                 publication.fingerprint, canonical_json(payload),
                 STATUS_PUBLISHED, publication.published_at))
            self._conn.execute(
                'insert into plan_current (plan, month, publication_id, '
                'updated_at) values (?, ?, ?, ?) '
                'on conflict(plan, month) do update set '
                'publication_id = excluded.publication_id, '
                'updated_at = excluded.updated_at',
                (publication.plan, publication.month,
                 publication.publication_id, publication.published_at))
            self._conn.commit()

    def get_publication(self, publication_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                'select * from publications where publication_id = ?',
                (publication_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['payload'] = json.loads(item.pop('payload_json'))
        return item

    def get_publication_for_edition(self, month: str, edition_no: int,
                                    plan: int = PLAN_NUMBER) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "select * from publications where plan = ? and month = ? "
                "and edition_no = ? and status = 'published' "
                "order by published_at desc limit 1",
                (plan, month, edition_no)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['payload'] = json.loads(item.pop('payload_json'))
        return item

    def current_publication(self, month: str,
                           plan: int = PLAN_NUMBER) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                'select p.* from plan_current c join publications p '
                'on p.publication_id = c.publication_id '
                'where c.plan = ? and c.month = ?', (plan, month)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item['payload'] = json.loads(item.pop('payload_json'))
        return item


class Plan7Inbox:
    """Receipt entry for monthly plan 7 backed by real Huey results."""

    def __init__(self, huey: Optional[Huey] = None,
                 state_path: Optional[str] = None,
                 source: Optional[RecordSource] = None):
        self.huey = huey or MemoryHuey(immediate=True)
        self.state = Plan7State(state_path if state_path is not None else ':memory:')
        self.source = source or DictRecordSource()
        self._task = self._register_task()

    def close(self) -> None:
        self.state.close()

    def _register_task(self):
        inbox = self

        @self.huey.task(name='plan7.fetch_region')
        def fetch_region(month: str, region: str, scope: str) -> List[Dict[str, Any]]:
            ref = RegionRef(month=month, region=region, scope=scope)
            records = inbox.source.fetch(ref)
            return list(records)

        return fetch_region

    # -- Huey verification oracle ----------------------------------------

    def peek_task_result(self, task_id: str) -> Tuple[bool, Any]:
        """Non-destructively read a real Huey result.

        Returns ``(present, value)``.  Uses storage ``peek`` so the result
        remains available for reopening and repeated verification.
        """
        raw = self.huey.storage.peek_data(task_id)
        if raw is EmptyData:
            return False, None
        return True, self.huey.serializer.deserialize(raw)

    def observe(self, ref: RegionRef) -> Observation:
        present, records = self.peek_task_result(ref.task_id)
        if present and isinstance(records, list):
            count = len(records)
            fingerprint = fingerprint_records(records)
        elif present:
            count = None
            fingerprint = fingerprint_records([records])
        else:
            count = None
            fingerprint = None
        return Observation(ref=ref, task_id=ref.task_id, present=present,
                          records=records if present else None,
                          count=count, fingerprint=fingerprint)

    def verify(self, month: str, region: str, scope: str,
               declared_count: Optional[int] = None,
               expected_count: Optional[int] = None) -> Verification:
        ref = RegionRef(month=month, region=region, scope=scope)
        observation = self.observe(ref)
        reasons: List[str] = []
        if not observation.present:
            reasons.append('no real Huey result at task id %s' % ref.task_id)
        if declared_count is not None and observation.count != declared_count:
            reasons.append('declared count %s != Huey observed count %s' %
                           (declared_count, observation.count))
        if expected_count is not None and observation.count != expected_count:
            reasons.append('expected count %s != Huey observed count %s' %
                           (expected_count, observation.count))
        ok = not reasons
        status = STATUS_VERIFIED if ok and observation.present else STATUS_MISMATCH
        if observation.present and observation.count == 0 and ok:
            status = STATUS_EMPTY
        self.state.upsert_region(
            ref, status=status if ok else STATUS_MISMATCH,
            count=observation.count, fingerprint=observation.fingerprint,
            verified=ok)
        return Verification(ref=ref, task_id=ref.task_id,
                            present=observation.present,
                            observed_count=observation.count,
                            declared_count=declared_count,
                            expected_count=expected_count,
                            fingerprint=observation.fingerprint, ok=ok,
                            reasons=reasons)

    # -- execution / intake ----------------------------------------------

    def run_region(self, month: str, region: str, scope: str,
                   force: bool = False) -> Dict[str, Any]:
        """Run (or reuse) one parameter-identified regional Huey task.

        The deterministic task id is derived from the real parameters, so
        repeated calls with unchanged parameters reuse the stored Huey
        result and never invoke the source/task again.  ``force`` re-runs
        with the same parameters and overwrites the same task id.
        """
        ref = RegionRef(month=month, region=region, scope=scope)
        observation = self.observe(ref)
        reused = observation.present and not force

        if reused:
            self.state.upsert_region(
                ref, status=STATUS_VERIFIED if observation.count else STATUS_EMPTY,
                count=observation.count, fingerprint=observation.fingerprint)
            self.state.add_event('region_result_reused', month, payload={
                'task_id': ref.task_id, 'region': region, 'scope': scope,
                'count': observation.count})
            return {'ref': ref.to_dict(), 'task_id': ref.task_id,
                    'reused': True, 'invoked': False,
                    'observation': observation.to_dict()}

        # Passing id= pins the Huey task id to the real business parameters.
        self._task(month, region, scope, id=ref.task_id)

        observation = self.observe(ref)
        self.state.upsert_region(
            ref, status=STATUS_READY, count=observation.count,
            fingerprint=observation.fingerprint,
            increment_invocations=True)
        self.state.add_event('region_task_executed', month, payload={
            'task_id': ref.task_id, 'region': region, 'scope': scope,
            'count': observation.count, 'forced': force})
        return {'ref': ref.to_dict(), 'task_id': ref.task_id,
                'reused': False, 'invoked': True,
                'observation': observation.to_dict()}

    def receive(self, month: str, region: str, scope: str,
                kind: str = KIND_INITIAL, declared_count: Optional[int] = None,
                note: str = '', receipt_id: Optional[str] = None,
                expected_count: Optional[int] = None) -> Receipt:
        """Record an incoming result receipt and verify it against real Huey."""
        ref = RegionRef(month=month, region=region, scope=scope)
        verification = self.verify(month, region, scope,
                                   declared_count=declared_count,
                                   expected_count=expected_count)
        if receipt_id is None:
            receipt_id = 'R-%s-%s-%s-%s' % (
                month, region, scope, uuid.uuid4().hex[:8])
        receipt = Receipt(receipt_id=receipt_id, ref=ref, kind=kind,
                          declared_count=declared_count,
                          verified=verification.ok,
                          received_at=utc_now_iso(), note=note,
                          verification=verification)
        self.state.insert_receipt(receipt)
        self.state.upsert_region(
            ref,
            status=STATUS_VERIFIED if verification.ok else STATUS_MISMATCH,
            count=verification.observed_count,
            fingerprint=verification.fingerprint,
            receipt_id=receipt.receipt_id, verified=verification.ok)
        self.state.add_event(
            'receipt_recorded' if verification.ok else 'receipt_rejected',
            month, payload={'receipt_id': receipt.receipt_id,
                           'task_id': ref.task_id, 'kind': kind,
                           'verified': verification.ok,
                           'reasons': verification.reasons})
        return receipt

    # -- editions and publication ----------------------------------------

    def define_edition(self, month: str, edition_no: int,
                       slots: List[Slot], current: bool = True,
                       note: str = '', plan: int = PLAN_NUMBER) -> Edition:
        edition = Edition(plan=plan, month=month, edition_no=edition_no,
                          slots=list(slots), current=current, note=note)
        self.state.save_edition(edition)
        self.state.add_event('edition_defined', month, plan=plan, payload={
            'edition_id': edition.edition_id, 'current': current,
            'slots': [slot.to_dict() for slot in slots], 'note': note})
        return edition

    def publish(self, month: str, edition_no: Optional[int] = None,
               raise_on_blocked: bool = True) -> Optional[Publication]:
        """Publish the current edition once every slot is Huey-verified."""
        edition = self.state.get_edition(month, edition_no)
        if edition is None:
            raise ValueError('no edition defined for month %s' % month)

        existing = self.state.get_publication_for_edition(
            month, edition.edition_no, edition.plan)
        if existing is not None:
            pub = Publication(
                publication_id=existing['publication_id'], plan=existing['plan'],
                month=existing['month'], edition_no=existing['edition_no'],
                fingerprint=existing['fingerprint'],
                slots=existing['payload']['slots'],
                published_at=existing['published_at'], already_active=True)
            self.state.add_event('publication_reused', month,
                                 plan=edition.plan,
                                 payload={'publication_id': pub.publication_id})
            return pub

        slot_payloads: List[Dict[str, Any]] = []
        reasons: List[str] = []
        fingerprint_parts: List[str] = []
        for slot in edition.slots:
            ref = slot.ref(month, edition.plan)
            observation = self.observe(ref)
            if not observation.present:
                reasons.append('%s/%s: no Huey result (%s)' %
                               (slot.region, slot.scope, ref.task_id))
                continue
            if slot.expected_count is not None and \
                    observation.count != slot.expected_count:
                reasons.append('%s/%s: expected %s records, Huey has %s' %
                               (slot.region, slot.scope, slot.expected_count,
                                observation.count))
            slot_payloads.append({
                'region': slot.region, 'scope': slot.scope,
                'expected_count': slot.expected_count,
                'task_id': ref.task_id, 'count': observation.count,
                'fingerprint': observation.fingerprint,
                'records': observation.records})
            fingerprint_parts.append('%s:%s' % (ref.task_id,
                                                 observation.fingerprint))

        if reasons:
            self.state.add_event('publication_blocked', month,
                                 plan=edition.plan, payload={'reasons': reasons})
            if raise_on_blocked:
                raise PublicationBlocked(month, edition.edition_no, reasons)
            return None

        fingerprint = hashlib.sha256(
            canonical_json(fingerprint_parts).encode('utf-8')).hexdigest()
        publication_id = 'P%s-%s-v%s' % (edition.plan, month, edition.edition_no)
        published_at = utc_now_iso()
        publication = Publication(
            publication_id=publication_id, plan=edition.plan, month=month,
            edition_no=edition.edition_no, fingerprint=fingerprint,
            slots=slot_payloads, published_at=published_at)
        payload = {
            'publication_id': publication_id, 'plan': edition.plan,
            'month': month, 'edition_no': edition.edition_no,
            'edition_id': edition.edition_id, 'fingerprint': fingerprint,
            'published_at': published_at, 'slots': slot_payloads}
        self.state.insert_publication(publication, payload)
        for slot in edition.slots:
            ref = slot.ref(month, edition.plan)
            observation = self.observe(ref)
            self.state.upsert_region(
                ref, status=STATUS_PUBLISHED, count=observation.count,
                fingerprint=observation.fingerprint, verified=True)
        self.state.add_event('publication_committed', month,
                              plan=edition.plan, payload={
                                  'publication_id': publication_id,
                                  'fingerprint': fingerprint,
                                  'slots': [{'region': s['region'],
                                             'scope': s['scope'],
                                             'count': s['count']}
                                            for s in slot_payloads]})
        return publication

    def current_publication(self, month: str) -> Optional[Dict[str, Any]]:
        return self.state.current_publication(month)

    # -- continuation / resume --------------------------------------------

    def resume(self, month: str, edition_no: Optional[int] = None,
               auto_publish: bool = True) -> Dict[str, Any]:
        """Continue an interrupted handover.

        Every current-edition slot whose real Huey result is already
        readable is reused without invoking its task.  Missing slots are
        executed with their real parameters.  The only remaining step is
        the publication, which is committed idempotently.
        """
        edition = self.state.get_edition(month, edition_no)
        if edition is None:
            raise ValueError('no edition defined for month %s' % month)

        reused: List[Dict[str, Any]] = []
        fetched: List[Dict[str, Any]] = []
        blocked: List[str] = []

        for slot in edition.slots:
            ref = slot.ref(month, edition.plan)
            observation = self.observe(ref)
            if observation.present:
                outcome = {'month': ref.month, 'region': ref.region,
                           'scope': ref.scope, 'task_id': ref.task_id,
                           'count': observation.count,
                           'fingerprint': observation.fingerprint,
                           'ref': ref.to_dict()}
                reused.append(outcome)
                self.state.upsert_region(
                    ref,
                    status=STATUS_VERIFIED if observation.count else STATUS_EMPTY,
                    count=observation.count,
                    fingerprint=observation.fingerprint, verified=True)
                self.state.add_event('continuation_slot_reused', month,
                                     plan=edition.plan, payload=outcome)
            else:
                outcome = self.run_region(month, slot.region, slot.scope)
                fetched.append({
                    'month': ref.month, 'region': ref.region,
                    'scope': ref.scope, 'task_id': ref.task_id,
                    'ref': ref.to_dict()})
                observation = self.observe(ref)
                self.state.upsert_region(
                    ref, status=STATUS_READY, count=observation.count,
                    fingerprint=observation.fingerprint)
                self.state.add_event('continuation_slot_fetched', month,
                                     plan=edition.plan,
                                     payload={'ref': ref.to_dict(),
                                              'count': observation.count})

            if slot.expected_count is not None and \
                    observation.count != slot.expected_count:
                blocked.append('%s/%s: expected %s, Huey has %s' %
                               (slot.region, slot.scope, slot.expected_count,
                                observation.count))

        publication = None
        if auto_publish and not blocked:
            publication = self.publish(month, edition.edition_no,
                                       raise_on_blocked=False)
        elif blocked:
            self.state.add_event('continuation_blocked', month,
                                 plan=edition.plan, payload={'reasons': blocked})

        report = {
            'month': month,
            'edition_id': edition.edition_id,
            'edition_no': edition.edition_no,
            'reused': reused,
            'fetched': fetched,
            'blocked': blocked,
            'publication': publication.to_dict() if publication else None,
            'publication_id': publication.publication_id
            if publication else None,
            'already_published': bool(publication and publication.already_active),
            'events': self.state.list_events(month)[-20:],
        }
        self.state.add_event('continuation_completed', month,
                             plan=edition.plan, payload={
                                 'reused_count': len(reused),
                                 'fetched_count': len(fetched),
                                 'publication_id': report['publication_id'],
                                 'already_published': report['already_published']})
        return report

    # -- reopening historical scopes --------------------------------------

    def reopen(self, month: str, region: str, scope: str,
               rerun: bool = False) -> Dict[str, Any]:
        """Reopen an old-scope result using its month and real task params.

        The parameter-derived deterministic id resolves to the same real
        Huey result (the 9 records from last month's north run, or the
        legal empty result for this month's original north scope).
        """
        ref = RegionRef(month=month, region=region, scope=scope)
        if rerun:
            outcome = self.run_region(month, region, scope, force=True)
            observation = self.observe(ref)
            invoked = outcome['invoked']
        else:
            observation = self.observe(ref)
            invoked = False
            if not observation.present:
                # The result store no longer has it; reopen the run with
                # the identical real parameters and deterministic id.
                outcome = self.run_region(month, region, scope)
                observation = self.observe(ref)
                invoked = outcome['invoked']
        self.state.add_event('scope_reopened', month, payload={
            'ref': ref.to_dict(), 'task_id': ref.task_id,
            'count': observation.count, 'rerun': rerun, 'invoked': invoked})
        return {
            'ref': ref.to_dict(), 'task_id': ref.task_id,
            'present': observation.present, 'count': observation.count,
            'fingerprint': observation.fingerprint,
            'records': observation.records, 'invoked': invoked,
        }

    # -- duty page read model ---------------------------------------------

    def duty_board(self, month: str, plan: int = PLAN_NUMBER) -> List[Dict[str, Any]]:
        """Scope-aware duty view.  Completion is derived from real Huey
        results and publication pointers, never from the plan name."""
        rows: List[Dict[str, Any]] = []
        for edition in self.state.list_editions(month, plan):
            publication = self.state.get_publication_for_edition(
                month, edition.edition_no, plan)
            for slot in edition.slots:
                ref = slot.ref(month, plan)
                observation = self.observe(ref)
                region_state = self.state.get_region(ref) or {}
                if publication is not None:
                    status = STATUS_PUBLISHED
                elif not observation.present:
                    status = STATUS_MISSING
                elif slot.expected_count is not None and \
                        observation.count != slot.expected_count:
                    status = STATUS_MISMATCH
                elif observation.count == 0:
                    status = STATUS_EMPTY
                else:
                    status = STATUS_UNPUBLISHED
                rows.append({
                    'plan': plan,
                    'plan_name': PLAN_NAME,
                    'month': month,
                    'edition_no': edition.edition_no,
                    'edition_id': edition.edition_id,
                    'edition_current': edition.current,
                    'region': slot.region,
                    'scope': slot.scope,
                    'expected_count': slot.expected_count,
                    'task_id': ref.task_id,
                    'huey_present': observation.present,
                    'observed_count': observation.count,
                    'fingerprint': observation.fingerprint,
                    'verified': bool(region_state.get('verified')),
                    'receipt_id': region_state.get('receipt_id'),
                    'publication_id': publication['publication_id']
                    if publication else None,
                    'status': status,
                    'completed': status == STATUS_PUBLISHED,
                })
        return rows

    def legacy_name_only_status(self, month: str,
                                plan: int = PLAN_NUMBER) -> Dict[str, Any]:
        """Reproduce the buggy duty page: any completed run carrying the
        plan-7 name marks the whole plan (including the new scope) done."""
        evidence: List[Dict[str, Any]] = []
        for region_row in self.state.list_regions(month, plan):
            observation = self.observe(RegionRef(
                month=month, region=region_row['region'],
                scope=region_row['scope'], plan=plan))
            if observation.present:
                evidence.append({
                    'region': region_row['region'],
                    'scope': region_row['scope'],
                    'task_id': region_row['task_id'],
                    'count': observation.count})
        completed = bool(evidence)
        return {
            'page': 'duty-legacy-name-only',
            'plan': plan,
            'plan_name': PLAN_NAME,
            'month': month,
            'completed': completed,
            'reason': 'a result exists under plan %s; the page keys status '
                      'by plan name only and ignores scope editions' % PLAN_NAME,
            'evidence': evidence,
        }


def open_durable_inbox(state_dir: str,
                       source: Optional[RecordSource] = None) -> Plan7Inbox:
    """Build a durable inbox whose Huey result store and ledger live in
    ``state_dir`` (used by the CLI and cross-process continuations)."""
    os.makedirs(state_dir, exist_ok=True)
    huey_db = os.path.join(state_dir, 'huey-results.db')
    state_db = os.path.join(state_dir, 'plan7-state.sqlite')
    huey = SqliteHuey(
        'plan7', immediate=True, immediate_use_memory=False,
        filename=huey_db)
    return Plan7Inbox(huey=huey, state_path=state_db,
                     source=source or DictRecordSource())


def story_scenario(state_dir: Optional[str] = None,
                   fresh_continuation: bool = True) -> Dict[str, Any]:
    """Execute the complete plan-7 narrative and return a verification
    report with explicit pass/fail checks."""
    import tempfile

    owns_dir = state_dir is None
    if state_dir is None:
        state_dir = tempfile.mkdtemp(prefix='gsb63123-plan7-')
    os.makedirs(state_dir, exist_ok=True)

    source = story_record_source()
    inbox_a = open_durable_inbox(state_dir, source=source)
    checks: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({'name': name, 'passed': bool(passed),
                       'detail': detail})

    timeline: List[Dict[str, Any]] = []

    # 1) Last month's plan-7 north (old scope) fetched nine records.
    last_north = inbox_a.run_region('2026-11', NORTH, SCOPE_ORIGINAL)
    timeline.append({'step': 'last_month_north_9',
                     'task_id': last_north['task_id'],
                     'count': last_north['observation']['count']})
    check('last month north old scope has 9 real Huey records',
          last_north['observation']['count'] == 9,
          last_north['observation']['count'])

    # 2) This month's original edition: south completes unchanged; the
    #    original north scope returns a legitimate empty result.
    south = inbox_a.run_region('2026-12', SOUTH, SCOPE_STANDARD)
    north_old = inbox_a.run_region('2026-12', NORTH, SCOPE_ORIGINAL)
    timeline.append({'step': 'this_month_south_done',
                     'task_id': south['task_id'],
                     'count': south['observation']['count']})
    timeline.append({'step': 'this_month_north_original_empty',
                     'task_id': north_old['task_id'],
                     'count': north_old['observation']['count']})
    check('this month north original scope is a real empty Huey result',
          north_old['observation']['present'] and
          north_old['observation']['count'] == 0,
          north_old['observation'])
    check('south result exists and is reusable',
          south['observation']['count'] is not None and
          south['observation']['count'] > 0, south['observation']['count'])

    inbox_a.define_edition(
        '2026-12', 1,
        [Slot(SOUTH, SCOPE_STANDARD),
         Slot(NORTH, SCOPE_ORIGINAL, expected_count=0)],
        current=False, note='本月计划 7 原范围')

    # 3) Operations expand ONLY this month's north scope -> edition v2.
    inbox_a.define_edition(
        '2026-12', 2,
        [Slot(SOUTH, SCOPE_STANDARD),
         Slot(NORTH, SCOPE_EXPANDED, expected_count=2)],
        current=True, note='运营仅扩大本月北区范围；南区输入不变')

    # The old north result arrives late and is still called "plan 7".
    late_receipt = inbox_a.receive(
        '2026-12', NORTH, SCOPE_ORIGINAL, kind=KIND_LATE,
        declared_count=0, note='旧北区原范围空结果晚到，系统里仍叫 7 号计划')
    check('late old north empty receipt verifies against real Huey',
          late_receipt.verified and late_receipt.verification.ok,
          late_receipt.verification.to_dict())

    legacy_view = inbox_a.legacy_name_only_status('2026-12')
    board_before = inbox_a.duty_board('2026-12')
    new_north_row_before = next(
        row for row in board_before
        if row['region'] == NORTH and row['scope'] == SCOPE_EXPANDED)
    check('legacy name-only duty page wrongly marks plan 7 completed',
          legacy_view['completed'] is True, legacy_view)
    check('scope-aware duty board does NOT mark expanded new north done '
          'from the old empty result',
          new_north_row_before['status'] == STATUS_MISSING and
          new_north_row_before['completed'] is False,
          new_north_row_before)

    # 4) The expanded north scope really confirms two records.  The new
    #    result is readable, but formal publication is not confirmed yet.
    north_new = inbox_a.run_region('2026-12', NORTH, SCOPE_EXPANDED)
    timeline.append({'step': 'expanded_north_confirms_2',
                     'task_id': north_new['task_id'],
                     'count': north_new['observation']['count']})
    check('expanded north scope has exactly 2 real Huey records',
          north_new['observation']['count'] == 2,
          north_new['observation']['count'])
    check('no current publication exists before the handover resumes',
          inbox_a.current_publication('2026-12') is None)

    board_gap = inbox_a.duty_board('2026-12')
    gap_row = next(
        row for row in board_gap
        if row['region'] == NORTH and row['scope'] == SCOPE_EXPANDED)
    check('gap state: new north result readable but edition unpublished',
          gap_row['huey_present'] and gap_row['observed_count'] == 2 and
          gap_row['status'] == STATUS_UNPUBLISHED and
          gap_row['publication_id'] is None, gap_row)

    # 5) The continuation lands in the gap.  With fresh_continuation we
    #    reopen the durable stores through a brand-new inbox (a handover
    #    to another process); otherwise resume the same inbox.
    if fresh_continuation:
        inbox_a.close()
        inbox_a.huey.storage.close()
        inbox = open_durable_inbox(state_dir, source=source)
    else:
        inbox = inbox_a

    south_calls_before = source.call_count('2026-12', SOUTH, SCOPE_STANDARD)
    north_old_calls_before = source.call_count(
        '2026-12', NORTH, SCOPE_ORIGINAL)
    last_north_calls_before = source.call_count(
        '2026-11', NORTH, SCOPE_ORIGINAL)
    north_new_calls_before = source.call_count(
        '2026-12', NORTH, SCOPE_EXPANDED)

    resume_report = inbox.resume('2026-12')
    check('continuation reuses the unchanged south Huey result',
          any(item['region'] == SOUTH and item['scope'] == SCOPE_STANDARD
              for item in resume_report['reused']) and
          not any(item.get('region') == SOUTH
                  for item in resume_report['fetched']),
          resume_report['reused'])
    check('continuation reuses the readable expanded north result',
          any(item['region'] == NORTH and item['scope'] == SCOPE_EXPANDED and
              item['count'] == 2 for item in resume_report['reused']),
          resume_report['reused'])
    check('continuation does not re-invoke the south task/source',
          source.call_count('2026-12', SOUTH, SCOPE_STANDARD)
          == south_calls_before == 1,
          {'before': south_calls_before,
           'after': source.call_count('2026-12', SOUTH, SCOPE_STANDARD)})
    check('continuation never invokes the old current-month north scope',
          source.call_count('2026-12', NORTH, SCOPE_ORIGINAL)
          == north_old_calls_before == 1)
    check('continuation never touches last month north (nine records)',
          source.call_count('2026-11', NORTH, SCOPE_ORIGINAL)
          == last_north_calls_before == 1)
    check('continuation does not re-run the expanded north task',
          source.call_count('2026-12', NORTH, SCOPE_EXPANDED)
          == north_new_calls_before == 1)
    check('resume commits exactly one current publication',
          resume_report['publication'] is not None and
          resume_report['publication_id'] == 'P7-2026-12-v2' and
          not resume_report['already_published'],
          resume_report['publication'])

    publication = inbox.current_publication('2026-12')
    pub_scopes = {(slot['region'], slot['scope']): slot['count']
                  for slot in publication['payload']['slots']}
    check('published version contains south (reused) and expanded north=2',
          pub_scopes == {(SOUTH, SCOPE_STANDARD): 5,
                         (NORTH, SCOPE_EXPANDED): 2},
          {'%s/%s' % key: count for key, count in pub_scopes.items()})
    check('publication excludes the old empty north scope',
          (NORTH, SCOPE_ORIGINAL) not in pub_scopes)
    check('publication only references 2026-12 parameter task ids and '
          'never carries last month nine records',
          all(slot['task_id'] == RegionRef(
              '2026-12', slot['region'], slot['scope']).task_id
              for slot in publication['payload']['slots']) and
          all(row.get('month') == '2026-12'
              for slot in publication['payload']['slots']
              for row in slot['records']),
          [slot['task_id'] for slot in publication['payload']['slots']])

    # 6) Reopen both old-scope results with their own month + real params.
    reopen_last = inbox.reopen('2026-11', NORTH, SCOPE_ORIGINAL)
    reopen_old = inbox.reopen('2026-12', NORTH, SCOPE_ORIGINAL)
    check('reopen last month north via month+params returns 9',
          reopen_last['present'] and reopen_last['count'] == 9 and
          len(reopen_last['records']) == 9, reopen_last)
    check('reopen this month old north via month+params returns the legal 0',
          reopen_old['present'] and reopen_old['count'] == 0 and
          reopen_old['records'] == [], reopen_old)
    check('old-scope reopen ids are distinct from the expanded scope id',
          reopen_old['task_id'] != RegionRef(
              '2026-12', NORTH, SCOPE_EXPANDED).task_id and
          reopen_last['task_id'] != reopen_old['task_id'])

    # 7) A second continuation is idempotent: no second publication, no calls.
    second_resume = inbox.resume('2026-12')
    pub_rows = inbox.state._conn.execute(
        'select count(*) from publications where month = ?',
        ('2026-12',)).fetchone()[0]
    check('second resume is idempotent and reuses the active publication',
          second_resume['already_published'] is True and pub_rows == 1,
          {'already_published': second_resume['already_published'],
           'publication_rows': pub_rows})
    check('no region source calls during the second resume',
          source.total_calls == 4, source.total_calls)

    board_after = inbox.duty_board('2026-12')
    new_north_row_after = next(
        row for row in board_after
        if row['region'] == NORTH and row['scope'] == SCOPE_EXPANDED)
    check('scope-aware duty board finally marks expanded new north published',
          new_north_row_after['status'] == STATUS_PUBLISHED and
          new_north_row_after['completed'] is True and
          new_north_row_after['publication_id'] == 'P7-2026-12-v2',
          new_north_row_after)

    report = {
        'task_id': 'GSB1109-PERSONAL-63123',
        'scenario': 'monthly plan 7 north/south scope edition and '
                    'Huey-verified publication continuation',
        'state_dir': state_dir,
        'owned_state_dir': owns_dir,
        'checks': checks,
        'all_passed': all(c['passed'] for c in checks),
        'timeline': timeline,
        'legacy_view': legacy_view,
        'board_gap': board_gap,
        'board_after': board_after,
        'resume': resume_report,
        'second_resume': {
            'already_published': second_resume['already_published'],
            'publication_id': second_resume['publication_id']},
        'reopen_last_month_north': reopen_last,
        'reopen_old_north': reopen_old,
        'publication': publication,
        'source_call_counts': {
            '2026-11/north/original': source.call_count(
                '2026-11', NORTH, SCOPE_ORIGINAL),
            '2026-12/north/original': source.call_count(
                '2026-12', NORTH, SCOPE_ORIGINAL),
            '2026-12/south/standard': source.call_count(
                '2026-12', SOUTH, SCOPE_STANDARD),
            '2026-12/north/expanded': source.call_count(
                '2026-12', NORTH, SCOPE_EXPANDED),
        },
        'events': inbox.state.list_events('2026-12'),
    }
    inbox.close()
    return report


# ---------------------------------------------------------------------------
# Command line entry point: ``python -m huey.contrib.plan7 ...``
# ---------------------------------------------------------------------------

def _json_print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m huey.contrib.plan7',
        description='Plan 7 monthly regional inbox with real Huey verification.')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--state-dir',
                        default=os.environ.get('PLAN7_STATE_DIR',
                                               '.plan7-state'),
                        help='directory holding plan7-state.sqlite and '
                             'huey-results.db (default: $PLAN7_STATE_DIR or '
                             './.plan7-state)')
    sub = parser.add_subparsers(dest='command', required=True)

    demo = sub.add_parser('demo', parents=[common],
                          help='run the full plan-7 story scenario')
    demo.add_argument('--fresh-continuation', dest='fresh',
                      action='store_true', default=True)
    demo.add_argument('--same-process-continuation', dest='fresh',
                      action='store_false')

    verify = sub.add_parser('verify', parents=[common],
                            help='verify one ref against real Huey')
    verify.add_argument('--month', required=True)
    verify.add_argument('--region', required=True)
    verify.add_argument('--scope', required=True)
    verify.add_argument('--expected-count', type=int, default=None)

    reopen = sub.add_parser('reopen', parents=[common],
                            help='reopen an old-scope result')
    reopen.add_argument('--month', required=True)
    reopen.add_argument('--region', required=True)
    reopen.add_argument('--scope', required=True)
    reopen.add_argument('--rerun', action='store_true')

    status = sub.add_parser('status', parents=[common],
                            help='scope-aware duty board for a month')
    status.add_argument('--month', required=True)

    resume = sub.add_parser('resume', parents=[common],
                            help='continue the unfinished publication')
    resume.add_argument('--month', required=True)
    resume.add_argument('--edition-no', type=int, default=None)

    publish = sub.add_parser('publish', parents=[common],
                             help='publish a month edition')
    publish.add_argument('--month', required=True)
    publish.add_argument('--edition-no', type=int, default=None)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == 'demo':
        report = story_scenario(state_dir=args.state_dir,
                                fresh_continuation=args.fresh)
        _json_print(report)
        return 0 if report['all_passed'] else 1

    inbox = open_durable_inbox(args.state_dir)
    try:
        if args.command == 'verify':
            result = inbox.verify(args.month, args.region, args.scope,
                                  expected_count=args.expected_count)
            _json_print(result.to_dict())
            return 0 if result.ok else 2
        if args.command == 'reopen':
            _json_print(inbox.reopen(args.month, args.region, args.scope,
                                     rerun=args.rerun))
            return 0
        if args.command == 'status':
            _json_print(inbox.duty_board(args.month))
            return 0
        if args.command == 'resume':
            _json_print(inbox.resume(args.month, args.edition_no))
            return 0
        if args.command == 'publish':
            publication = inbox.publish(args.month, args.edition_no,
                                       raise_on_blocked=False)
            _json_print(publication.to_dict() if publication else
                        {'published': False})
            return 0 if publication else 2
    except (ValueError, PublicationBlocked) as exc:
        _json_print({'error': type(exc).__name__, 'message': str(exc)})
        return 1
    finally:
        inbox.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
