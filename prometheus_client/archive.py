"""Immutable intake archive and signed daily reports.

The archive is meant for a reporting service that receives Prometheus text
snapshots over an unreliable channel, then publishes a daily report from them
some time later. It keeps the three facts a report must be reopenable with
apart:

Content
    Every received file is stored byte-for-byte under its SHA-256 in ``blobs/``.
    Identical bytes are stored once.

Batch identity
    A batch is the true source batch id, not a file name. A resent file
    (identical bytes) is a duplicate. Different bytes under the same batch
    id, or under a file name that another station also used, are not merged
    silently: they stay as a *pending correction* until explicitly approved.
    Files from different stations keep separate batch ids even when their
    file names collide.

Report revisions
    Reports are append-only, immutable revisions. A revision records the exact
    batch ids and content hashes, the sampling basis, the statistics derived
    from them, citations, and the time it was signed. Any earlier revision
    can be reopened from the archive alone, even after later corrections or
    late arrivals changed the current one.

Crash and retry behaviour
    ``take_snapshot`` first writes a draft. If an identical draft is still
    present on retry, it reuses that draft's issue time, so the retry signs
    the same revision instead of inventing a new one. The revision file is
    written before the per-day index is replaced. A crash between those two
    steps leaves an unreferenced revision that the next attempt recognises by
    its signature and simply publishes. A crash before that step leaves the
    previous revision visible and untouched. Retrying therefore never
    re-applies input facts that the previous attempt already recorded, and
    a visible revision's statistics, inputs and citations always come from
    the same draft.

Replay
    Each day has its own index and every revision stores per-statistic
    before/after only when the value changed. Replaying a day's archive
    therefore yields the real deltas, and preparing a supplement for one day
    does not touch any other day's files.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import threading
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

SCHEMA = 1
BLOBS_DIR = 'blobs'
BATCHES_DIR = 'batches'
REPORTS_DIR = 'reports'
INDEX_NAME = 'index.json'
LOCK_NAME = '.archive.lock'

VERIFIED = 'verified'
SCRAPE_ONLY = 'scrape_only'

try:  # POSIX advisory locking; a no-op fallback keeps tests portable.
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - Windows
    fcntl = None


def canonical(value: Any) -> bytes:
    """Stable UTF-8 JSON bytes for hashing and storage."""
    return json.dumps(
        value, sort_keys=True, separators=(',', ':'), allow_nan=False,
        ensure_ascii=False,
    ).encode('utf-8')


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical(value))


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def day_of(timestamp: float) -> str:
    """Local calendar day of a unix timestamp, as ``YYYY-MM-DD``."""
    return dt.datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d')


def week_of(day: str) -> str:
    """The ISO week containing ``day``. Used only to bound replay scans."""
    year, month, date = (int(part) for part in day.split('-'))
    return dt.date(year, month, date).strftime('%G-W%V')


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _fsync_dir(path: str) -> None:
    if os.name == 'nt':
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: str, data: bytes) -> None:
    """Replace ``path`` with ``data`` without ever exposing a partial file."""
    directory = os.path.dirname(path) or '.'
    _ensure_dir(directory)
    tmp = f'{path}.{os.getpid()}.{threading.current_thread().ident}.tmp'
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(directory)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        raise


def read_json(path: str) -> Optional[Any]:
    try:
        with open(path, 'rb') as f:
            return json.loads(f.read().decode('utf-8'))
    except FileNotFoundError:
        return None


class ArchiveBusy(RuntimeError):
    """Another process holds the archive write lock."""


class ArchiveLock:
    """Reentrant, process-wide exclusive lock for catalogue updates.

    Readers never take it; every catalogue file is replaced atomically, so a
    reader sees one whole old catalogue or one whole new one.
    """

    _local = threading.RLock()

    def __init__(self, root: str) -> None:
        self._path = os.path.join(root, LOCK_NAME)
        self._fh = None
        self._depth = 0

    def __enter__(self) -> 'ArchiveLock':
        self._local.acquire()
        self._depth += 1
        if self._depth == 1:
            _ensure_dir(os.path.dirname(self._path) or '.')
            self._fh = open(self._path, 'a+b')
            if fcntl is not None:
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self._fh.close()
                    self._fh = None
                    self._depth = 0
                    self._local.release()
                    raise ArchiveBusy(f'archive is locked: {self._path}')
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._depth -= 1
        if self._depth == 0 and self._fh is not None:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        self._local.release()


def _normalise_labels(labels: Mapping[str, Any]) -> Dict[str, str]:
    return {str(k): str(v) for k, v in labels.items()}


def _labels_key(labels: Mapping[str, str]) -> Tuple[Tuple[str, str], ...]:
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


class Receipt:
    """What the archive did with one received file.

    ``status`` is one of:

    ``new``
        First copy of this content; a batch record was created.
    ``duplicate``
        Exactly these bytes are already the effective content of this batch
        (a resend, including a resend of an already approved correction).
    ``conflict``
        The batch already has different effective content. The incoming
        bytes were stored by content hash but remain a pending correction
        until explicitly approved. They are never merged into statistics.
    """

    def __init__(self, status: str, batch_id: str, content_hash: str,
                 source_name: str, existing_hash: Optional[str] = None) -> None:
        self.status = status
        self.batch_id = batch_id
        self.content_hash = content_hash
        self.source_name = source_name
        self.existing_hash = existing_hash

    def __repr__(self) -> str:
        return (f'Receipt({self.status!r}, batch_id={self.batch_id!r}, '
                f'content_hash={self.content_hash!r})')


class Archive:
    """Content-addressed intake plus batch identity resolution."""

    def __init__(self, root: str) -> None:
        self.root = os.path.abspath(root)
        for name in (BLOBS_DIR, BATCHES_DIR, REPORTS_DIR):
            _ensure_dir(os.path.join(self.root, name))
        self._lock = ArchiveLock(self.root)
        self._batches_path = os.path.join(self.root, BATCHES_DIR, INDEX_NAME)

    # -- storage -----------------------------------------------------------
    def _batch_path(self, content_hash: str) -> str:
        return os.path.join(self.root, BLOBS_DIR, content_hash)

    def _store_blob(self, data: bytes) -> str:
        content_hash = sha256_bytes(data)
        if not os.path.exists(self._batch_path(content_hash)):
            atomic_write(self._batch_path(content_hash), data)
        return content_hash

    def _batches(self) -> Dict[str, Dict[str, Any]]:
        value = read_json(self._batches_path)
        return value or {}

    def _save_batches(self, batches: Dict[str, Dict[str, Any]]) -> None:
        atomic_write(self._batches_path, canonical(batches))

    def blob(self, content_hash: str) -> bytes:
        with open(self._batch_path(content_hash), 'rb') as f:
            return f.read()

    def batch(self, batch_id: str) -> Dict[str, Any]:
        return self._batches()[batch_id]

    def pending(self) -> Dict[str, Dict[str, Any]]:
        return {bid: rec['pending'] for bid, rec in self._batches().items()
                if rec.get('pending')}

    # -- intake ------------------------------------------------------------
    @staticmethod
    def _default_batch_id(source_name: str) -> str:
        head, _, tail = source_name.replace(os.sep, '/').rpartition('/')
        station = head.strip('/') or 'unknown'
        return f'{station}/{tail}'

    def ingest(self, data: bytes, source_name: str, batch_id: Optional[str] = None,
               received_at: Optional[float] = None) -> Receipt:
        """Archive one received file.

        ``batch_id`` should be the true source batch id. When it is omitted, a
        stable id is derived from the station part of ``source_name`` plus the
        file name, which keeps same-named files from different stations apart.
        Neither arrival order nor wall-clock time is used to identify a batch.

        ``received_at`` is when the file reached the archive. It only decides
        whether a verified sample is late; it never changes a sample's
        business day.
        """
        source_name = str(source_name).replace(os.sep, '/')
        content_hash = self._store_blob(data)
        batch_id = str(batch_id) if batch_id is not None else self._default_batch_id(source_name)
        received_day = day_of(received_at if received_at is not None else dt.datetime.now().timestamp())

        with self._lock:
            batches = self._batches()
            record = batches.get(batch_id)
            if record is None:
                batches[batch_id] = {
                    'batch_id': batch_id,
                    'source_names': [source_name],
                    'original': content_hash,
                    'content': content_hash,
                    'received': [content_hash],
                    'corrections': [],
                    'pending': None,
                    'first_seen_day': received_day,
                }
                self._save_batches(batches)
                return Receipt('new', batch_id, content_hash, source_name)

            if content_hash == record['content']:
                return Receipt('duplicate', batch_id, content_hash, source_name)

            pending = record.get('pending')
            if pending and pending['content_hash'] == content_hash:
                # A repeated unapproved resend is still a conflict, but it
                # must not create another pending candidate.
                if source_name not in pending['source_names']:
                    pending['source_names'].append(source_name)
                    self._save_batches(batches)
                return Receipt('conflict', batch_id, content_hash, source_name,
                               existing_hash=record['content'])

            record['pending'] = {
                'content_hash': content_hash,
                'source_names': [source_name],
                'first_seen_day': received_day,
            }
            if content_hash not in record['received']:
                record['received'].append(content_hash)
            if source_name not in record['source_names']:
                record['source_names'].append(source_name)
            self._save_batches(batches)
            return Receipt('conflict', batch_id, content_hash, source_name,
                           existing_hash=record['content'])

    def approve_correction(self, batch_id: str) -> Dict[str, Any]:
        """Approve the currently pending correction for ``batch_id``.

        Approval makes the corrected text the effective content. Later
        report revisions use it; earlier signed revisions keep the bytes
        they recorded. Approval is explicit: an unapproved pending correction
        can never leak into confirmed statistics.
        """
        with self._lock:
            batches = self._batches()
            record = batches[batch_id]
            pending = record.get('pending')
            if not pending:
                raise KeyError(f'{batch_id} has no pending correction')
            content_hash = pending['content_hash']
            if content_hash not in record['corrections']:
                record['corrections'].append(content_hash)
            record['content'] = content_hash
            record['pending'] = None
            if record['original'] is None:
                record['original'] = content_hash
            self._save_batches(batches)
            return dict(record)

    def effective_content(self, batch_id: str) -> str:
        return self.batch(batch_id)['content']

    def history(self, batch_id: str) -> List[str]:
        """All content hashes ever received for a batch, in arrival order."""
        return list(self.batch(batch_id)['received'])


class Observed:
    """A captured value and the time it is allowed to describe.

    ``basis`` is ``verified`` when the sender supplied the real sampling time,
    or ``scrape_only`` when only the collection time is known. Scrape-only
    observations are retained for audit but never treated as belonging to a
    confirmed business day.
    """

    __slots__ = ('name', 'labels', 'value', 'timestamp', 'basis',
                 'batch_id', 'content_hash', 'source_name')

    def __init__(self, name: str, labels: Mapping[str, Any], value: float,
                 timestamp: Optional[float], basis: str, batch_id: str,
                 content_hash: str, source_name: str) -> None:
        self.name = str(name)
        self.labels = _normalise_labels(labels)
        self.value = float(value)
        self.timestamp = None if timestamp is None else float(timestamp)
        self.basis = basis
        self.batch_id = batch_id
        self.content_hash = content_hash
        self.source_name = source_name

    @property
    def key(self) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
        return (self.name, _labels_key(self.labels))

    @property
    def citation(self) -> str:
        return f'{self.batch_id}#sha256:{self.content_hash}/{self.source_name}'

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f'Observed({self.name!r}, {self.labels!r}, {self.value!r}, '
                f'{self.timestamp!r}, basis={self.basis!r})')


_SAMPLING_KEYS = ('basis', 'timestamp', 'sampled_at', 'sample_time', 'sample_times')


def _is_sampling_leaf(entry: Mapping[str, Any]) -> bool:
    return any(key in entry for key in _SAMPLING_KEYS)


def _iter_sampling(entries: Any, prefix: Tuple[str, ...] = ()) -> Iterator[Tuple[Tuple[str, ...], Mapping[str, Any]]]:
    """Yield ``(path, entry)`` from flat or nested sampling declarations.

    Accepted shapes::

        [{'name': 'cpu', 'basis': 'verified', 'timestamp': 1700000000.0}]
        {'cpu': {'basis': 'verified', 'timestamp': 1700000000.0}}
        {'cpu': {'machine': {'timestamp': 1700000000.0}}}
        {'cpu': 1700000000.0}

    ``*`` may be used for the metric name. Every element after the metric
    name matches a label name.
    """
    if isinstance(entries, list):
        for entry in entries:
            yield from _iter_sampling(entry, prefix)
        return
    if isinstance(entries, Mapping):
        if 'name' in entries and _is_sampling_leaf(entries):
            basis = {k: v for k, v in entries.items() if k != 'name'}
            yield (str(entries['name']),), basis
            return
        if prefix and _is_sampling_leaf(entries):
            yield prefix, entries
            return
        for key, value in entries.items():
            yield from _iter_sampling(value, prefix + (str(key),))
        return
    if isinstance(entries, (int, float)) and not isinstance(entries, bool):  # type: ignore[arg-type]
        yield prefix, {'timestamp': float(entries)}


def _match_sampling(entries: Mapping[Tuple[str, ...], Mapping[str, Any]],
                    name: str, labels: Mapping[str, str]) -> Optional[Mapping[str, Any]]:
    candidates = [prefix for prefix in entries
                  if prefix and prefix[0] in (name, '*')]
    if not candidates:
        return None

    def score(prefix: Tuple[str, ...]) -> Tuple[int, int, int]:
        specific = 1 if prefix[0] == name else 0
        matched = sum(1 for part in prefix[1:] if part in labels)
        return (specific, matched, len(prefix))

    best = max(candidates, key=score)
    return entries[best]


def _sampling_time(entry: Mapping[str, Any], labels: Mapping[str, str]) -> Tuple[str, Optional[float]]:
    basis = str(entry.get('basis', VERIFIED))
    timestamp = entry.get('timestamp', entry.get('sampled_at', entry.get('sample_time')))
    sample_times = entry.get('sample_times')
    if sample_times is not None:
        if isinstance(sample_times, Mapping):
            for key, value in sample_times.items():
                if key in labels.values() or key in labels:
                    timestamp = value
                    break
        else:
            timestamp = sample_times
    return basis, (None if timestamp is None else float(timestamp))


def observations(archive: Archive, batch_id: str, sampling: Any = None,
                 content_hash: Optional[str] = None,
                 source_name: Optional[str] = None) -> Iterator[Observed]:
    """Read an archived exposition file as a stream of observed samples.

    The report supplies ``sampling`` to distinguish real sample times from
    capture times. Without it every sample is ``scrape_only`` and therefore
    pending verification.
    """
    from .openmetrics.parser import text_string_to_metric_families as om_parse
    from .parser import text_string_to_metric_families

    record = archive.batch(batch_id)
    content_hash = content_hash or record['content']
    source_name = source_name or record['source_names'][0]
    text = archive.blob(content_hash).decode('utf-8')
    entries = {path: entry for path, entry in _iter_sampling(sampling)} if sampling is not None else {}

    try:
        families = list(text_string_to_metric_families(text))
    except Exception:
        families = list(om_parse(text))

    for family in families:
        for sample in family.samples:
            labels = dict(sample.labels)
            entry = _match_sampling(entries, sample.name, labels)
            if entry is None:
                basis, timestamp = SCRAPE_ONLY, (None if sample.timestamp is None else float(sample.timestamp))
            else:
                basis, timestamp = _sampling_time(entry, labels)
                if timestamp is None and sample.timestamp is not None:
                    timestamp = float(sample.timestamp)
                    basis = SCRAPE_ONLY
            yield Observed(sample.name, labels, sample.value, timestamp, basis,
                           batch_id, content_hash, source_name)


def _summary_for_day(day: str, batch_ids: Sequence[str], sampling: Any,
                     approved_late: Sequence[str], archive: Archive) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Compute ``(statistics, pending)`` for one business day.

    A verified sample is only counted when its own sampling day equals
    ``day``. A verified sample whose day differs is retained as pending on
    this day's report so its existence is not hidden, but it never contributes
    to this day's totals and never affects another day's files. Late batches
    are approved per day; approval only lets facts belonging to that day
    enter.
    """
    batches = archive._batches()
    missing = [bid for bid in batch_ids if bid not in batches]
    if missing:
        raise KeyError(f'batches not archived: {sorted(missing)}')

    statistics: Dict[str, Dict[str, Any]] = {}
    pending: List[Dict[str, Any]] = []
    seen: set = set()
    approved = set(approved_late)

    for batch_id in batch_ids:
        record = batches[batch_id]
        first_seen = record.get('first_seen_day')
        content_hash = record['content']
        source_name = record['source_names'][0]
        for observed in observations(archive, batch_id, sampling, content_hash, source_name):
            dedupe = (observed.name, _labels_key(observed.labels), observed.content_hash)
            if dedupe in seen:
                continue
            seen.add(dedupe)

            if observed.basis != VERIFIED or observed.timestamp is None:
                pending.append({
                    'name': observed.name,
                    'labels': observed.labels,
                    'value': observed.value,
                    'basis': observed.basis,
                    'reason': ('sampling time unverified; only a capture time is known'
                               if observed.timestamp is not None else
                               'no sampling or capture time recorded'),
                    'provisional_day': (day_of(observed.timestamp)
                                        if observed.timestamp is not None else None),
                    'batch': batch_id,
                    'content_hash': observed.content_hash,
                    'source_name': observed.source_name,
                    'citation': observed.citation,
                })
                continue

            business_day = day_of(observed.timestamp)
            if business_day != day:
                pending.append({
                    'name': observed.name,
                    'labels': observed.labels,
                    'value': observed.value,
                    'basis': observed.basis,
                    'reason': f'verified sampling day is {business_day}',
                    'provisional_day': business_day,
                    'batch': batch_id,
                    'content_hash': observed.content_hash,
                    'source_name': observed.source_name,
                    'citation': observed.citation,
                })
                continue

            if first_seen and first_seen > day and batch_id not in approved:
                pending.append({
                    'name': observed.name,
                    'labels': observed.labels,
                    'value': observed.value,
                    'basis': observed.basis,
                    'reason': (f'batch arrived on {first_seen}, after the sampling day; '
                               'late batch not approved for this day\'s later revision'),
                    'provisional_day': business_day,
                    'batch': batch_id,
                    'content_hash': observed.content_hash,
                    'source_name': observed.source_name,
                    'citation': observed.citation,
                })
                continue

            entry = statistics.setdefault(observed.name, {
                'value': 0.0,
                'samples': 0,
                'basis': VERIFIED,
                'citations': [],
            })
            entry['value'] += observed.value
            entry['samples'] += 1
            entry['denominator'] = entry['samples']
            if observed.citation not in entry['citations']:
                entry['citations'].append(observed.citation)

    return statistics, sorted(pending, key=lambda p: (p['name'], p['batch'], p['content_hash']))


class ReportArchive:
    """Signed daily reports built on an :class:`Archive`.

    Each day owns a directory and an index. Taking a snapshot for one day
    writes only that day's files, so adding a supplement never rewrites
    unrelated dates; a full-archive replay only walks the day directories
    that actually exist.
    """

    def __init__(self, archive: Archive) -> None:
        self.archive = archive
        self._root = os.path.join(archive.root, REPORTS_DIR)

    # -- paths -------------------------------------------------------------
    def _day_dir(self, day: str) -> str:
        return os.path.join(self._root, day)

    def _index_path(self, day: str) -> str:
        return os.path.join(self._day_dir(day), INDEX_NAME)

    def _revision_path(self, day: str, revision: int) -> str:
        return os.path.join(self._day_dir(day), f'{revision:04d}.json')

    def _draft_path(self, day: str) -> str:
        return os.path.join(self._day_dir(day), 'draft.json')

    def _index(self, day: str) -> Dict[str, Any]:
        value = read_json(self._index_path(day))
        if value is None:
            return {'schema': SCHEMA, 'kind': 'day-index', 'day': day,
                    'week': week_of(day), 'revisions': [], 'current': None}
        return value

    def days(self, week: Optional[str] = None) -> List[str]:
        """Published days, newest last. ``week`` limits the scan to one ISO week."""
        if not os.path.isdir(self._root):
            return []
        result = []
        for name in sorted(os.listdir(self._root)):
            if not os.path.isdir(os.path.join(self._root, name)):
                continue
            if not os.path.isfile(self._index_path(name)):
                continue
            if week is not None and week_of(name) != week:
                continue
            result.append(name)
        return result

    # -- building ----------------------------------------------------------
    @staticmethod
    def _inputs_digest(day: str, batch_ids: Sequence[str], sampling: Any,
                       approved_late: Sequence[str], note: str) -> str:
        return sha256_json({
            'kind': 'snapshot-inputs',
            'day': day,
            'batch_ids': list(batch_ids),
            'sampling': sampling,
            'approved_late': list(approved_late),
            'note': note,
        })

    def _payload(self, day: str, batch_ids: Sequence[str], sampling: Any,
                 approved_late: Sequence[str], note: str) -> Dict[str, Any]:
        stats, pending = _summary_for_day(day, list(batch_ids), sampling,
                                          list(approved_late), self.archive)
        batches = self.archive._batches()
        inputs = []
        for batch_id in batch_ids:
            record = batches[batch_id]
            inputs.append({
                'batch_id': batch_id,
                'content_hash': record['content'],
                'original_hash': record['original'],
                'source_name': record['source_names'][0],
                'first_seen_day': record.get('first_seen_day'),
                'approved_late': batch_id in set(approved_late),
            })
        return {
            'schema': SCHEMA,
            'kind': 'report',
            'day': day,
            'sampling': sampling,
            'approved_late': list(approved_late),
            'note': note,
            'inputs': inputs,
            'denominator': {
                'batches': len(inputs),
                'confirmed_samples': sum(s['samples'] for s in stats.values()),
            },
            'statistics': stats,
            'pending': pending,
        }

    @staticmethod
    def _fingerprint(payload: Mapping[str, Any]) -> str:
        body = {k: v for k, v in payload.items() if k not in ('revision', 'issued_at', 'signature', 'delta')}
        return sha256_json(body)

    @staticmethod
    def _delta(previous: Optional[Mapping[str, Any]], payload: Mapping[str, Any]) -> Dict[str, Any]:
        old_stats = previous.get('statistics', {}) if previous else {}
        new_stats = payload.get('statistics', {})
        delta = {}
        for name in sorted(set(old_stats) | set(new_stats)):
            old = old_stats.get(name, {}).get('value')
            new = new_stats.get(name, {}).get('value')
            if old != new:
                delta[name] = {'before': old, 'after': new}
        old_pending = previous.get('pending', []) if previous else []
        if old_pending != payload.get('pending', []):
            delta['@pending'] = {'before': old_pending, 'after': payload['pending']}
        return delta

    # -- publishing --------------------------------------------------------
    def take_snapshot(self, day: str, batch_ids: Sequence[str], sampling: Any = None,
                      approved_late: Sequence[str] = (), issued_at: Optional[str] = None,
                      note: str = '') -> Dict[str, Any]:
        """Sign and publish the next revision for ``day``.

        Returns the current revision without appending a new one when the
        report facts did not change. A retry that finds an unfinished draft
        from the same inputs reuses that draft's time and draft id, which
        makes the resulting signature identical and prevents the same input
        facts from being applied twice.

        Late-batch approvals already published for ``day`` remain in force
        when a later snapshot omits them, so adding a subsequent batch cannot
        silently retire facts that were confirmed earlier.
        """
        with self.archive._lock:
            index = self._index(day)
            previous_body = self._current(index, day)
            approvals = set(approved_late)
            if previous_body is not None:
                approvals.update(previous_body.get('approved_late', []))
            approvals = sorted(approvals)

            payload = self._payload(day, batch_ids, sampling, approvals, note)
            fingerprint = self._fingerprint(payload)
            inputs_digest = self._inputs_digest(day, batch_ids, sampling, approvals, note)

            if previous_body is not None and previous_body['fingerprint'] == fingerprint:
                self._clear_draft(day)
                return previous_body

            draft = read_json(self._draft_path(day))
            if draft and draft.get('inputs_digest') == inputs_digest:
                issued_at = draft['issued_at']
                draft_id = draft['draft_id']
            else:
                issued_at = issued_at or utc_now()
                draft_id = sha256_json({'inputs_digest': inputs_digest, 'issued_at': issued_at})
            atomic_write(self._draft_path(day), canonical({
                'schema': SCHEMA, 'kind': 'draft', 'day': day,
                'inputs_digest': inputs_digest,
                'draft_id': draft_id,
                'issued_at': issued_at,
                'fingerprint': fingerprint,
                'payload': payload,
            }))

            revision = (index['revisions'][-1]['revision'] + 1) if index['revisions'] else 1
            body = dict(payload)
            body['revision'] = revision
            body['issued_at'] = issued_at
            body['draft_id'] = draft_id
            body['fingerprint'] = fingerprint
            body['delta'] = self._delta(previous_body, payload)
            body['signature'] = sha256_json({k: v for k, v in body.items() if k != 'signature'})

            self._publish_revision(day, revision, body)
            entry = {
                'revision': revision,
                'signature': body['signature'],
                'fingerprint': fingerprint,
                'draft_id': draft_id,
                'issued_at': issued_at,
                'inputs_digest': inputs_digest,
            }
            revisions = list(index['revisions'])
            if revisions and revisions[-1]['revision'] == revision:
                if revisions[-1] != entry:
                    raise RuntimeError(
                        f'{day} revision {revision} is already indexed with different content')
            else:
                revisions.append(entry)
            index['revisions'] = revisions
            index['current'] = revision
            atomic_write(self._index_path(day), canonical(index))
            self._clear_draft(day)
            return body

    def _publish_revision(self, day: str, revision: int, body: Mapping[str, Any]) -> None:
        path = self._revision_path(day, revision)
        existing = read_json(path)
        if existing is not None:
            unsigned = {k: v for k, v in existing.items() if k != 'signature'}
            if unsigned != {k: v for k, v in body.items() if k != 'signature'}:
                raise RuntimeError(f'{day} revision {revision} exists with different content')
            return
        atomic_write(path, canonical(body))

    # -- reading -----------------------------------------------------------
    def _current(self, index: Mapping[str, Any], day: str) -> Optional[Dict[str, Any]]:
        revision = index.get('current')
        if revision is None:
            return None
        return self.revision(day, revision)

    def current(self, day: str) -> Optional[Dict[str, Any]]:
        return self._current(self._index(day), day)

    def revision(self, day: str, revision: int) -> Dict[str, Any]:
        body = read_json(self._revision_path(day, revision))
        if body is None:
            raise KeyError(f'no revision {revision} for {day}')
        self._verify(body, day, revision)
        return body

    def revisions(self, day: str) -> List[Dict[str, Any]]:
        return [self.revision(day, entry['revision']) for entry in self._index(day)['revisions']]

    def _verify(self, body: Mapping[str, Any], day: str, revision: int) -> None:
        if body.get('kind') != 'report' or body.get('day') != day or body.get('revision') != revision:
            raise ValueError(f'revision file does not describe {day} revision {revision}')
        signature = body.get('signature')
        expected = sha256_json({k: v for k, v in body.items() if k != 'signature'})
        if signature != expected:
            raise ValueError(f'{day} revision {revision} failed signature check')

    def reopen(self, day: str, revision: Optional[int] = None) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
        """Return a signed revision and the exact bytes behind every input.

        The returned content map is keyed by ``batch_id:content_hash``. It
        contains the content the revision used plus every earlier content
        hash ever received for that batch, so the revision can still be
        audited against originals after later corrections.
        """
        if revision is None:
            index = self._index(day)
            revision = index.get('current')
            if revision is None:
                raise KeyError(f'no report for {day}')
        body = self.revision(day, revision)
        contents: Dict[str, bytes] = {}
        for item in body['inputs']:
            for content_hash in {item['content_hash'], item['original_hash']}:
                if content_hash:
                    contents[f"{item['batch_id']}:{content_hash}"] = self.archive.blob(content_hash)
        return body, contents

    def pending_corrections(self, day: str, revision: Optional[int] = None) -> List[Dict[str, Any]]:
        """Unapproved alternative content for the inputs of a revision.

        Kept outside the signed revision because it is advisory: until an
        explicit approval occurs, the visible statistics must continue to
        describe the confirmed original text.
        """
        body = self.current(day) if revision is None else self.revision(day, revision)
        if body is None:
            return []
        batches = self.archive._batches()
        result = []
        for item in body['inputs']:
            pending = batches.get(item['batch_id'], {}).get('pending')
            if not pending:
                continue
            result.append({
                'batch_id': item['batch_id'],
                'content_hash': pending['content_hash'],
                'source_names': list(pending['source_names']),
                'citation': f"{item['batch_id']}#sha256:{pending['content_hash']}",
                'approved': False,
            })
        return result

    def replay(self, day: str) -> Dict[str, Dict[str, Any]]:
        """Return the real change at each step of ``day``'s revision history.

        Only that day's files are read. Days whose revisions did not change
        never appear, so replaying a long archive does not require scanning
        unrelated dates.
        """
        result: Dict[str, Dict[str, Any]] = {}
        revisions = self.revisions(day)
        for before, after in zip(revisions, revisions[1:]):
            result[f"{before['revision']}->{after['revision']}"] = replay_changes(before, after)
        return result

    def _clear_draft(self, day: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.remove(self._draft_path(day))


def replay_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Any]:
    """Return only the values that genuinely differ between revisions."""
    old_stats = before.get('statistics', {})
    new_stats = after.get('statistics', {})
    changed: Dict[str, Dict[str, Any]] = {}
    for name in sorted(set(old_stats) | set(new_stats)):
        old = old_stats.get(name, {}).get('value')
        new = new_stats.get(name, {}).get('value')
        if old != new:
            changed[name] = {'before': old, 'after': new}
    if before.get('pending', []) != after.get('pending', []):
        changed['@pending'] = {
            'before': before.get('pending', []),
            'after': after.get('pending', []),
        }
    return {
        'day': after.get('day'),
        'before': before.get('revision'),
        'after': after.get('revision'),
        'changed': changed,
    }
