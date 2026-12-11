"""
Durable task receipts and hand-off records.

Huey's result store is intentionally volatile: a result may be read once and is
then deleted, and tasks that return ``None`` are not stored at all when
``store_none=False``.  That makes it impossible for a receiver to distinguish

* a task that has not executed yet,
* a task that executed successfully but produced no result, and
* a task that produced an empty result such as ``[]``.

This module adds a small, append-only receipt ledger that is written along-side
the result store.  Receipts are never consumed by result reads, so the true
completion state remains queryable after the result has been read (or was never
stored in the first place).

The public API is intentionally usable from both application code and the
``huey_handoff`` command-line entry-point.  The :class:`HandoffLedger` wraps a
:class:`Huey` instance, while :class:`TaskReceipt` and :class:`ClaimRecord` are
plain value objects that can be serialized to JSON for local hand-off.
"""
import datetime
import json
import os
import uuid


# Task lifecycle states.  These mirror Huey's signal vocabulary but are
# deliberately more explicit than "has a result value or not".
STATUS_PENDING = 'pending'
STATUS_RUNNING = 'running'
STATUS_COMPLETE = 'complete'
STATUS_ERROR = 'error'
STATUS_CANCELED = 'canceled'
STATUS_REVOKED = 'revoked'
STATUS_EXPIRED = 'expired'
STATUS_INTERRUPTED = 'interrupted'
STATUS_TIMEOUT = 'timeout'
STATUS_LOCKED = 'locked'
STATUS_RATE_LIMITED = 'rate_limited'
STATUS_SKIPPED = 'skipped'

# Backwards/forwards friendly aliases.
STATUS_SUCCESS = STATUS_COMPLETE
STATUS_FINISHED = STATUS_COMPLETE

TERMINAL_STATUSES = frozenset((
    STATUS_COMPLETE, STATUS_ERROR, STATUS_CANCELED, STATUS_REVOKED,
    STATUS_EXPIRED, STATUS_INTERRUPTED, STATUS_TIMEOUT, STATUS_LOCKED,
    STATUS_RATE_LIMITED, STATUS_SKIPPED))

# How the successful return value should be interpreted.
RESULT_NONE = 'none'
RESULT_EMPTY_LIST = 'empty_list'
RESULT_PARTS = 'parts'
RESULT_VALUE = 'value'
RESULT_ERROR = 'error'

# Notification bookkeeping.  A value may be present in the result store while
# an asynchronous result-readiness notification is still in flight.  Receipts
# make it impossible to mistake that window for an empty result.
NOTIFY_PENDING = 'pending'
NOTIFY_STORED = 'stored'
NOTIFY_CONFIRMED = 'confirmed'

CLAIM_CLAIMED = 'claimed'
CLAIM_CONFIRMED = 'confirmed'
CLAIM_RELEASED = 'released'
CLAIM_EXPIRED = 'expired'


_STATUS_ALIASES = {
    'success': STATUS_COMPLETE,
    'successful': STATUS_COMPLETE,
    'succeeded': STATUS_COMPLETE,
    'completed': STATUS_COMPLETE,
    'complete': STATUS_COMPLETE,
    'finished': STATUS_COMPLETE,
    'done': STATUS_COMPLETE,
    'queued': STATUS_PENDING,
    'waiting': STATUS_PENDING,
    'wait': STATUS_PENDING,
    'failed': STATUS_ERROR,
    'failure': STATUS_ERROR,
    'cancelled': STATUS_CANCELED,
    'rate-limited': STATUS_RATE_LIMITED,
    'ratelimited': STATUS_RATE_LIMITED,
}

_RESULT_STATE_ALIASES = {
    'no_result': RESULT_NONE,
    'no-result': RESULT_NONE,
    'null': RESULT_NONE,
    'empty': RESULT_EMPTY_LIST,
    'zero': RESULT_EMPTY_LIST,
    'zero_items': RESULT_EMPTY_LIST,
    'zero-items': RESULT_EMPTY_LIST,
    'empty-list': RESULT_EMPTY_LIST,
    'normal': RESULT_VALUE,
    'delivered': RESULT_VALUE,
}


class _AliasStr(str):
    """String value that compares equal to a small set of synonyms."""

    aliases = {}

    def __new__(cls, value, aliases=None):
        obj = str.__new__(cls, value)
        obj._aliases = aliases or getattr(cls, 'aliases', {})
        return obj

    def _normalize(self, value):
        value = str(value).strip().lower()
        return self._aliases.get(value, value)

    def __str__(self):
        return self._normalize(str.__str__(self))

    def __eq__(self, other):
        if not isinstance(other, str):
            return False
        left = self._normalize(str(self))
        right = self._normalize(str(other))
        return left == right

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash(self._normalize(str(self)))


class ReceiptStatus(_AliasStr):
    aliases = _STATUS_ALIASES


class ResultState(_AliasStr):
    aliases = _RESULT_STATE_ALIASES


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def normalize_status(value):
    if value is None:
        return STATUS_PENDING
    return str(ReceiptStatus(value))


def classify_result(value):
    """
    Return ``(result_state, parts, parts_count)`` for a successful value.

    ``None`` is a successful completion with no result.  A list (or tuple) is a
    parts receipt, including the important empty-list case.  Everything else is
    an ordinary value.
    """
    if value is None:
        return RESULT_NONE, None, None
    if isinstance(value, (list, tuple)):
        parts = list(value)
        return (RESULT_EMPTY_LIST if not parts else RESULT_PARTS,
                parts, len(parts))
    return RESULT_VALUE, None, None


def _json_safe(value):
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)
    return value


class TaskReceipt(object):
    """Re-readable record describing what really happened to a task."""

    def __init__(self, task_id=None, task_name=None, business_key=None,
                 status=STATUS_PENDING, result_state=None, has_result=False,
                 result=None, parts=None, parts_count=None, error=None,
                 enqueued_at=None, started_at=None, finished_at=None,
                 attempts=0, notification_state=None, notified_at=None,
                 worker=None, retrying=False, generation=1, metadata=None):
        self.task_id = task_id
        self.task_name = task_name
        self.business_key = business_key
        self.status = ReceiptStatus(status or STATUS_PENDING)
        self.result_state = (ResultState(result_state)
                             if result_state is not None else None)
        self.has_result = bool(has_result)
        self.result = result
        self.parts = parts
        self.parts_count = parts_count
        self.error = error
        self.enqueued_at = enqueued_at
        self.started_at = started_at
        self.finished_at = finished_at
        self.attempts = attempts or 0
        self.notification_state = notification_state
        self.notified_at = notified_at
        self.worker = worker
        self.retrying = bool(retrying)
        self.generation = generation or 1
        self.metadata = dict(metadata or {})
        # Populated when more than one task shares an id (business number).
        self.related = []

    # -- state helpers -----------------------------------------------------
    @property
    def finished(self):
        return str(self.status) in TERMINAL_STATUSES

    is_finished = finished

    @property
    def pending(self):
        return not self.finished

    is_pending = pending

    @property
    def successful(self):
        return str(self.status) == STATUS_COMPLETE

    @property
    def is_empty(self):
        return self.result_state == RESULT_EMPTY_LIST

    empty = is_empty

    @property
    def has_parts(self):
        return self.parts is not None

    has_parts_receipt = has_parts

    @property
    def notification_confirmed(self):
        return self.notification_state == NOTIFY_CONFIRMED

    @property
    def notification_pending(self):
        # ``stored`` means the value exists but the completion signal has not
        # been confirmed yet.  Treat both as in-flight.
        return self.notification_state in (NOTIFY_PENDING, NOTIFY_STORED)

    @property
    def outcome(self):
        if not self.finished:
            return 'pending' if not self.retrying else 'retrying'
        if self.status == STATUS_COMPLETE:
            if self.result_state == RESULT_NONE:
                return 'no_result'
            if self.result_state == RESULT_EMPTY_LIST:
                return 'empty_list'
            if self.result_state == RESULT_PARTS:
                return 'parts'
            return 'value'
        return str(self.status)

    @property
    def state(self):
        return self.status

    @property
    def status_label(self):
        return str(self.status)

    @property
    def task_status(self):
        return self.status

    # -- serialization -----------------------------------------------------
    def to_dict(self):
        data = {
            'receipt_version': 1,
            'task_id': self.task_id,
            'task_name': self.task_name,
            'business_key': self.business_key,
            'status': str(self.status),
            'result_state': (str(self.result_state)
                             if self.result_state is not None else None),
            'has_result': self.has_result,
            'result': _json_safe(self.result),
            'parts': _json_safe(self.parts),
            'parts_count': self.parts_count,
            'error': self.error,
            'enqueued_at': self.enqueued_at,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'attempts': self.attempts,
            'notification_state': self.notification_state,
            'notified_at': self.notified_at,
            'worker': self.worker,
            'retrying': self.retrying,
            'generation': self.generation,
            'metadata': dict(self.metadata),
        }
        if self.related:
            data['related'] = [r.to_dict() for r in self.related]
        return data

    def copy(self):
        return type(self).from_dict(self.to_dict())

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, cls):
            return data
        data = dict(data or {})
        known = {
            'task_id', 'task_name', 'business_key', 'status', 'result_state',
            'has_result', 'result', 'parts', 'parts_count', 'error',
            'enqueued_at', 'started_at', 'finished_at', 'attempts',
            'notification_state', 'notified_at', 'worker', 'retrying',
            'generation', 'metadata', 'related'}
        kwargs = {k: v for k, v in data.items() if k in known}
        kwargs.pop('related', None)
        obj = cls(**kwargs)
        for related in data.get('related', ()):
            obj.related.append(cls.from_dict(related))
        return obj

    def __repr__(self):
        return '<TaskReceipt %s %s %s>' % (
            self.task_name or '-', self.task_id, self.status)


class ClaimRecord(object):
    """
    Lease describing which hand-off station currently owns a completed task.

    Claims are kept separate from receipts so that a crashed claimant never
    destroys evidence of completion.  An expired claim can be inspected and
    reclaimed, but recovering a claim never re-enqueues the original task.
    """

    def __init__(self, task_id=None, task_name=None, owner=None, token=None,
                 status=CLAIM_CLAIMED, claimed_at=None, expires_at=None,
                 confirmed_at=None, delivered=False,
                 delivered_result_state=None, delivered_parts=None,
                 delivered_parts_count=None, released_at=None,
                 recovered_at=None, metadata=None):
        self.task_id = task_id
        self.task_name = task_name
        self.owner = owner
        self.token = token or uuid.uuid4().hex
        self.status = status
        self.claimed_at = claimed_at
        self.expires_at = expires_at
        self.confirmed_at = confirmed_at
        self.delivered = bool(delivered)
        self.delivered_result_state = delivered_result_state
        self.delivered_parts = delivered_parts
        self.delivered_parts_count = delivered_parts_count
        self.released_at = released_at
        self.recovered_at = recovered_at
        self.metadata = dict(metadata or {})

    @property
    def expired(self):
        if self.status in (CLAIM_CONFIRMED, CLAIM_RELEASED):
            return False
        expires = _parse_iso(self.expires_at)
        if expires is None:
            return False
        now = datetime.datetime.now(datetime.timezone.utc)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=datetime.timezone.utc)
        return now >= expires

    @property
    def active(self):
        return self.status == CLAIM_CLAIMED and not self.expired

    @property
    def stale(self):
        return self.status == CLAIM_CLAIMED and self.expired

    def to_dict(self):
        return {
            'claim_version': 1,
            'task_id': self.task_id,
            'task_name': self.task_name,
            'owner': self.owner,
            'token': self.token,
            'status': self.status,
            'claimed_at': self.claimed_at,
            'expires_at': self.expires_at,
            'confirmed_at': self.confirmed_at,
            'delivered': self.delivered,
            'delivered_result_state': self.delivered_result_state,
            'delivered_parts': _json_safe(self.delivered_parts),
            'delivered_parts_count': self.delivered_parts_count,
            'released_at': self.released_at,
            'recovered_at': self.recovered_at,
            'metadata': dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, cls):
            return data
        data = dict(data or {})
        known = {
            'task_id', 'task_name', 'owner', 'token', 'status', 'claimed_at',
            'expires_at', 'confirmed_at', 'delivered',
            'delivered_result_state', 'delivered_parts',
            'delivered_parts_count', 'released_at', 'recovered_at',
            'metadata'}
        return cls(**{k: v for k, v in data.items() if k in known})

    def __repr__(self):
        return '<ClaimRecord %s %s owner=%s %s>' % (
            self.task_name or '-', self.task_id, self.owner, self.status)


class ClaimError(Exception):
    """Base class for hand-off claim errors."""


class ClaimConflict(ClaimError):
    """Another station currently owns the task."""


class ClaimNotFound(ClaimError):
    """No claim matches the supplied task/token."""


class AmbiguousTaskId(ClaimError):
    """A task id is shared by more than one task; disambiguate by name."""

    def __init__(self, task_id, receipts):
        self.task_id = task_id
        self.receipts = receipts
        names = ', '.join(sorted(r.task_name or '-' for r in receipts))
        super(AmbiguousTaskId, self).__init__(
            'task id %r is shared by multiple tasks (%s); pass task_name='
            % (task_id, names))


class HandoffLedger(object):
    """
    Local query/claim entry-point for durable task receipts.

    The ledger never mutates the result store and never re-enqueues a task.
    All of its state lives in the receipt namespace of the configured storage
    backend, which makes it safe to use from a separate receiver process.
    """

    def __init__(self, huey):
        self.huey = huey

    def __call__(self, *args, **kwargs):
        return self.report(*args, **kwargs)

    # -- receipts ----------------------------------------------------------
    def receipt(self, task_id, task_name=None):
        return self.huey._get_receipt_record(task_id, task_name=task_name)

    def receipts(self, task_id=None, business_key=None, task_name=None,
                 status=None, result_state=None, limit=None):
        records = self.huey._iter_receipts()
        out = []
        for record in records:
            if task_id is not None and record.task_id != task_id:
                continue
            if task_name is not None and record.task_name != task_name:
                continue
            if (business_key is not None and
                    record.business_key != business_key):
                continue
            if status is not None and str(record.status) != str(status):
                continue
            if (result_state is not None and
                    str(record.result_state) != str(result_state)):
                continue
            out.append(record)
        out.sort(key=lambda r: (r.enqueued_at or '', r.task_id or ''))
        if limit is not None:
            out = out[:limit]
        return out

    def status(self, task_id, task_name=None):
        record = self.receipt(task_id, task_name=task_name)
        return record.status if record is not None else None

    # -- claims ------------------------------------------------------------
    def claim(self, task_id, owner, ttl=60, task_name=None):
        return self.huey._claim_receipt(task_id, owner, ttl=ttl,
                                        task_name=task_name)

    def renew(self, task_id, owner, token, ttl=60, task_name=None):
        return self.huey._renew_claim(task_id, owner, token, ttl=ttl,
                                      task_name=task_name)

    def confirm(self, task_id, token, task_name=None, delivered=True,
                delivered_parts=None):
        return self.huey._confirm_claim(
            task_id, token, task_name=task_name, delivered=delivered,
            delivered_parts=delivered_parts)

    def release(self, task_id, token, task_name=None):
        return self.huey._release_claim(task_id, token,
                                        task_name=task_name)

    def claims(self, task_id=None, owner=None, stale_only=False,
               include_closed=False):
        claims = self.huey._iter_claims()
        out = []
        for claim in claims:
            if task_id is not None and claim.task_id != task_id:
                continue
            if owner is not None and claim.owner != owner:
                continue
            if stale_only and not claim.stale:
                continue
            if not include_closed and claim.status in (
                    CLAIM_CONFIRMED, CLAIM_RELEASED):
                continue
            out.append(claim)
        out.sort(key=lambda c: (c.claimed_at or '', c.task_id or ''))
        return out

    def recover(self, task_id=None):
        """
        Return stale claims and the completion evidence they refer to.

        This is a read-only recovery view: it deliberately does *not* enqueue
        tasks or reset receipts.  A second station can inspect the returned
        record, reclaim the task if desired, and confirm with the real
        delivered parts (including an empty list).
        """
        out = []
        for claim in self.claims(task_id=task_id, stale_only=True):
            receipt = self.receipt(claim.task_id, task_name=claim.task_name)
            out.append({
                'claim': claim,
                'receipt': receipt,
                'completed': bool(receipt and receipt.finished),
                'delivered_empty': bool(receipt and receipt.is_empty),
                'queue_size': self.huey.pending_count(),
            })
        return out

    # -- reporting ---------------------------------------------------------
    def report(self, task_id=None, business_key=None, status=None,
               limit=None, include_claims=True):
        receipts = self.receipts(task_id=task_id, business_key=business_key,
                                 status=status, limit=limit)
        claims = (self.claims(task_id=task_id, include_closed=True)
                  if include_claims else [])
        by_status = {}
        by_result = {}
        for record in receipts:
            key = str(record.status)
            by_status[key] = by_status.get(key, 0) + 1
            result_key = (str(record.result_state)
                          if record.result_state is not None else 'pending')
            by_result[result_key] = by_result.get(result_key, 0) + 1
        return {
            'queue': self.huey.name,
            'generated_at': _now_iso(),
            'results_enabled': bool(self.huey.results),
            'store_none': bool(self.huey.store_none),
            'receipts': [r.to_dict() for r in receipts],
            'claims': [c.to_dict() for c in claims],
            'summary': {
                'task_count': len(receipts),
                'by_status': by_status,
                'by_result_state': by_result,
                'pending': sum(1 for r in receipts if not r.finished),
                'finished': sum(1 for r in receipts if r.finished),
                'no_result': sum(1 for r in receipts
                                 if r.result_state == RESULT_NONE),
                'empty_list': sum(1 for r in receipts
                                  if r.result_state == RESULT_EMPTY_LIST),
                'with_parts': sum(1 for r in receipts
                                  if r.result_state == RESULT_PARTS),
                'claims': len(claims),
                'stale_claims': sum(1 for c in claims if c.stale),
            },
        }

    def export(self, path, **kwargs):
        report = self.report(**kwargs)
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        tmp = path + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(report, fh, indent=2, sort_keys=True, default=repr)
            fh.write('\n')
        os.replace(tmp, path)
        return report
