# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is available at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Reproducible shutdown diagnostics for the S3 transfer manager.

A night-shift shutdown can leave three independent kinds of evidence that
do not agree with each other:

1. **Ledger / log state** -- the lifecycle events the manager and its tasks
   recorded (coordinator status transitions, task entry/exit, callback
   entry/exit, shutdown markers).
2. **Filesystem state** -- the files that actually exist on disk: final
   destinations, ``*.hex`` temporary files that were never renamed, and
   recovered files.
3. **Commit credentials** -- the object identity returned by S3 when the
   bytes were served: ``VersionId`` and ``ETag`` (plus size/range metadata).

This module keeps those three sources separate, classifies the exact point
each entry point stopped, proves the target version from the recorded
credentials plus a local content hash, and emits a short re-check list for
the next shift. It never calls S3 and never re-reads a remote body: every
hash is computed from the local bytes already on disk.

The hot-path surface is :class:`DiagnosticLedger.record` (a locked append
plus an optional JSONL write) and :func:`record_event`, which is a no-op
when no ledger is attached. Per-chunk data is never recorded.
"""

import argparse
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 's3transfer-shutdown-diagnostic/1'

# Event kinds emitted by the instrumented manager/task/download code.
TRANSFER_SUBMITTED = 'transfer_submitted'
MANAGER_SHUTDOWN_BEGIN = 'manager_shutdown_begin'
MANAGER_SHUTDOWN_CANCEL_DISPATCHED = 'manager_shutdown_cancel_dispatched'
MANAGER_SHUTDOWN_WAIT_COMPLETE = 'manager_shutdown_wait_complete'
MANAGER_EXECUTORS_SHUTDOWN = 'manager_executors_shutdown'
COORDINATOR_STATE = 'coordinator_state'
ANNOUNCE_BEGIN = 'announce_begin'
ANNOUNCE_COMPLETE = 'announce_complete'
CALLBACK_BEGIN = 'callback_begin'
CALLBACK_END = 'callback_end'
CALLBACK_ERROR = 'callback_error'
TASK_BEGIN = 'task_begin'
TASK_END = 'task_end'
TASK_SKIPPED = 'task_skipped'
HEAD_BEGIN = 'head_begin'
HEAD_CREDENTIAL = 'head_credential'
TEMP_ALLOCATED = 'temp_allocated'
CREDENTIAL_GET = 'credential_get'
BODY_COMPLETE = 'body_complete'
BODY_STOPPED = 'body_stopped'
RENAME_BEGIN = 'rename_begin'
RENAME_COMPLETED = 'rename_completed'
RENAME_FAILED = 'rename_failed'
EXTERNAL_PUBLISH = 'external_publish'
MANUAL_RECOVERY = 'manual_recovery'

# Stable stop codes. These are the vocabulary the report, tests and the
# next-shift runbook share.
QUEUED_NOT_DEQUEUED = 'QUEUED_NOT_DEQUEUED'
SUBMISSION_STALLED = 'SUBMISSION_STALLED'
STOPPED_AT_HEAD = 'STOPPED_AT_HEAD'
STOPPED_AFTER_HEAD = 'STOPPED_AFTER_HEAD'
DOWNLOAD_INTERRUPTED = 'DOWNLOAD_INTERRUPTED'
TEMP_WRITTEN_RENAME_PENDING = 'TEMP_WRITTEN_RENAME_PENDING'
TEMP_WRITTEN_CANCELLED = 'TEMP_WRITTEN_CANCELLED_NOT_RENAMED'
RENAME_IN_PROGRESS = 'RENAME_IN_PROGRESS'
RENAME_FAILED = 'RENAME_FAILED'
LATE_RENAME_AFTER_CANCEL = 'LATE_RENAME_AFTER_CANCEL'
RENAMED_ANNOUNCE_PENDING = 'RENAMED_ANNOUNCE_PENDING'
CALLBACK_PENDING = 'COMPLETION_CALLBACK_PENDING'
VERSION_CROSSED = 'VERSION_CROSSED_RENAME_AFTER_PUBLISH'
RECOVERED_VERIFIED = 'RECOVERED_FROM_VERIFIED_TEMP'
ORPHAN_TEMP = 'ORPHAN_TEMP_NO_LEDGER'
FAILED = 'TRANSFER_FAILED'
CANCELLED_CLEAN = 'CANCELLED_CLEAN'
COMPLETED_VERIFIED = 'COMPLETED_VERIFIED'
COMPLETED_CONTENT_MISMATCH = 'COMPLETED_CONTENT_MISMATCH'
UNKNOWN = 'UNKNOWN_STOP_POINT'

STOP_POINT_LABELS_ZH = {
    QUEUED_NOT_DEQUEUED: '已提交但仍在队列，提交任务尚未出队',
    SUBMISSION_STALLED: '提交任务已出队，但未完成任务编排',
    STOPPED_AT_HEAD: '停在 HeadObject 入口，未取得对象凭据',
    STOPPED_AFTER_HEAD: '已取得 Head 凭据，GetObject 尚未完成',
    DOWNLOAD_INTERRUPTED: '网络读取中断，临时文件内容不完整',
    TEMP_WRITTEN_RENAME_PENDING: '正文已读完并写入临时文件，改名未执行',
    TEMP_WRITTEN_CANCELLED: '人工取消时正文已落临时文件，改名未执行',
    RENAME_IN_PROGRESS: '改名已开始但未完成',
    RENAME_FAILED: '改名失败',
    LATE_RENAME_AFTER_CANCEL: '取消判定之后改名才落盘',
    RENAMED_ANNOUNCE_PENDING: '文件已改名，完成通告尚未结束',
    CALLBACK_PENDING: '文件已提交，但完成回调未返回',
    VERSION_CROSSED: '改名晚于新班发布；落盘字节是凭据记录的旧版本，需下一班确认',
    RECOVERED_VERIFIED: '临时文件已经凭据校验并由下一班本地改名恢复',
    ORPHAN_TEMP: '磁盘上存在台账中没有对应传输的临时文件',
    FAILED: '任务失败',
    CANCELLED_CLEAN: '已取消且临时文件已清理',
    COMPLETED_VERIFIED: '正常完成，日志/文件/凭据三方一致',
    COMPLETED_CONTENT_MISMATCH: '日志标完成，但本地内容与凭据校验不符',
    UNKNOWN: '证据不足，无法定位停点',
}

# Codes that require the next shift to touch the object. Clean completions
# and clean cancellations are covered by the full inventory but excluded
# from the short re-check list.
RECHECK_CODES = {
    QUEUED_NOT_DEQUEUED,
    SUBMISSION_STALLED,
    STOPPED_AT_HEAD,
    STOPPED_AFTER_HEAD,
    DOWNLOAD_INTERRUPTED,
    TEMP_WRITTEN_RENAME_PENDING,
    TEMP_WRITTEN_CANCELLED,
    RENAME_IN_PROGRESS,
    RENAME_FAILED,
    LATE_RENAME_AFTER_CANCEL,
    RENAMED_ANNOUNCE_PENDING,
    CALLBACK_PENDING,
    VERSION_CROSSED,
    FAILED,
    COMPLETED_CONTENT_MISMATCH,
    UNKNOWN,
}

RECHECK_ACTIONS_ZH = {
    QUEUED_NOT_DEQUEUED: '在队列中处置：确认后放行或逐个取消，无需触碰正文',
    SUBMISSION_STALLED: '复查提交线程与 Head 调用，必要时取消后重提',
    STOPPED_AT_HEAD: '核对版本与权限后重新发起，诊断不代下载',
    STOPPED_AFTER_HEAD: '凭据已记录，按记录版本续传或重下',
    DOWNLOAD_INTERRUPTED: '核对临时文件长度/哈希后决定续传或丢弃',
    TEMP_WRITTEN_RENAME_PENDING: '用已记录 ETag/VersionId 校验临时文件，一致则本地改名，禁止重新下载正文',
    TEMP_WRITTEN_CANCELLED: '用已记录 ETag/VersionId 校验临时文件，一致则本地改名，禁止重新下载正文',
    RENAME_IN_PROGRESS: '检查目标与临时文件状态，完成或回滚改名',
    RENAME_FAILED: '检查目录权限/占用后重试本地改名',
    LATE_RENAME_AFTER_CANCEL: '以凭据版本核对落盘内容，确认是否为旧版本覆盖',
    RENAMED_ANNOUNCE_PENDING: '确认完成回调阻塞点；文件通常已可用，无需重下',
    CALLBACK_PENDING: '检查未返回的完成回调；文件已落盘，按凭据验收即可',
    VERSION_CROSSED: '按记录的 VersionId/ETag 验收旧版本字节；若新班需要新版本，只对该对象重新下载',
    RECOVERED_VERIFIED: '已校验并本地改名恢复，无需复查或重新下载',
    ORPHAN_TEMP: '核对内容来源与哈希后校验、改名或删除；诊断不重新下载正文',
    FAILED: '按异常类型与最后任务复查后重提',
    COMPLETED_CONTENT_MISMATCH: '内容与凭据不符，按记录版本重新下载',
    UNKNOWN: '人工核对台账与目录后处置',
}

# s3transfer temp names are ``<basename>.<8 hex chars>`` (OSUtils uses
# random_file_extension with string.hexdigits).
TEMP_NAME_RE = re.compile(r'.*\.[0-9a-fA-F]{8}$')
MD5_ETAG_RE = re.compile(r'^[0-9a-fA-F]{32}$')

_HASH_CHUNK = 1024 * 1024

_CLOSE_SENTINEL = object()


class _FlushBarrier:
    """Queue item that forces the writer thread to flush and signal."""

    def __init__(self, event):
        self.event = event


def _now_wall_iso():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def safe_record(ledger, kind, transfer_id=None, **payload):
    """Record an event on a ledger, never raising into transfer code."""
    if ledger is None:
        return None
    try:
        return ledger.record(kind, transfer_id=transfer_id, **payload)
    except (
        Exception
    ):  # pragma: no cover - diagnostics must not break transfers
        logger.debug(
            'Failed to record diagnostic event %s', kind, exc_info=True
        )
        return None


def record_event(coordinator, kind, **payload):
    """Record a coordinator-scoped event when a ledger is attached.

    ``TransferCoordinator`` gains a ``diagnostics`` attribute (``None`` by
    default) set by ``TransferManager``. This helper keeps the instrumentation
    sites cheap and optional.
    """
    ledger = getattr(coordinator, 'diagnostics', None)
    transfer_id = getattr(coordinator, 'transfer_id', None)
    return safe_record(ledger, kind, transfer_id=transfer_id, **payload)


def describe_callback(callback):
    """Return a stable, display-only name for a coordinator callback."""
    # Coordinator callbacks are wrapped in s3transfer FunctionContainer;
    # unwrap it first so partials and bound methods get readable names.
    wrapped = getattr(callback, '_func', None)
    if wrapped is not None and wrapped is not callback:
        return describe_callback(wrapped)
    func = getattr(callback, 'func', None)
    if func is not None and hasattr(callback, 'keywords'):
        base = getattr(func, '__name__', None) or type(func).__name__
        return f'partial:{base}'
    name = getattr(callback, '__name__', None)
    if name:
        return name
    return type(callback).__name__


def _short_repr(value, limit=48):
    text = repr(value)
    if len(text) > limit:
        return text[: limit - 1] + '…'
    return text


def normalize_etag(etag):
    if etag is None:
        return None
    value = str(etag).strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    return value or None


def etag_kind(etag):
    value = normalize_etag(etag)
    if value is None:
        return 'unknown'
    if '-' in value:
        return 'multipart'
    if MD5_ETAG_RE.match(value):
        return 'md5-single-part'
    return 'other'


def hash_local_file(path, algorithms=('sha256', 'md5')):
    """Hash a local file in streaming chunks. No network access."""
    hashers = {name: hashlib.new(name) for name in algorithms}
    size = 0
    with open(path, 'rb') as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            for hasher in hashers.values():
                hasher.update(chunk)
    result = {'size': size}
    for name, hasher in hashers.items():
        result[name] = hasher.hexdigest()
    return result


class DiagnosticLedger:
    """Thread-safe append-only evidence ledger with an off-thread sink.

    The hot path (``record`` on transfer/task threads) takes a short lock,
    assigns a monotonic sequence number and appends the record to the
    in-memory list. When a JSONL ``path`` is configured the record is also
    handed to a single daemon writer thread via a queue; the writer batches
    serialized lines and writes them through a buffered file, so JSON
    encoding and disk IO never add latency to online job threads.

    :meth:`flush` blocks until queued records are written and flushed (used
    at a controlled snapshot point, e.g. the mid-incident replay read) and
    :meth:`close` drains the queue and closes the file. With ``path=None``
    the ledger is in-memory only (the cheapest instrumentation mode).

    Records carry a process-local monotonic ``seq`` plus wall/performance
    timestamps and the thread name.
    """

    def __init__(self, path=None, run_id=None):
        self._path = os.path.abspath(path) if path else None
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self._records = []
        self._seq = 0
        self._lock = threading.Lock()
        self._file = None
        self._write_queue = None
        self._writer_thread = None
        self._closed = False
        if self._path is not None:
            directory = os.path.dirname(self._path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            self._file = open(self._path, 'a', encoding='utf-8')
            self._write_queue = queue.Queue()
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name='s3transfer-diagnostic-ledger-writer',
                daemon=True,
            )
            self._writer_thread.start()

    @property
    def path(self):
        return self._path

    def record(self, kind, transfer_id=None, **payload):
        with self._lock:
            self._seq += 1
            seq = self._seq
            record = {
                'seq': seq,
                'run_id': self.run_id,
                'ts_wall': round(time.time(), 6),
                'ts_ns': time.perf_counter_ns(),
                'thread': threading.current_thread().name,
                'kind': kind,
                'transfer_id': transfer_id,
                'payload': payload,
            }
            self._records.append(record)
        if self._write_queue is not None:
            self._write_queue.put(record)
        return record

    @property
    def records(self):
        with self._lock:
            return list(self._records)

    def flush(self, timeout=15.0):
        """Block until all queued records are written and flushed."""
        if self._write_queue is None:
            return
        event = threading.Event()
        self._write_queue.put(_FlushBarrier(event))
        event.wait(timeout)

    def _writer_loop(self):
        pending = []

        def write_batch():
            if not pending:
                return
            self._file.write(''.join(pending))
            pending.clear()

        while True:
            try:
                item = self._write_queue.get(timeout=0.1)
            except queue.Empty:
                try:
                    write_batch()
                    self._file.flush()
                except Exception:  # pragma: no cover
                    logger.debug('Ledger periodic flush failed', exc_info=True)
                continue
            try:
                if item is _CLOSE_SENTINEL:
                    write_batch()
                    self._file.flush()
                    self._file.close()
                    return
                if isinstance(item, _FlushBarrier):
                    write_batch()
                    self._file.flush()
                    item.event.set()
                    continue
                pending.append(
                    json.dumps(item, sort_keys=True, ensure_ascii=False) + '\n'
                )
                # Coalesce the burst produced by one transfer into one write.
                while True:
                    try:
                        queued = self._write_queue.get_nowait()
                    except queue.Empty:
                        break
                    if queued is _CLOSE_SENTINEL:
                        write_batch()
                        self._file.flush()
                        self._file.close()
                        return
                    if isinstance(queued, _FlushBarrier):
                        write_batch()
                        self._file.flush()
                        queued.event.set()
                        continue
                    pending.append(
                        json.dumps(queued, sort_keys=True, ensure_ascii=False)
                        + '\n'
                    )
                write_batch()
            except Exception:  # pragma: no cover - the writer must not die
                logger.debug('Diagnostic ledger writer failed', exc_info=True)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._write_queue is not None:
            self._write_queue.put(_CLOSE_SENTINEL)
            self._writer_thread.join(timeout=30)
        elif self._file is not None:
            try:
                self._file.flush()
                self._file.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


def read_jsonl(path):
    """Read a JSONL ledger written by :class:`DiagnosticLedger`."""
    records = []
    with open(path, encoding='utf-8') as handle:
        for line_number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                logger.debug(
                    'Skipping malformed ledger line %s in %s',
                    line_number,
                    path,
                )
                continue
            record.setdefault('payload', {})
            records.append(record)
    records.sort(key=lambda record: record.get('seq', 0))
    return records


def _payload(record):
    return record.get('payload') or {}


def scan_filesystem(roots):
    """Walk local roots once and index every entry by absolute path."""
    entries = {}
    scanned = 0
    for root in roots or []:
        root = os.path.abspath(os.path.expanduser(str(root)))
        if not os.path.exists(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                path = os.path.abspath(os.path.join(dirpath, name))
                try:
                    stat_result = os.stat(path)
                except OSError:
                    continue
                scanned += 1
                entries[path] = {
                    'path': path,
                    'name': name,
                    'size': stat_result.st_size,
                    'inode': stat_result.st_ino,
                    'mtime_ns': stat_result.st_mtime_ns,
                    'is_temp_name': bool(TEMP_NAME_RE.match(name)),
                }
    return entries, scanned


def _file_evidence(path, file_index, hash_cache, do_hash, stats):
    if not path:
        return None
    path = os.path.abspath(os.path.expanduser(str(path)))
    entry = file_index.get(path)
    if entry is None and os.path.exists(path):
        # Path may live outside the scanned roots (or root was a file).
        try:
            stat_result = os.stat(path)
        except OSError:
            return {'path': path, 'exists': False}
        entry = {
            'path': path,
            'name': os.path.basename(path),
            'size': stat_result.st_size,
            'inode': stat_result.st_ino,
            'mtime_ns': stat_result.st_mtime_ns,
            'is_temp_name': bool(TEMP_NAME_RE.match(os.path.basename(path))),
        }
    if entry is None:
        return {'path': path, 'exists': False}
    evidence = dict(entry)
    evidence['exists'] = True
    if do_hash:
        if path not in hash_cache:
            try:
                hash_cache[path] = hash_local_file(path)
                stats['files_hashed'] += 1
                stats['bytes_hashed'] += hash_cache[path]['size']
            except OSError as exc:
                hash_cache[path] = {'error': str(exc)}
        digest = hash_cache[path]
        if 'error' not in digest:
            evidence['sha256'] = digest['sha256']
            evidence['md5'] = digest['md5']
    return evidence


def _build_log_view(events):
    status_history = []
    last_status = 'not-started'
    exception_type = None
    exception_message = None
    announce_started = False
    announce_completed = False
    pending_callbacks = []
    open_callbacks = {}
    task_trace = []
    task_stack = {}

    for record in events:
        kind = record['kind']
        payload = _payload(record)
        seq = record['seq']
        if kind == COORDINATOR_STATE:
            last_status = payload.get('status', last_status)
            status_history.append(last_status)
            if payload.get('exception_type'):
                exception_type = payload['exception_type']
            if payload.get('exception_message') is not None:
                exception_message = payload['exception_message']
        elif kind == ANNOUNCE_BEGIN:
            announce_started = True
        elif kind == ANNOUNCE_COMPLETE:
            announce_completed = True
        elif kind == CALLBACK_BEGIN:
            name = payload.get('callback', f'callback#{payload.get("index")}')
            phase = payload.get('phase', 'done')
            token = f'{phase}:{name}:{payload.get("index", seq)}'
            open_callbacks[token] = {
                'name': name,
                'phase': phase,
                'begin_seq': seq,
            }
        elif kind in (CALLBACK_END, CALLBACK_ERROR):
            name = payload.get('callback', '')
            phase = payload.get('phase', 'done')
            candidates = [
                token
                for token, item in open_callbacks.items()
                if item['name'] == name and item['phase'] == phase
            ]
            if candidates:
                del open_callbacks[candidates[-1]]
        elif kind == TASK_BEGIN:
            name = payload.get('task', 'Task')
            entry = {
                'task': name,
                'begin_seq': seq,
                'end_seq': None,
                'skipped': False,
                'raised': False,
            }
            task_trace.append(entry)
            task_stack[seq] = entry
        elif kind == TASK_END:
            name = payload.get('task', 'Task')
            for entry in reversed(task_trace):
                if entry['task'] == name and entry['end_seq'] is None:
                    entry['end_seq'] = seq
                    entry['raised'] = bool(payload.get('raised'))
                    break
        elif kind == TASK_SKIPPED:
            task_trace.append(
                {
                    'task': payload.get('task', 'Task'),
                    'begin_seq': seq,
                    'end_seq': seq,
                    'skipped': True,
                    'raised': False,
                }
            )

    pending_callbacks = list(open_callbacks.values())
    last_task = None
    for entry in reversed(task_trace):
        if not entry['skipped'] or entry['end_seq'] is not None:
            last_task = entry['task']
            break
    if last_task is None and task_trace:
        last_task = task_trace[-1]['task']

    return {
        'status': last_status,
        'status_history': status_history,
        'exception_type': exception_type,
        'exception_message': exception_message,
        'announce_started': announce_started,
        'announce_completed': announce_completed,
        'pending_callbacks': pending_callbacks,
        'task_trace': task_trace,
        'last_task': last_task,
    }


def _build_credential_view(events):
    head = []
    responses = []
    body_completions = []
    observed_versions = []
    observed_etags = []

    def _remember_version(value):
        if value and value not in observed_versions:
            observed_versions.append(value)

    def _remember_etag(value):
        normalized = normalize_etag(value)
        if normalized and normalized not in observed_etags:
            observed_etags.append(normalized)

    for record in events:
        kind = record['kind']
        payload = _payload(record)
        if kind == HEAD_CREDENTIAL:
            item = {
                'seq': record['seq'],
                'version_id': payload.get('version_id'),
                'etag': normalize_etag(payload.get('etag')),
                'content_length': payload.get('content_length'),
            }
            head.append(item)
            _remember_version(item['version_id'])
            _remember_etag(item['etag'])
        elif kind == CREDENTIAL_GET:
            item = {
                'seq': record['seq'],
                'part_index': payload.get('part_index'),
                'range': payload.get('range'),
                'attempt': payload.get('attempt'),
                'version_id': payload.get('version_id'),
                'etag': normalize_etag(payload.get('etag')),
                'content_length': payload.get('content_length'),
                'content_range': payload.get('content_range'),
            }
            responses.append(item)
            _remember_version(item['version_id'])
            _remember_etag(item['etag'])
        elif kind == BODY_COMPLETE:
            item = {
                'seq': record['seq'],
                'part_index': payload.get('part_index'),
                'bytes_read': payload.get('bytes_read'),
                'version_id': payload.get('version_id'),
                'etag': normalize_etag(payload.get('etag')),
            }
            body_completions.append(item)
            _remember_version(item['version_id'])
            _remember_etag(item['etag'])

    # The committed identity is the one attached to the bytes that were
    # fully written (body_complete), falling back to the GET/HEAD credentials.
    committed_version = None
    committed_etag = None
    for item in body_completions:
        if item['version_id']:
            committed_version = item['version_id']
        if item['etag']:
            committed_etag = item['etag']
    if committed_version is None:
        for item in reversed(responses):
            if item['version_id']:
                committed_version = item['version_id']
                break
    if committed_etag is None:
        for item in reversed(responses):
            if item['etag']:
                committed_etag = item['etag']
                break
    if committed_etag is None and head:
        committed_etag = head[-1]['etag']
        committed_version = committed_version or head[-1]['version_id']

    conflicts = []
    if len(observed_versions) > 1:
        conflicts.append('multiple_version_ids_observed')
    if len(observed_etags) > 1:
        # Range responses and retries of the same object share the ETag;
        # different ETags mean the object changed mid-transfer.
        conflicts.append('multiple_etags_observed')

    return {
        'head': head,
        'responses': responses,
        'body_completions': body_completions,
        'observed_version_ids': observed_versions,
        'observed_etags': observed_etags,
        'committed_version_id': committed_version,
        'committed_etag': committed_etag,
        'etag_kind': etag_kind(committed_etag),
        'conflicts': conflicts,
    }


def _build_file_view(events, file_index, hash_cache, do_hash, stats):
    final_path = None
    temp_path = None
    rename_seq = None
    rename_completed_seq = None
    recovery = None
    for record in events:
        kind = record['kind']
        payload = _payload(record)
        if kind == TRANSFER_SUBMITTED:
            target = payload.get('target')
            if payload.get('target_is_path') and isinstance(target, str):
                final_path = target
        elif kind == TEMP_ALLOCATED:
            temp_path = payload.get('temp_path') or temp_path
            final_path = payload.get('final_path') or final_path
        elif kind == RENAME_BEGIN:
            rename_seq = record['seq']
            if payload.get('final_filename'):
                final_path = payload['final_filename']
        elif kind == RENAME_COMPLETED:
            rename_completed_seq = record['seq']
            rename_seq = rename_seq or record['seq']
            final_path = (
                payload.get('final_path')
                or payload.get('final_filename')
                or final_path
            )
            temp_path = (
                payload.get('temp_path')
                or payload.get('temp_filename')
                or temp_path
            )
        elif kind == MANUAL_RECOVERY:
            recovery = payload
            rename_completed_seq = record['seq']
            final_path = payload.get('final_path') or final_path
            temp_path = payload.get('temp_path') or temp_path

    final_evidence = _file_evidence(
        final_path, file_index, hash_cache, do_hash, stats
    )
    temp_evidence = _file_evidence(
        temp_path, file_index, hash_cache, do_hash, stats
    )
    return {
        'final_path': final_path,
        'temp_path': temp_path,
        'rename_begin_seq': rename_seq,
        'rename_completed_seq': rename_completed_seq,
        'final': final_evidence,
        'temp': temp_evidence,
        'manual_recovery': recovery,
    }


def _build_ordering(events, files, global_publishes=None, scope=None):
    """Order this transfer's rename against shift-publish markers.

    Publish markers are global events (the new shift publishes outside the
    old transfer's coordinator), so they are read from the whole ledger and
    filtered to the same bucket/key when the transfer identifies one.
    """
    publishes = []
    scope_bucket, scope_key = scope or (None, None)
    source = global_publishes if global_publishes is not None else events
    for record in source:
        if record['kind'] != EXTERNAL_PUBLISH:
            continue
        payload = _payload(record)
        if (
            scope_bucket
            and payload.get('bucket')
            and payload.get('bucket') != scope_bucket
        ):
            continue
        if (
            scope_key
            and payload.get('key')
            and payload.get('key') != scope_key
        ):
            continue
        publishes.append(
            {
                'seq': record['seq'],
                'ts_wall': record.get('ts_wall'),
                'bucket': payload.get('bucket'),
                'key': payload.get('key'),
                'version_id': payload.get('version_id'),
                'etag': normalize_etag(payload.get('etag')),
                'label': payload.get('label'),
            }
        )
    rename_seq = files.get('rename_completed_seq')
    crossings = []
    for publish in publishes:
        if rename_seq is None:
            continue
        after_publish = rename_seq > publish['seq']
        crossings.append(
            {
                'publish_seq': publish['seq'],
                'rename_completed_seq': rename_seq,
                'rename_after_publish': after_publish,
                'publish_version_id': publish['version_id'],
                'publish_etag': publish['etag'],
                'key': publish.get('key'),
                'bucket': publish.get('bucket'),
            }
        )
    return publishes, crossings


def _verify_content(files, credentials):
    verification = {'size_match': None, 'etag_md5_match': None}
    final = files.get('final') or {}
    temp = files.get('temp') or {}
    target_file = (
        final if final.get('exists') else temp if temp.get('exists') else None
    )
    etag = credentials.get('committed_etag')
    expected_size = None
    for item in reversed(credentials.get('responses', [])):
        if item.get('content_length') is not None:
            expected_size = item['content_length']
            break
    if expected_size is None and credentials.get('head'):
        expected_size = credentials['head'][-1].get('content_length')
    if target_file is not None:
        if expected_size is not None:
            verification['expected_size'] = expected_size
            verification['actual_size'] = target_file.get('size')
            verification['size_match'] = expected_size == target_file.get(
                'size'
            )
        if credentials.get(
            'etag_kind'
        ) == 'md5-single-part' and target_file.get('md5'):
            verification['expected_md5'] = etag
            verification['actual_md5'] = target_file['md5']
            verification['etag_md5_match'] = (
                etag.lower() == target_file['md5'].lower()
            )
    return verification


def _decide_stop_code(log, files, credentials, verification, crossings):
    if log['pending_callbacks']:
        return CALLBACK_PENDING
    if any(
        task['task'] == 'IORenameFileTask' and task.get('raised')
        for task in log['task_trace']
    ):
        return RENAME_FAILED

    final_exists = bool((files.get('final') or {}).get('exists'))
    temp_exists = bool((files.get('temp') or {}).get('exists'))
    rename_done = files.get('rename_completed_seq') is not None
    has_body = bool(credentials.get('body_completions')) or bool(
        credentials.get('responses')
    )

    # A cancellation that never reached any local file is a clean stop,
    # whether the submission task was still queued or was skipped on dequeue.
    if (
        log['status'] == 'cancelled'
        and not final_exists
        and not temp_exists
        and not rename_done
    ):
        return CANCELLED_CLEAN

    if rename_done and final_exists:
        if log['status'] == 'success':
            if verification.get('etag_md5_match') is False:
                return COMPLETED_CONTENT_MISMATCH
            # An unreturned callback is already surfaced as CALLBACK_PENDING
            # above; a success state plus a verified renamed file is a
            # completed transfer even if the announce tail is incomplete in
            # a ledger that only recorded the core state events.
            return COMPLETED_VERIFIED
        if log['status'] == 'cancelled':
            return LATE_RENAME_AFTER_CANCEL
        if not log['announce_completed']:
            return RENAMED_ANNOUNCE_PENDING
        return COMPLETED_VERIFIED if log['status'] == 'success' else FAILED

    if files.get('rename_begin_seq') is not None and rename_done is None:
        return RENAME_IN_PROGRESS

    if temp_exists and has_body:
        if log['status'] == 'cancelled':
            return TEMP_WRITTEN_CANCELLED
        return TEMP_WRITTEN_RENAME_PENDING

    if (
        files.get('temp_path')
        and not temp_exists
        and log['status'] == 'cancelled'
    ):
        return CANCELLED_CLEAN

    if log['status'] == 'success':
        # Terminal success recorded without a rename/file trace (e.g. a
        # ledger that only kept coordinator state). Content mismatch is
        # still reported when a hash credential is available.
        if verification.get('etag_md5_match') is False:
            return COMPLETED_CONTENT_MISMATCH
        return COMPLETED_VERIFIED

    if log['status'] == 'failed':
        return FAILED

    if credentials.get('responses') and not credentials.get(
        'body_completions'
    ):
        return DOWNLOAD_INTERRUPTED

    if credentials.get('head') and not credentials.get('responses'):
        return STOPPED_AFTER_HEAD
    if log['status'] in ('queued', 'running') or log['task_trace']:
        return SUBMISSION_STALLED
    return QUEUED_NOT_DEQUEUED


def _body_stopped(events):
    return any(record['kind'] == BODY_STOPPED for record in events)


def _classify_transfer(
    transfer_id,
    events,
    file_index,
    hash_cache,
    do_hash,
    stats,
    global_publishes=None,
):
    submitted = next(
        (r for r in events if r['kind'] == TRANSFER_SUBMITTED), None
    )
    sub_payload = _payload(submitted) if submitted else {}
    log = _build_log_view(events)
    credentials = _build_credential_view(events)
    files = _build_file_view(events, file_index, hash_cache, do_hash, stats)
    scope = (sub_payload.get('bucket'), sub_payload.get('key'))
    publishes, crossings = _build_ordering(
        events, files, global_publishes=global_publishes, scope=scope
    )
    verification = _verify_content(files, credentials)

    code = _decide_stop_code(log, files, credentials, verification, crossings)
    if code == SUBMISSION_STALLED and _body_stopped(events):
        code = DOWNLOAD_INTERRUPTED
    if (
        code == SUBMISSION_STALLED
        and any(r['kind'] == HEAD_BEGIN for r in events)
        and not credentials['head']
    ):
        code = STOPPED_AT_HEAD
    if code == QUEUED_NOT_DEQUEUED and log['task_trace']:
        code = SUBMISSION_STALLED

    reasons = []
    divergences = []

    if code == CALLBACK_PENDING and log['status'] == 'success':
        divergences.append(
            {
                'kind': 'CALLBACK_PENDING_WHILE_LOG_SUCCESS',
                'detail': '台账状态已是 success，但存在未返回的完成回调',
                'pending_callbacks': log['pending_callbacks'],
            }
        )
    if code in (TEMP_WRITTEN_RENAME_PENDING, TEMP_WRITTEN_CANCELLED):
        reasons.append('TEMP_NOT_RENAMED')
        if log['status'] == 'success':
            divergences.append(
                {
                    'kind': 'LOG_SUCCESS_BUT_TEMP_UNRENAMED',
                    'detail': '日志状态为成功，但临时文件仍未改名',
                    'temp_path': files['temp_path'],
                }
            )
    if code == LATE_RENAME_AFTER_CANCEL:
        divergences.append(
            {
                'kind': 'LOG_CANCELLED_BUT_FINAL_EXISTS',
                'detail': '日志/协调器状态为 cancelled，但最终文件已改名落盘',
                'final_path': files['final_path'],
            }
        )
    if (
        code == COMPLETED_VERIFIED
        and not (files.get('final') or {}).get('exists')
        and isinstance(files.get('final_path'), str)
    ):
        divergences.append(
            {
                'kind': 'LOG_SUCCESS_BUT_FINAL_MISSING',
                'detail': '日志标记完成，但最终文件名不存在',
                'final_path': files['final_path'],
            }
        )
    if verification.get('etag_md5_match') is False:
        divergences.append(
            {
                'kind': 'CONTENT_HASH_MISMATCH',
                'detail': '本地文件 MD5 与提交凭据 ETag 不一致',
                **verification,
            }
        )
        reasons.append('CONTENT_HASH_MISMATCH')
    if credentials['conflicts']:
        divergences.append(
            {
                'kind': 'CREDENTIAL_VERSION_CONFLICT',
                'detail': '同一次传输观察到多个 VersionId/ETag',
                'conflicts': credentials['conflicts'],
                'version_ids': credentials['observed_version_ids'],
                'etags': credentials['observed_etags'],
            }
        )
    crossed = [
        c
        for c in crossings
        if c['rename_after_publish']
        and c['publish_version_id']
        and c['publish_version_id'] != credentials.get('committed_version_id')
    ]
    for crossing in crossed:
        divergences.append(
            {
                'kind': 'VERSION_CROSSED_RENAME_AFTER_PUBLISH',
                'detail': '旧队列改名晚于新班发布；落盘字节属于凭据记录的旧版本',
                'transfer_id': transfer_id,
                **crossing,
                'committed_version_id': credentials.get(
                    'committed_version_id'
                ),
            }
        )
        reasons.append('VERSION_CROSSING')

    # A verified local recovery (temp bytes checked against the recorded
    # credential and renamed by the next shift) closes the incident without
    # any re-download; it supersedes the cancelled/late-rename verdict.
    recovery = files.get('manual_recovery') or {}
    recovered_verified = bool(
        recovery.get('verified') and (files.get('final') or {}).get('exists')
    )
    if crossed:
        code = VERSION_CROSSED
    elif recovered_verified:
        code = RECOVERED_VERIFIED
        divergences = [
            d
            for d in divergences
            if d['kind'] != 'LOG_CANCELLED_BUT_FINAL_EXISTS'
        ]

    reasons.insert(0, code)
    reasons = sorted(set(reasons))

    objects_to_check = []
    final_evidence = files.get('final') or {}
    temp_evidence = files.get('temp') or {}
    if final_evidence.get('exists') and files.get('final_path'):
        objects_to_check.append(files['final_path'])
    if temp_evidence.get('exists') and files.get('temp_path'):
        if files['temp_path'] not in objects_to_check:
            objects_to_check.append(files['temp_path'])

    recheck = code in RECHECK_CODES or bool(divergences)
    item = {
        'transfer_id': transfer_id,
        'operation': sub_payload.get('operation'),
        'bucket': sub_payload.get('bucket'),
        'key': sub_payload.get('key'),
        'target': sub_payload.get('target')
        if isinstance(sub_payload.get('target'), str)
        else files.get('final_path'),
        'requested_version_id': sub_payload.get('requested_version_id'),
        'run_id': next(
            (r.get('run_id') for r in events if r.get('run_id')), None
        ),
        'log': {
            'status': log['status'],
            'status_history': log['status_history'],
            'exception_type': log['exception_type'],
            'exception_message': log['exception_message'],
            'announce_completed': log['announce_completed'],
            'last_task': log['last_task'],
            'task_trace': log['task_trace'],
            'pending_callbacks': log['pending_callbacks'],
        },
        'credentials': {
            'committed_version_id': credentials['committed_version_id'],
            'committed_etag': credentials['committed_etag'],
            'etag_kind': credentials['etag_kind'],
            'observed_version_ids': credentials['observed_version_ids'],
            'observed_etags': credentials['observed_etags'],
            'head': credentials['head'],
        },
        'files': {
            'final_path': files.get('final_path'),
            'temp_path': files.get('temp_path'),
            'final': _public_file(files.get('final')),
            'temp': _public_file(files.get('temp')),
        },
        'verification': verification,
        'ordering': crossings,
        'stop_code': code,
        'stop_label_zh': STOP_POINT_LABELS_ZH.get(code, code),
        'recheck': recheck,
        'recheck_reasons': sorted(set(reasons)),
        'recommended_action_zh': RECHECK_ACTIONS_ZH.get(code, ''),
        'objects_to_recheck': objects_to_check,
        'sources_agree': not divergences and code == COMPLETED_VERIFIED,
        'divergences': divergences,
    }
    return item


def _public_file(evidence):
    if not evidence:
        return None
    return {
        key: value for key, value in evidence.items() if key != 'is_temp_name'
    }


def _find_orphan_temps(file_index, transfers):
    referenced = set()
    for item in transfers:
        for path in (
            item['files'].get('final_path'),
            item['files'].get('temp_path'),
        ):
            if path:
                referenced.add(os.path.abspath(path))
    orphans = []
    for path, entry in sorted(file_index.items()):
        if entry['is_temp_name'] and path not in referenced:
            orphans.append(
                {
                    'path': path,
                    'size': entry['size'],
                    'inode': entry['inode'],
                    'mtime_ns': entry['mtime_ns'],
                    'reason': 'ORPHAN_TEMP_NO_LEDGER',
                    'action_zh': '台账中没有对应传输；核对内容与来源后校验、改名或删除',
                }
            )
    return orphans


def _analyze_shutdown(records):
    """Summarize manager shutdown entry points and flag abnormal stops.

    The night-shift defect forwarded ``cancel_msg`` (a string) as the
    exception type, so ``TransferCoordinator.cancel`` raised
    ``TypeError: 'str' object is not callable`` before the executor
    shutdown ``finally`` ran. The ledger markers make that shape visible
    after the fact: a shutdown-begin whose recorded exception type is a
    quoted message rather than a class name, or a cancel dispatch that is
    never followed by the shutdown completion markers.
    """
    trace = []
    findings = []
    begins = []
    for record in records:
        kind = record.get('kind')
        if kind not in (
            MANAGER_SHUTDOWN_BEGIN,
            MANAGER_SHUTDOWN_CANCEL_DISPATCHED,
            MANAGER_SHUTDOWN_WAIT_COMPLETE,
            MANAGER_EXECUTORS_SHUTDOWN,
        ):
            continue
        payload = _payload(record)
        entry = {'seq': record['seq'], 'kind': kind, 'payload': payload}
        trace.append(entry)
        if kind == MANAGER_SHUTDOWN_BEGIN:
            begins.append(entry)
            exc_type = payload.get('exc_type')
            if isinstance(exc_type, str) and exc_type.startswith("'"):
                findings.append(
                    {
                        'kind': 'SHUTDOWN_EXCEPTION_TYPE_ABNORMAL',
                        'detail': (
                            '关机入口把取消消息字符串当成异常类型传递，'
                            'cancel() 会抛出 TypeError（str not callable）；'
                            f'记录的 exc_type={exc_type}'
                        ),
                        'seq': record['seq'],
                    }
                )
        elif kind == MANAGER_SHUTDOWN_CANCEL_DISPATCHED:
            begins[-1]['cancel_dispatched_seq'] = (
                record['seq'] if begins else None
            )
        elif kind == MANAGER_SHUTDOWN_WAIT_COMPLETE:
            begins[-1]['wait_complete_seq'] = record['seq'] if begins else None
        elif kind == MANAGER_EXECUTORS_SHUTDOWN:
            begins[-1]['executors_shutdown_seq'] = (
                record['seq'] if begins else None
            )

    for begin in begins:
        payload = begin['payload']
        if payload.get('cancel') and 'cancel_dispatched_seq' not in begin:
            findings.append(
                {
                    'kind': 'SHUTDOWN_CANCEL_INTERRUPTED',
                    'detail': '已记录关机开始与取消请求，但没有取消派发完成标记；'
                    '取消循环可能在第一个协调器处异常退出',
                    'seq': begin['seq'],
                }
            )
        if 'executors_shutdown_seq' not in begin:
            findings.append(
                {
                    'kind': 'SHUTDOWN_EXECUTORS_NOT_CLOSED',
                    'detail': '缺少执行器关闭标记；异常可能跳过了 shutdown 的 finally',
                    'seq': begin['seq'],
                }
            )
    return {'trace': trace, 'findings': findings}


def diagnose(records=None, ledger=None, roots=None, hash_files=True):
    """Reconcile ledger evidence with the local filesystem.

    :param records: iterable of evidence record dicts (from a ledger or
        ``read_jsonl``). Ignored when ``ledger`` is supplied.
    :param ledger: a :class:`DiagnosticLedger` to read live records from.
    :param roots: local directories to scan for final/temp files.
    :param hash_files: compute local SHA-256/MD5 for evidence files. This is
        local CPU/IO only; no network requests are ever made.
    :returns: a JSON-serializable diagnostic report dict.
    """
    started = time.perf_counter()
    timings = {}
    if ledger is not None:
        records = ledger.records
    records = list(records or [])

    aggregate_started = time.perf_counter()
    by_transfer = {}
    for record in records:
        transfer_id = record.get('transfer_id')
        if transfer_id is None:
            continue
        by_transfer.setdefault(transfer_id, []).append(record)
    timings['aggregate_ms'] = round(
        (time.perf_counter() - aggregate_started) * 1000, 3
    )

    scan_started = time.perf_counter()
    file_index, files_scanned = scan_filesystem(roots)
    timings['filesystem_scan_ms'] = round(
        (time.perf_counter() - scan_started) * 1000, 3
    )

    stats = {'files_hashed': 0, 'bytes_hashed': 0}
    hash_cache = {}
    global_publishes = [
        record for record in records if record.get('kind') == EXTERNAL_PUBLISH
    ]
    classify_started = time.perf_counter()
    transfers = []
    for transfer_id in sorted(
        by_transfer, key=lambda value: (isinstance(value, str), value)
    ):
        events = sorted(
            by_transfer[transfer_id], key=lambda record: record.get('seq', 0)
        )
        transfers.append(
            _classify_transfer(
                transfer_id,
                events,
                file_index,
                hash_cache,
                hash_files,
                stats,
                global_publishes=global_publishes,
            )
        )
    timings['classify_ms'] = round(
        (time.perf_counter() - classify_started) * 1000, 3
    )

    orphans = _find_orphan_temps(file_index, transfers)
    for orphan in orphans:
        if hash_files:
            try:
                orphan.update(hash_local_file(orphan['path']))
                stats['files_hashed'] += 1
                stats['bytes_hashed'] += orphan['size']
            except OSError:
                pass

    recheck = [
        {
            'transfer_id': item['transfer_id'],
            'operation': item['operation'],
            'bucket': item['bucket'],
            'key': item['key'],
            'target': item['target'],
            'stop_code': item['stop_code'],
            'stop_label_zh': item['stop_label_zh'],
            'reasons': item['recheck_reasons'],
            'recommended_action_zh': item['recommended_action_zh'],
            'provable_version_id': item['credentials']['committed_version_id'],
            'provable_etag': item['credentials']['committed_etag'],
            'objects_to_recheck': item['objects_to_recheck'],
        }
        for item in transfers
        if item['recheck']
    ]
    for orphan in orphans:
        recheck.append(
            {
                'transfer_id': None,
                'operation': None,
                'bucket': None,
                'key': None,
                'target': orphan['path'],
                'stop_code': ORPHAN_TEMP,
                'stop_label_zh': STOP_POINT_LABELS_ZH[ORPHAN_TEMP],
                'reasons': [ORPHAN_TEMP],
                'recommended_action_zh': RECHECK_ACTIONS_ZH[ORPHAN_TEMP],
                'provable_version_id': None,
                'provable_etag': orphan.get('md5'),
                'objects_to_recheck': [orphan['path']],
            }
        )
    divergences = [
        {**divergence, 'transfer_id': item['transfer_id']}
        for item in transfers
        for divergence in item['divergences']
    ]

    stop_counts = {}
    for item in transfers:
        stop_counts[item['stop_code']] = (
            stop_counts.get(item['stop_code'], 0) + 1
        )

    queued_count = sum(
        1 for item in transfers if item['stop_code'] == QUEUED_NOT_DEQUEUED
    )
    completed_count = sum(
        1 for item in transfers if item['stop_code'] == COMPLETED_VERIFIED
    )
    cancelled_clean_count = sum(
        1 for item in transfers if item['stop_code'] == CANCELLED_CLEAN
    )

    timings['total_ms'] = round((time.perf_counter() - started) * 1000, 3)
    shutdown = _analyze_shutdown(records)
    report = {
        'schema': SCHEMA_VERSION,
        'tool': 's3transfer.diagnostics',
        'generated_at': _now_wall_iso(),
        'roots': [os.path.abspath(str(root)) for root in (roots or [])],
        'shutdown': shutdown,
        'summary': {
            'records': len(records),
            'transfers': len(transfers),
            'queued_not_dequeued': queued_count,
            'completed_verified': completed_count,
            'cancelled_clean': cancelled_clean_count,
            'stop_codes': stop_counts,
            'recheck_count': len(recheck),
            'divergence_count': len(divergences),
            'orphan_temp_files': len(orphans),
            'shutdown_findings': len(shutdown['findings']),
            'files_scanned': files_scanned,
            'files_hashed': stats['files_hashed'],
            'bytes_hashed': stats['bytes_hashed'],
            'network_calls_made_by_diagnostic': 0,
            'redownloads_performed': 0,
        },
        'timings_ms': timings,
        'transfers': transfers,
        'orphan_files': orphans,
        'divergences': divergences,
        'recheck': recheck,
    }
    return report


def _md_escape(value):
    text = '' if value is None else str(value)
    return text.replace('|', '\\|').replace('\n', ' ')


def render_markdown(report):
    """Render the report as a Chinese-operator-facing Markdown runbook."""
    summary = report['summary']
    lines = []
    lines.append('# 关停诊断报告（可重演）')
    lines.append('')
    lines.append(f"- 生成时间(UTC)：`{report['generated_at']}`")
    lines.append(f"- 诊断器：`{report['tool']}` / schema `{report['schema']}`")
    lines.append(
        f"- 扫描根目录：{', '.join(f'`{r}`' for r in report['roots']) or '（无）'}"
    )
    lines.append(
        f"- 台账记录 {summary['records']} 条，覆盖传输 {summary['transfers']} 个；"
        f"未出队 {summary['queued_not_dequeued']}，"
        f"正常完成 {summary['completed_verified']}，"
        f"干净取消 {summary['cancelled_clean']}"
    )
    lines.append(
        f"- 下一班复查对象 {summary['recheck_count']} 个；"
        f"三源分歧 {summary['divergence_count']} 处；"
        f"无主临时文件 {summary['orphan_temp_files']} 个"
    )
    lines.append(
        f"- 本机哈希文件 {summary['files_hashed']} 个 / "
        f"{summary['bytes_hashed']} 字节；诊断未发起任何网络请求，"
        f"未重新下载已签正文"
    )
    lines.append('')

    shutdown = report.get('shutdown') or {}
    if shutdown.get('trace'):
        lines.append('## 关机入口轨迹')
        lines.append('')
        for entry in shutdown['trace']:
            payload = entry['payload']
            detail = {
                key: payload[key]
                for key in ('cancel', 'cancel_msg', 'exc_type', 'executors')
                if key in payload
            }
            lines.append(
                f"- seq {entry['seq']} `{entry['kind']}` "
                f"`{_md_escape(json.dumps(detail, ensure_ascii=False, sort_keys=True))}`"
            )
        for finding in shutdown.get('findings', []):
            lines.append(f"- ⚠ `{finding['kind']}`：{finding['detail']}")
        lines.append('')

    lines.append('## 三源对照：日志状态 / 真实文件 / 提交凭据')
    lines.append('')
    lines.append(
        '同一行的三列来自互相独立的证据源，允许给出不同结论；'
        '`停点判定` 是综合后的实际停止位置。'
    )
    lines.append('')
    lines.append(
        '| ID | 入口 | 对象 | 日志/台账状态 | 真实文件 | 提交凭据(VersionId/ETag) | 实际停点 |'
    )
    lines.append('| --- | --- | --- | --- | --- | --- | --- |')
    for item in report['transfers']:
        log = item['log']
        log_text = log['status']
        if log['exception_type']:
            log_text += f"；异常={log['exception_type'].split('.')[-1]}"
        if log['pending_callbacks']:
            log_text += f"；回调未返回×{len(log['pending_callbacks'])}"
        files = item['files']
        if (files.get('final') or {}).get('exists'):
            final = files['final']
            file_text = f"最终文件存在({final['size']}B)"
            if final.get('md5'):
                file_text += f" md5={final['md5'][:12]}…"
        elif (files.get('temp') or {}).get('exists'):
            temp = files['temp']
            file_text = (
                f"仅临时文件({temp['size']}B) {os.path.basename(temp['path'])}"
            )
        else:
            file_text = '无落盘文件'
        cred = item['credentials']
        cred_text = f"{cred['committed_version_id'] or '?'} / {cred['committed_etag'] or '?'}"
        lines.append(
            '| {id} | {op} | {obj} | {log} | {file} | {cred} | {code} |'.format(
                id=_md_escape(item['transfer_id']),
                op=_md_escape(item['operation'] or '-'),
                obj=_md_escape(f"{item['bucket']}/{item['key']}"),
                log=_md_escape(log_text),
                file=_md_escape(file_text),
                cred=_md_escape(cred_text),
                code=_md_escape(
                    f"{item['stop_code']} {item['stop_label_zh']}"
                ),
            )
        )
    lines.append('')

    if report['divergences']:
        lines.append('## 证据分歧（同一显示下的不同结论）')
        lines.append('')
        for divergence in report['divergences']:
            lines.append(
                f"- `{divergence['kind']}`：{divergence['detail']} "
                f"（传输 {divergence.get('transfer_id', '?')}）"
            )
        lines.append('')

    crossing_items = [
        item
        for item in report['transfers']
        if any(
            d['kind'] == 'VERSION_CROSSED_RENAME_AFTER_PUBLISH'
            for d in item['divergences']
        )
    ]
    if crossing_items:
        lines.append('## 版本时序：改名 vs 新班发布')
        lines.append('')
        for item in crossing_items:
            cred = item['credentials']
            for divergence in item['divergences']:
                if (
                    divergence['kind']
                    != 'VERSION_CROSSED_RENAME_AFTER_PUBLISH'
                ):
                    continue
                lines.append(
                    f"- 传输 `{item['transfer_id']}` `{item['bucket']}/{item['key']}`："
                    f"改名序号 {divergence['rename_completed_seq']} 晚于发布序号 "
                    f"{divergence['publish_seq']}（新班版本 "
                    f"`{divergence['publish_version_id']}`）；"
                    f"该次正文的提交凭据为 `{cred['committed_version_id']}` / "
                    f"`{cred['committed_etag']}`，即关机后可证明的目标版本。"
                )
        lines.append('')

    lines.append('## 下一班只需复查的对象')
    lines.append('')
    if not report['recheck']:
        lines.append('- 无：所有传输均为已验证完成或干净取消。')
    else:
        for item in report['recheck']:
            objects = (
                '；'.join(f'`{p}`' for p in item['objects_to_recheck'])
                or '（无本地对象）'
            )
            if item['transfer_id'] is None:
                lines.append(
                    f"- [ ] 无台账临时文件 `{item['target']}` "
                    f"→ `{item['stop_code']}`（{item['stop_label_zh']}）。"
                    f"复查对象：{objects}。处置：{item['recommended_action_zh']}"
                )
                continue
            lines.append(
                f"- [ ] 传输 `{item['transfer_id']}` `{item['bucket']}/{item['key']}` "
                f"→ `{item['stop_code']}`（{item['stop_label_zh']}）。"
                f"可证明版本：`{item['provable_version_id'] or '未知'}`。"
                f"复查对象：{objects}。处置：{item['recommended_action_zh']}"
            )
    lines.append('')

    if report['orphan_files']:
        lines.append('## 无台账临时文件')
        lines.append('')
        for orphan in report['orphan_files']:
            lines.append(
                f"- `{orphan['path']}`（{orphan['size']}B"
                f"{', md5=' + orphan['md5'][:12] + '…' if orphan.get('md5') else ''}）："
                f"{orphan['action_zh']}"
            )
        lines.append('')

    lines.append('## 停点代码表')
    lines.append('')
    for code, label in STOP_POINT_LABELS_ZH.items():
        count = summary['stop_codes'].get(code, 0)
        if count:
            lines.append(f"- `{code}` ×{count}：{label}")
    lines.append('')
    return '\n'.join(lines)


def write_bundle(report, out_dir, basename='report'):
    """Write report.json / report.md / recheck.json into ``out_dir``."""
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, f'{basename}.json')
    md_path = os.path.join(out_dir, f'{basename}.md')
    recheck_path = os.path.join(out_dir, 'recheck.json')
    with open(json_path, 'w', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write('\n')
    with open(md_path, 'w', encoding='utf-8') as handle:
        handle.write(render_markdown(report))
    with open(recheck_path, 'w', encoding='utf-8') as handle:
        json.dump(
            report['recheck'],
            handle,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        handle.write('\n')
    return {'json': json_path, 'markdown': md_path, 'recheck': recheck_path}


def _build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m s3transfer.diagnostics',
        description='Reproducible shutdown diagnostics for s3transfer.',
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    report_parser = subparsers.add_parser(
        'report', help='Reconcile a ledger with local files.'
    )
    report_parser.add_argument(
        '--ledger', required=True, help='Path to events.jsonl ledger.'
    )
    report_parser.add_argument(
        '--root',
        action='append',
        default=[],
        help='Local directory to scan (repeatable).',
    )
    report_parser.add_argument(
        '--out-dir',
        default='diagnostics-out/report',
        help='Directory for report.json/report.md/recheck.json.',
    )
    report_parser.add_argument(
        '--no-hash', action='store_true', help='Skip local content hashing.'
    )

    replay_parser = subparsers.add_parser(
        'replay', help='Run the controlled-order local reproduction scenario.'
    )
    replay_parser.add_argument(
        '--out-dir',
        default='diagnostics-out/replay',
        help='Bundle directory for the replay.',
    )
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == 'report':
        records = read_jsonl(args.ledger)
        report = diagnose(
            records=records, roots=args.root, hash_files=not args.no_hash
        )
        paths = write_bundle(report, args.out_dir)
        summary = report['summary']
        print(f"Diagnostic report written to {paths['markdown']}")
        print(
            f"transfers={summary['transfers']} recheck={summary['recheck_count']} "
            f"divergences={summary['divergence_count']} "
            f"hashed_files={summary['files_hashed']} "
            f"network_calls={summary['network_calls_made_by_diagnostic']}"
        )
        for item in report['recheck']:
            if item['transfer_id'] is None:
                print(f"  - [{item['stop_code']}] orphan {item['target']}")
            else:
                print(
                    f"  - [{item['stop_code']}] {item['transfer_id']} "
                    f"{item['bucket']}/{item['key']} -> {item['recommended_action_zh']}"
                )
        return 0
    if args.command == 'replay':
        from s3transfer.diagnostics_replay import run_controlled_replay

        bundle = run_controlled_replay(out_dir=args.out_dir)
        print(f"Replay bundle: {bundle['out_dir']}")
        print(f"Mid report: {bundle['paths']['mid']['markdown']}")
        print(f"Final report: {bundle['paths']['final']['markdown']}")
        return 0
    parser.error(f'unknown command {args.command}')
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
