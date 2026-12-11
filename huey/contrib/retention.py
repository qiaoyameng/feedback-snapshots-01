"""
Verifiable cleanup of Huey result-store data.

Huey stores task results, revocation flags, locks and chord bookkeeping in one
flat key/value namespace.  Reading a result with ``Result.get()`` (or
``Huey.result()``) *deletes* it unless ``preserve=True`` is passed.  An audit
that reads values to decide what to clean can therefore consume the very value
a later scheduled task needs, and a missing value can be mistaken for a
transient read failure.

This module keeps the three operations separate:

``audit``
    Read-only.  Uses ``storage.result_items()``, ``storage.peek_data()``,
    ``storage.enqueued_items()`` and ``storage.scheduled_items()`` -- all
    non-destructive.  It classifies every known key and records the observed
    state, a digest of the observed bytes, and the reason for retaining a key.
    It never calls ``get``, ``pop_data`` or ``Result.get``.

``apply``
    Deletes only entries the audit marked ``release``.  It re-reads the value
    with ``peek_data`` and refuses to delete if the bytes changed.  Before
    deleting, it copies the bytes to a quarantine key and re-scans pending and
    scheduled tasks for references.  It writes a receipt into Huey storage.

``rollback``
    Restores quarantined bytes and re-audits, listing the entries that still
    cannot be released (for example a result referenced by a scheduled task).

Reports
-------
Huey does not retain the input of a completed task, so a historical report can
only be recomputed if its input was recorded.  ``record_input`` stores that
input (task name, args, kwargs) under a metadata key; ``record_report`` stores
a readable report copy together with its input and the result ids it contains.
``reopen`` and ``reopen_report`` use those records.  A report whose copy and
input are both gone is reported as ``missing-input`` together with the actual
read result, not as a flaky read.
"""
import datetime
import hashlib
import json
import logging
import uuid

from huey.constants import EmptyData

logger = logging.getLogger(__name__)

META_PREFIX = 'retention:'
INPUT_PREFIX = META_PREFIX + 'input:'
REPORT_PREFIX = 'report:'
RECEIPT_PREFIX = META_PREFIX + 'receipt:'
QUARANTINE_PREFIX = META_PREFIX + 'quarantine:'

RELEASE = 'release'
RETAIN = 'retain'
ALREADY_GONE = 'already-gone'
MISSING_INPUT = 'missing-input'
UNREADABLE = 'unreadable'

RETAIN_SCHEDULED = 'scheduled-reference'
RETAIN_PENDING = 'pending-reference'
RETAIN_PINNED = 'pinned'
RETAIN_OPAQUE = 'opaque-key'
RETAIN_METADATA = 'metadata'
RETAIN_REPORT = 'report-copy'
RETAIN_GUARD = 'in-flight'
RETAIN_CHANGED = 'value-changed'


class ReportUnavailable(Exception):
    """No input or readable copy exists for the requested report."""

    def __init__(self, key, observed=None, message=None):
        self.key = key
        self.observed = observed
        self.missing_input = True
        if message is None:
            message = 'no stored input or readable copy for %s' % key
        super(ReportUnavailable, self).__init__(message)


class ReportConflict(Exception):
    """The stored input does not match the input recorded in the receipt."""


def _now():
    return (datetime.datetime
            .now(datetime.timezone.utc)
            .replace(tzinfo=None))


def _text(key):
    return key.decode('utf8') if isinstance(key, bytes) else key


def _digest(data):
    if data is None:
        return None
    if not isinstance(data, bytes):
        data = bytes(data)
    return hashlib.sha256(data).hexdigest()


def _key_hash(key):
    return hashlib.sha256(_text(key).encode('utf8')).hexdigest()[:16]


def _is_opaque(key):
    # r:<id> is the per-task revoke flag.  Revoke-all keys, locks and rate
    # limits contain a dot.  Chord bookkeeping is prefixed.
    return key.startswith(('r:', 'chord:')) or '.' in key


def _value_bytes(value):
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    return bytes(value)


def _describe_value(huey, data):
    """Return a diagnostic dict without exposing large payloads."""
    if data is EmptyData:
        return {'state': 'missing', 'error_type': 'EmptyData',
                'error': 'key is not present in storage'}
    try:
        raw = _value_bytes(data)
    except Exception as exc:
        return {'state': 'unreadable', 'error_type': type(exc).__name__,
                'error': str(exc)}
    try:
        value = huey.serializer.deserialize(raw)
    except Exception as exc:
        return {'state': 'unreadable', 'error_type': type(exc).__name__,
                'error': str(exc), 'value_sha256': _digest(raw),
                'value_size': len(raw)}
    return {
        'state': 'readable',
        'value_type': type(value).__name__,
        'value_repr': repr(value)[:300],
        'value_sha256': _digest(raw),
        'value_size': len(raw),
    }


def _walk(task):
    seen = set()
    stack = [task]
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        stack.append(node.on_complete)
        stack.append(node.on_error)
        if node.chord_config is not None:
            stack.append(node.chord_config.callback)


def _strings(obj, seen=None):
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, bytes):
        try:
            yield obj.decode('utf8')
        except UnicodeDecodeError:
            pass
    elif isinstance(obj, dict):
        seen.add(id(obj))
        for key, value in obj.items():
            yield from _strings(key, seen)
            yield from _strings(value, seen)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        seen.add(id(obj))
        for item in obj:
            yield from _strings(item, seen)
    elif hasattr(obj, 'id') and isinstance(getattr(obj, 'id'), str):
        # A Result or Task passed as an argument.
        yield obj.id


def _task_snapshot(task, state):
    record = {
        'task_id': task.id,
        'name': '%s.%s' % (type(task).__module__, type(task).__name__),
        'eta': task.eta.isoformat() if task.eta else None,
        'state': state,
        'args': task.args,
        'kwargs': task.kwargs,
        'on_complete': [],
        'on_error': [],
    }
    for attr in ('on_complete', 'on_error'):
        node = getattr(task, attr)
        seen = set()
        while node is not None and id(node) not in seen:
            seen.add(id(node))
            record[attr].append({
                'task_id': node.id,
                'name': '%s.%s' % (type(node).__module__, type(node).__name__),
                'args': node.args,
                'kwargs': node.kwargs,
            })
            node = getattr(node, attr)
    return record


def _scan_store(huey):
    """Non-destructively read result store, pending queue and schedule."""
    items = {}
    for key, value in huey.storage.result_items().items():
        items[_text(key)] = value

    def deserialize_all(messages, label):
        tasks = []
        for data in messages:
            try:
                tasks.append(huey.deserialize_task(data))
            except Exception:
                logger.warning('Unable to deserialize %s task during '
                               'retention scan.', label, exc_info=True)
        return tasks

    pending = deserialize_all(huey.storage.enqueued_items(), 'pending')
    scheduled = deserialize_all(huey.storage.scheduled_items(), 'scheduled')
    return items, pending, scheduled


def _collect_references(pending, scheduled, explicit=None):
    """Map result key -> reference record for pending / scheduled tasks."""
    refs = {}

    def scan(tasks, state):
        for task in tasks:
            for node in _walk(task):
                for text in _strings((node.args, node.kwargs)):
                    refs.setdefault(text, {
                        'state': state,
                        'task_id': node.id,
                        'task_name': '%s.%s' % (type(node).__module__,
                                                type(node).__name__),
                        'eta': node.eta.isoformat() if node.eta else None,
                    })

    scan(pending, 'pending')
    scan(scheduled, 'scheduled')
    if explicit:
        for key, task_ids in explicit.items():
            if isinstance(task_ids, str):
                task_ids = [task_ids]
            for task_id in task_ids:
                refs.setdefault(_text(key), {
                    'state': 'declared',
                    'task_id': task_id,
                    'task_name': None,
                    'eta': None,
                })
    return refs


def _load_records(huey, items):
    inputs = {}
    reports = {}
    for key, data in items.items():
        if key.startswith(INPUT_PREFIX):
            try:
                record = huey.serializer.deserialize(_value_bytes(data))
            except Exception:
                continue
            if isinstance(record, dict) and record.get('key'):
                inputs[record['key']] = record
        elif key.startswith(REPORT_PREFIX):
            reports[key] = data
    return inputs, reports

def _report_records(huey, report_items):
    records = {}
    for key, data in report_items.items():
        try:
            record = huey.serializer.deserialize(_value_bytes(data))
        except Exception as exc:
            records[key] = {'state': 'unreadable',
                            'error_type': type(exc).__name__,
                            'error': str(exc),
                            'value_sha256': _digest(_value_bytes(data))}
        else:
            if isinstance(record, dict):
                record = dict(record)
                record['state'] = 'readable'
                records[key] = record
            else:
                records[key] = {'state': 'unreadable',
                                'error_type': 'TypeError',
                                'error': 'report value is not a dict',
                                'value_repr': repr(record)[:300]}
    return records


def record_input(huey, key, task, args=None, kwargs=None, report_key=None):
    """
    Record the original input required to recompute ``key``.

    ``task`` may be a registered task name (``module.function``) or a task
    class.  The record is written with ``Huey.put`` (non-result) so it is not
    treated as a volatile task result.
    """
    key = _text(key)
    if not isinstance(task, str):
        task = '%s.%s' % (task.__module__, task.__name__)
    record = {
        'key': key,
        'task': task,
        'args': tuple(args or ()),
        'kwargs': dict(kwargs or {}),
        'report_key': report_key,
        'recorded_at': _now().isoformat(),
    }
    huey.put(INPUT_PREFIX + key, record)
    return record


def get_input(huey, key):
    key = _text(key)
    data = huey.storage.peek_data(INPUT_PREFIX + key)
    if data is EmptyData:
        return None
    try:
        record = huey.serializer.deserialize(_value_bytes(data))
    except Exception:
        return None
    return record if isinstance(record, dict) else None


def record_report(huey, report_key, task, args=None, kwargs=None,
                  result=None, items=None):
    """
    Store a readable report copy and the input needed to recompute it.

    ``items`` maps result keys contained in the report to their values.  This
    is what allows an intermediate result that was already consumed by a
    default ``get()`` to still be reported as a readable copy.
    """
    report_key = _text(report_key)
    if not report_key.startswith(REPORT_PREFIX):
        report_key = REPORT_PREFIX + report_key
    if not isinstance(task, str):
        task = '%s.%s' % (task.__module__, task.__name__)
    record = {
        'report_key': report_key,
        'task': task,
        'args': tuple(args or ()),
        'kwargs': dict(kwargs or {}),
        'result': result,
        'items': dict(items or {}),
        'generated_at': _now().isoformat(),
    }
    huey.put(report_key, record)
    return record


def inspect(huey, keys=None):
    """
    Read-only diagnostic for one or more keys.

    Returns a list of dicts with ``state``, ``error``/``error_type`` and a
    digest or value summary.  Missing keys are reported as such rather than
    being read destructively.
    """
    if keys is None:
        keys = sorted(_scan_store(huey)[0])
    elif isinstance(keys, (str, bytes)):
        keys = [keys]
    accum = []
    for key in keys:
        key = _text(key)
        try:
            data = huey.storage.peek_data(key)
        except Exception as exc:
            accum.append({'key': key, 'state': 'unreadable',
                          'error_type': type(exc).__name__,
                          'error': str(exc)})
            continue
        info = _describe_value(huey, data)
        info['key'] = key
        accum.append(info)
    return accum


class Audit(object):
    def __init__(self, huey, items, refs, pending, scheduled, reports, now,
                 catalog=None, report_keys=(), reservations=()):
        self.huey = huey
        self.items = items
        self.refs = refs
        self.pending = pending
        self.scheduled = scheduled
        self.reports = reports
        self.now = now
        self.catalog = catalog
        self.report_keys = set(report_keys)
        self.reservations = dict(reservations)

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, idx):
        return self.items[idx]

    def summary(self):
        accum = {}
        for item in self.items:
            accum[item['decision']] = accum.get(item['decision'], 0) + 1
        return accum

    def reasons(self):
        accum = {}
        for item in self.items:
            reason = item['reason']
            accum[reason] = accum.get(reason, 0) + 1
        return accum

    def release_keys(self):
        return [item['key'] for item in self.items
                if item['decision'] == RELEASE]

    def retained(self):
        return [item for item in self.items if item['decision'] == RETAIN]

    def to_dict(self):
        return {
            'queue': self.huey.name,
            'generated_at': self.now.isoformat(),
            'summary': self.summary(),
            'reasons': self.reasons(),
            'items': self.items,
            'references': self.refs,
            'scheduled': [_task_snapshot(task, 'scheduled')
                          for task in self.scheduled],
            'pending': [_task_snapshot(task, 'pending')
                        for task in self.pending],
            'reports': self.reports,
        }


def audit(huey, pins=(), known_keys=(), report_keys=(), inputs=None,
          references=None, catalog=None, keep=(), reports_all=False,
          now=None):
    """
    Build an :class:`Audit` without changing storage.

    :param pins: keys that must be retained (for example a report that is
        being read while cleanup runs).
    :param known_keys: additional keys to inspect even if they are no longer
        present (used to report a missing historical input).
    :param report_keys: keys that are known to be historical report results.
        A report with no recorded input is retained and reported as such
        instead of being released or mistaken for a transient read failure.
    :param inputs: additional ``key -> input record`` mappings, for callers
        that keep the input outside Huey storage.
    :param references: optional ``key -> [task_id]`` declarations for tasks
        that read a result without carrying its id in their arguments.
    :param catalog: object with ``input_for(key)`` and optionally
        ``is_report(key)``, used to resolve report input kept outside the
        result store and to identify historical reports.
    :param keep: keys that a previous receipt restored and that must not be
        released again until an operator removes them from the keep-set.
    :param reports_all: when true, every task result with no reference must
        also have a record or input before it may be released.  The default
        is false: only keys identified as reports (``report_keys`` or
        ``catalog.is_report``) require stored input.
    """
    now = now or _now()
    items, pending, scheduled = _scan_store(huey)
    refs = _collect_references(pending, scheduled, references)
    stored_inputs, report_items = _load_records(huey, items)
    if inputs:
        stored_inputs.update({_text(k): v for k, v in inputs.items()})
    reports_known = set(_text(key) for key in report_keys)
    if catalog is not None:
        all_keys = set(items) | reports_known | set(known_keys)
        all_keys.update(getattr(catalog, 'keys', lambda: ())())
        for key in all_keys:
            record = catalog.input_for(_text(key))
            if record is not None:
                stored_inputs.setdefault(_text(key), record)
        if reports_all:
            for key in all_keys:
                if dataset_is_report(catalog, key):
                    reports_known.add(_text(key))
    reports = _report_records(huey, report_items)

    pins = set(_text(key) for key in pins)
    keep = set(_text(key) for key in keep)
    known = set(_text(key) for key in known_keys)
    known.update(stored_inputs)
    known.update(pins)
    known.update(keep)
    known.update(reports_known)
    for record in reports.values():
        known.update(record.get('items') or {})

    # Readable copies contained in report records.
    copies = {}
    for report_key, record in reports.items():
        for key, value in (record.get('items') or {}).items():
            copies.setdefault(_text(key), {
                'report_key': report_key,
                'value': value,
            })

    out = []
    for key in sorted(set(items) | known):
        if key.startswith(META_PREFIX):
            out.append({
                'key': key,
                'key_hash': _key_hash(key),
                'decision': RETAIN,
                'reason': RETAIN_METADATA,
                'state': 'metadata',
            })
            continue
        if key.startswith(REPORT_PREFIX):
            record = reports.get(key, {})
            state = record.get('state', 'unreadable')
            observed = _describe_value(huey, items.get(key, EmptyData))
            entry = {
                'key': key,
                'key_hash': _key_hash(key),
                'decision': RETAIN,
                'reason': RETAIN_REPORT,
                'state': state,
                'observed': observed,
                'report': {
                    'task': record.get('task'),
                    'args': record.get('args'),
                    'kwargs': record.get('kwargs'),
                    'error': record.get('error'),
                    'error_type': record.get('error_type'),
                },
            }
            if state != 'readable':
                entry.update(decision=MISSING_INPUT,
                             reason='report copy is unreadable and has no '
                                    'usable input',
                             missing_input=True, reopenable=False)
            elif not record.get('task'):
                entry.update(decision=MISSING_INPUT,
                             reason='report copy has no stored input',
                             missing_input=True, reopenable=False)
            out.append(entry)
            continue

        data = items.get(key, EmptyData)
        observed = _describe_value(huey, data)
        entry = {
            'key': key,
            'key_hash': _key_hash(key),
            'observed': observed,
        }

        input_record = stored_inputs.get(key)
        if input_record:
            entry['input'] = {
                'task': input_record.get('task'),
                'args': input_record.get('args'),
                'kwargs': input_record.get('kwargs'),
                'report_key': input_record.get('report_key'),
            }
        copy = copies.get(key)
        if copy:
            entry['copy'] = {
                'report_key': copy['report_key'],
                'value_repr': repr(copy['value'])[:300],
            }

        if observed['state'] == 'missing':
            if copy:
                entry.update(decision=ALREADY_GONE,
                             reason='consumed; readable report copy exists',
                             reopenable=True)
            elif input_record:
                entry.update(decision=ALREADY_GONE,
                             reason='consumed; stored input exists',
                             reopenable=True)
            else:
                entry.update(decision=MISSING_INPUT,
                             reason='missing input and no readable copy',
                             reopenable=False,
                             missing_input=True)
            out.append(entry)
            continue
        if observed['state'] == 'unreadable':
            if copy:
                entry.update(decision=UNREADABLE,
                             reason='value unreadable; readable report copy '
                                    'exists',
                             reopenable=True, missing_input=False)
            elif input_record:
                entry.update(decision=UNREADABLE,
                             reason='value unreadable; stored input exists '
                                    'for recomputation',
                             reopenable=True, missing_input=False)
            else:
                entry.update(decision=MISSING_INPUT,
                             reason='value unreadable and no stored input',
                             reopenable=False, missing_input=True)
            out.append(entry)
            continue

        if key in refs:
            ref = refs[key]
            entry.update(
                decision=RETAIN,
                reason=(RETAIN_SCHEDULED if ref['state'] in
                        ('scheduled', 'declared') else RETAIN_PENDING),
                dependent_task_id=ref['task_id'],
                dependent_task_name=ref['task_name'],
                dependent_state=ref['state'],
                dependent_eta=ref['eta'])
        elif key in pins:
            entry.update(decision=RETAIN, reason=RETAIN_PINNED)
        elif key in keep:
            entry.update(decision=RETAIN, reason='kept by rollback receipt')
        elif key in reports_known:
            if input_record:
                entry.update(decision=RELEASE,
                             reason='report with stored input')
            else:
                entry.update(decision=MISSING_INPUT,
                             reason='report with no stored input; retained '
                                    'because its output cannot be recomputed',
                             missing_input=True, reopenable=False)
        elif _is_opaque(key):
            entry.update(decision=RETAIN, reason=RETAIN_OPAQUE)
        elif reports_all and not input_record:
            entry.update(decision=MISSING_INPUT,
                         reason='no stored input; result held rather than '
                                'discarded',
                         missing_input=True, reopenable=False)
        else:
            entry.update(decision=RELEASE, reason='no references')
        out.append(entry)

    return Audit(huey, out, refs, pending, scheduled, reports, now, catalog,
                 reports_known, reservations=refs)


def reservation_keys(audit_obj):
    """
    Keys protected by a reservation seen at audit time.

    A task that is temporarily revoked disappears from the live schedule, so
    ``apply`` must also consult this snapshot.  Otherwise a cancellation
    between audit and commit would allow the input to be deleted, and the
    restored reservation would find nothing.
    """
    return dict(getattr(audit_obj, 'reservations', {}))


def dataset_is_report(catalog, key):
    fn = getattr(catalog, 'is_report', None)
    if fn is None:
        return False
    try:
        return bool(fn(_text(key)))
    except Exception:
        logger.warning('Catalog failed to classify %s.', key, exc_info=True)
        return False


def _scheduled_evidence(tasks):
    out = []
    for task in tasks:
        for node in _walk(task):
            out.append(_task_snapshot(node, 'scheduled'))
    return out


def apply(huey, audit_obj, receipt_id=None, guard=None, now=None):
    """
    Commit an :class:`Audit`: delete its ``release`` entries and store a
    receipt.

    The operation is two-phase.  First every candidate is re-validated against
    storage and pending/scheduled references.  A quarantine copy is then
    written for each candidate.  Before the value is deleted the schedule is
    re-read one final time, so a reservation that was cancelled and restored
    while the cleanup was being prepared is seen and its input is kept.

    :param guard: optional callable; when it returns true, deletion is
        deferred.
    :param receipt_id: optional id; defaults to a uuid hex.
    :return: receipt dict, retrievable with :func:`load_receipt`.
    """
    if not isinstance(audit_obj, Audit):
        raise TypeError('apply() requires an Audit from audit()')
    now = now or _now()
    receipt_id = receipt_id or uuid.uuid4().hex

    # Phase 1: re-validate.  A task may have become due since the audit.
    _, pending, scheduled = _scan_store(huey)
    refs = _collect_references(pending, scheduled)
    refs.update({k: v for k, v in audit_obj.refs.items()
                 if k not in refs})
    # A task revoked after the audit is no longer in the schedule, but its
    # input must survive a restore.  Keep the audit-time reservation too.
    refs.update({k: v for k, v in getattr(audit_obj, 'reservations',
                                          {}).items()
                 if k not in refs})

    candidates = []
    outcomes = []
    for item in audit_obj.items:
        entry = dict(item)
        if entry['decision'] != RELEASE:
            entry['outcome'] = entry['decision']
            outcomes.append(entry)
            continue
        if (_is_opaque(entry['key']) or
                entry['key'].startswith((META_PREFIX, REPORT_PREFIX))):
            # A hand-edited audit must never be able to remove metadata,
            # report copies, quarantine or receipt data.
            entry['outcome'] = RETAIN
            entry['reason'] = 'protected key'
            outcomes.append(entry)
            continue
        if guard is not None and guard():
            entry['outcome'] = RETAIN_GUARD
            outcomes.append(entry)
            continue
        ref = refs.get(entry['key'])
        if ref:
            entry['outcome'] = RETAIN_SCHEDULED
            entry['dependent_task_id'] = ref['task_id']
            entry['dependent_state'] = ref['state']
            outcomes.append(entry)
            continue

        data = huey.storage.peek_data(entry['key'])
        if data is EmptyData:
            entry['outcome'] = 'missing'
            outcomes.append(entry)
            continue
        raw = _value_bytes(data)
        if _digest(raw) != entry['observed'].get('value_sha256'):
            entry['outcome'] = RETAIN_CHANGED
            outcomes.append(entry)
            continue

        quarantine_key = (QUARANTINE_PREFIX + receipt_id + ':' +
                          _key_hash(entry['key']))
        huey.put(quarantine_key, {'key': entry['key'], 'value': raw,
                                  'sha256': _digest(raw)})
        entry['quarantine_key'] = quarantine_key
        entry['outcome'] = 'prepared'
        candidates.append((entry, raw))
        outcomes.append(entry)

    # A catalog may have learned about a report since the audit.  Re-check
    # every candidate and hold anything that cannot be recomputed.
    for entry, _ in candidates:
        if (get_input(huey, entry['key']) is None and
                _catalog_input(audit_obj, entry['key']) is None and
                _is_report_for(audit_obj, entry['key'], entry)):
            entry['outcome'] = MISSING_INPUT
            entry['reason'] = entry.get('reason') or (
                'no stored input; retained because it cannot be recomputed')

    # Phase 2: commit.  Re-read the schedule once more; if anything is now
    # referenced, keep its input.
    _, commit_pending, commit_scheduled = _scan_store(huey)
    commit_refs = _collect_references(commit_pending, commit_scheduled)
    commit_refs.update({k: v for k, v in audit_obj.refs.items()
                        if k not in commit_refs})
    commit_refs.update({k: v for k, v in getattr(audit_obj, 'reservations',
                                                 {}).items()
                        if k not in commit_refs})
    if guard is not None and guard():
        for entry, _ in candidates:
            entry['outcome'] = RETAIN_GUARD

    released = []
    quarantine = {}
    unused_quarantine = []
    for entry, _ in candidates:
        if entry['outcome'] != 'prepared':
            unused_quarantine.append(entry['quarantine_key'])
            continue
        key = entry['key']
        ref = commit_refs.get(key)
        if ref:
            entry['outcome'] = RETAIN_SCHEDULED
            entry['dependent_task_id'] = ref['task_id']
            entry['dependent_state'] = ref['state']
            unused_quarantine.append(entry['quarantine_key'])
            continue
        if not huey.storage.has_data_for_key(key):
            entry['outcome'] = 'missing'
            unused_quarantine.append(entry['quarantine_key'])
            continue
        if not huey.storage.delete_data(key):
            entry['outcome'] = 'missing'
            unused_quarantine.append(entry['quarantine_key'])
            continue
        entry['outcome'] = RELEASE
        released.append(key)
        quarantine[key] = entry['quarantine_key']

    # Prepared-but-retained entries do not need their copy; leaving them
    # would make the result store grow on every audit cycle.
    for quarantine_key in unused_quarantine:
        if quarantine_key not in quarantine.values():
            huey.delete(quarantine_key)

    receipt = {
        'receipt_id': receipt_id,
        'queue': huey.name,
        'audit_at': audit_obj.now.isoformat(),
        'applied_at': now.isoformat(),
        'summary': _outcome_summary(outcomes),
        'released': released,
        'quarantine': quarantine,
        'items': outcomes,
        'references': commit_refs,
        'scheduled': _scheduled_evidence(commit_scheduled),
        'pending': _scheduled_evidence(commit_pending),
        'rollback': None,
    }
    huey.put(RECEIPT_PREFIX + receipt_id, receipt)
    return receipt


def _catalog_input(audit_obj, key):
    catalog = getattr(audit_obj, 'catalog', None)
    if catalog is None:
        return None
    fn = getattr(catalog, 'input_for', None)
    if fn is None:
        return None
    try:
        return fn(_text(key))
    except Exception:
        logger.warning('Catalog failed to resolve input for %s.', key,
                       exc_info=True)
        return None


def _is_report_for(audit_obj, key, entry):
    if key in audit_obj.report_keys:
        return True
    if entry.get('reason') == 'report with stored input':
        return True
    catalog = getattr(audit_obj, 'catalog', None)
    if catalog is None:
        return False
    return dataset_is_report(catalog, key)


def _outcome_summary(items):
    accum = {}
    for item in items:
        outcome = item['outcome']
        accum[outcome] = accum.get(outcome, 0) + 1
    return accum


def load_receipt(huey, receipt_id):
    data = huey.storage.peek_data(RECEIPT_PREFIX + receipt_id)
    if data is EmptyData:
        raise KeyError('receipt %s is not present' % receipt_id)
    return huey.serializer.deserialize(_value_bytes(data))


def list_receipts(huey):
    items, _, _ = _scan_store(huey)
    out = {}
    for key, data in items.items():
        if key.startswith(RECEIPT_PREFIX):
            try:
                out[key[len(RECEIPT_PREFIX):]] = (
                    huey.serializer.deserialize(_value_bytes(data)))
            except Exception:
                logger.warning('Unable to read receipt %s.', key,
                               exc_info=True)
    return out


def rollback(huey, receipt_id, now=None):
    """
    Restore the values deleted by :func:`apply`, then re-audit.

    The updated receipt contains ``restored``, ``unrestorable`` and
    ``cannot_release``.  ``cannot_release`` lists restored keys that the
    post-rollback audit still will not release, with the reason and dependent
    task recorded.
    """
    now = now or _now()
    receipt = load_receipt(huey, receipt_id)
    restored = []
    unrestorable = []

    for key in receipt.get('released', []):
        quarantine_key = receipt.get('quarantine', {}).get(key)
        if not quarantine_key:
            unrestorable.append({'key': key, 'reason': 'no quarantine key'})
            continue
        data = huey.storage.peek_data(quarantine_key)
        if data is EmptyData:
            unrestorable.append({'key': key, 'reason': 'quarantine missing'})
            continue
        record = huey.serializer.deserialize(_value_bytes(data))
        if not isinstance(record, dict) or 'value' not in record:
            unrestorable.append({'key': key, 'reason': 'quarantine corrupt'})
            continue
        if huey.storage.has_data_for_key(key):
            unrestorable.append({'key': key, 'reason': 'key already present'})
            continue
        huey.storage.put_data(key, record['value'], is_result=True)
        restored.append(key)

    post = audit(huey)
    cannot_release = []
    for item in post:
        if item['key'] in receipt.get('released', []):
            if item['decision'] != RELEASE:
                cannot_release.append({
                    'key': item['key'],
                    'decision': item['decision'],
                    'reason': item['reason'],
                    'dependent_task_id': item.get('dependent_task_id'),
                })

    receipt = dict(receipt)
    receipt['rollback'] = {
        'rolled_back_at': now.isoformat(),
        'restored': restored,
        'unrestorable': unrestorable,
        'cannot_release': cannot_release,
        'summary': post.summary(),
        'reasons': post.reasons(),
    }
    huey.put(RECEIPT_PREFIX + receipt_id, receipt)
    return receipt


def _resolve_task(huey, record):
    name = record.get('task')
    if not name:
        raise ReportUnavailable(record.get('key'), message='input has no task')
    try:
        task_class = huey._registry.string_to_task(name)
    except Exception:
        raise ReportUnavailable(
            record.get('key'),
            message='task %s is not registered' % name)
    return task_class(tuple(record.get('args') or ()),
                      dict(record.get('kwargs') or {}),
                      id=record.get('key'))


def reopen(huey, key, receipt=None, promote=True, catalog=None):
    """
    Recompute a result from its recorded input.

    Returns a dict with ``key``, ``value``, ``input`` and ``matches_report``.
    The recomputed value is written back to the result store when ``promote``
    is true.  Raises :class:`ReportUnavailable` with the actual observed state
    when no input exists.
    """
    key = _text(key)
    record = get_input(huey, key)
    if record is None and receipt is not None:
        for item in receipt.get('items', []):
            if item.get('key') == key and item.get('input'):
                record = dict(item['input'], key=key)
                break
    if record is None and catalog is not None:
        fn = getattr(catalog, 'input_for', None)
        if fn is not None:
            record = fn(key)
    if record is None:
        observed = inspect(huey, [key])[0]
        raise ReportUnavailable(key, observed=observed)

    task = _resolve_task(huey, record)
    report_key = record.get('report_key')
    if not report_key:
        lookup = getattr(catalog, 'report_key_for', None) if catalog else None
        if lookup is not None:
            report_key = lookup(key)
    report_value = None
    if report_key:
        data = huey.storage.peek_data(report_key)
        if data is not EmptyData:
            try:
                report_value = huey.serializer.deserialize(
                    _value_bytes(data))
            except Exception:
                report_value = None

    # Prefer a non-destructive read: an existing readable result must not be
    # consumed merely to verify that a report can be reopened.
    previous = inspect(huey, [key])[0]
    value = task.execute()
    if promote:
        huey.put_result(key, value)
    return {
        'key': key,
        'value': value,
        'input': {'task': record.get('task'),
                  'args': record.get('args'),
                  'kwargs': record.get('kwargs')},
        'observed_before': previous,
        'matches_report': (report_value is not None and
                           isinstance(report_value, dict) and
                           report_value.get('result') == value),
    }


def reopen_report(huey, report_key):
    """
    Recompute a report from the input stored in its report record.

    The refreshed result is written back into the report copy.  Missing or
    corrupt report data is reported with the actual read result.
    """
    report_key = _text(report_key)
    if not report_key.startswith(REPORT_PREFIX):
        report_key = REPORT_PREFIX + report_key
    data = huey.storage.peek_data(report_key)
    if data is EmptyData:
        observed = inspect(huey, [report_key])[0]
        raise ReportUnavailable(report_key, observed=observed)
    try:
        record = huey.serializer.deserialize(_value_bytes(data))
    except Exception as exc:
        raise ReportUnavailable(
            report_key,
            observed={'state': 'unreadable', 'error_type': type(exc).__name__,
                      'error': str(exc), 'key': report_key})
    if not isinstance(record, dict) or not record.get('task'):
        raise ReportUnavailable(report_key,
                                observed={'state': 'unreadable',
                                          'error_type': 'TypeError',
                                          'error': 'report has no input',
                                          'key': report_key})

    task = _resolve_task(huey, {
        'key': report_key,
        'task': record.get('task'),
        'args': record.get('args'),
        'kwargs': record.get('kwargs'),
    })
    value = task.execute()
    updated = dict(record)
    updated['result'] = value
    updated['reopened_at'] = _now().isoformat()
    huey.put(report_key, updated)
    return {
        'report_key': report_key,
        'value': value,
        'input': {'task': record.get('task'),
                  'args': record.get('args'),
                  'kwargs': record.get('kwargs')},
        'matches_previous': record.get('result') == value,
    }


def receipt_to_json(receipt):
    return json.dumps(receipt, indent=2, sort_keys=True, default=repr)


def verify(huey, receipt_id, reopen_key=None, catalog=None):
    """
    Produce the evidence an on-call reviewer needs after a cleanup.

    Returns a dict with:

    ``reopened``
        The result of :func:`reopen` for ``reopen_key`` (or every key the
        receipt says is reopenable), including the input used.
    ``scheduled_results``
        For each scheduled task in the receipt, whether its referenced
        results are still readable.  Values are read with ``peek_data`` only.
    ``retention``
        The receipt's retention basis: every released or retained key, its
        reason, and the dependent task id where applicable.
    ``rollback``
        The rollback evidence stored on the receipt, if any.
    """
    receipt = load_receipt(huey, receipt_id)
    keys = []
    if reopen_key is not None:
        keys = [_text(reopen_key)]
    else:
        keys = [item['key'] for item in receipt.get('items', [])
                if item.get('reopenable')]
        for key, values in (receipt.get('references') or {}).items():
            if values.get('state') != 'scheduled':
                keys.append(_text(key))

    reopened = []
    for key in keys:
        try:
            reopened.append(reopen(huey, key, receipt=receipt,
                                   promote=False, catalog=catalog))
        except ReportUnavailable as exc:
            reopened.append({'key': key, 'unavailable': True,
                             'observed': exc.observed})

    scheduled_results = []
    for task in receipt.get('scheduled', []):
        refs = []
        for text in _strings((task.get('args'), task.get('kwargs'))):
            info = inspect(huey, [text])[0]
            refs.append({'key': text, 'state': info['state'],
                         'value_repr': info.get('value_repr')})
        scheduled_results.append({
            'task_id': task.get('task_id'),
            'task_name': task.get('name'),
            'eta': task.get('eta'),
            'results': refs,
        })

    retention = []
    for item in receipt.get('items', []):
        retention.append({
            'key': item['key'],
            'decision': item.get('decision'),
            'outcome': item.get('outcome'),
            'reason': item.get('reason'),
            'dependent_task_id': item.get('dependent_task_id'),
            'reopenable': item.get('reopenable'),
        })

    return {
        'receipt_id': receipt_id,
        'reopened': reopened,
        'scheduled_results': scheduled_results,
        'retention': retention,
        'rollback': receipt.get('rollback'),
    }
