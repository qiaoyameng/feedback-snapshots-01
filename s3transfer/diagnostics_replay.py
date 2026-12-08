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
"""Controlled-order local reproduction of the night-shift shutdown incident.

This module is the executable evidence behind the shutdown diagnostic
runbook. It builds a fully local, deterministic collection:

* :class:`CountingLocalVersionedS3` is an in-process, versioned S3 stand-in
  backed by bytes in memory. Every call is counted so the diagnostic can
  prove it never re-downloads a signed body.
* :class:`ScriptedExecutor` is a ``BaseExecutor`` whose tasks stay in an
  explicit FIFO queue until the harness pumps them in a chosen order. This
  makes the exact ordering points (body read done, writes queued, rename
  queued/done, completion callback blocked, new-shift publish interleaved)
  reproducible without sleeps or real network timing.
* :func:`run_controlled_replay` drives the four required coverage cases and
  writes a diagnostic bundle (JSON + Markdown + recheck list + root-cause
  evidence + expectation checks) under an output directory.

It is used by ``scripts/diagnostics/reproduce-shutdown`` and by the unit
tests.
"""

import hashlib
import io
import json
import logging
import os
import shutil
import sys
import threading
import time
from unittest import mock

from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from s3transfer.diagnostics import (
    CALLBACK_PENDING,
    COMPLETED_VERIFIED,
    QUEUED_NOT_DEQUEUED,
    RECOVERED_VERIFIED,
    TEMP_WRITTEN_CANCELLED,
    VERSION_CROSSED,
    DiagnosticLedger,
    diagnose,
    read_jsonl,
    write_bundle,
)
from s3transfer.futures import BaseExecutor
from s3transfer.manager import TransferConfig, TransferManager
from s3transfer.subscribers import BaseSubscriber
from s3transfer.utils import OSUtils

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Local versioned S3 stand-in
# ---------------------------------------------------------------------------


class _FakeEvents:
    def register_first(self, *args, **kwargs):
        return None

    def register_last(self, *args, **kwargs):
        return None

    def register(self, *args, **kwargs):
        return None


class _FakeClientConfig:
    request_checksum_calculation = 'when_supported'
    response_checksum_validation = 'when_supported'


class _FakeMeta:
    events = _FakeEvents()
    config = _FakeClientConfig()


class CountingLocalVersionedS3:
    """Deterministic, versioned S3 client subset backed by local bytes."""

    def __init__(self):
        self.meta = _FakeMeta()
        self._versions = {}
        self._current = {}
        self.calls = []

    def add_version(self, bucket, key, version_id, body, make_current=True):
        etag = hashlib.md5(body).hexdigest()
        self._versions.setdefault((bucket, key), {})[version_id] = {
            'body': bytes(body),
            'etag': etag,
        }
        if make_current:
            self._current[(bucket, key)] = version_id
        return etag

    def publish(self, bucket, key, version_id):
        versions = self._versions[(bucket, key)]
        if version_id not in versions:
            raise KeyError(f'unknown version {version_id} for {bucket}/{key}')
        self._current[(bucket, key)] = version_id
        return version_id

    def call_count(self, method=None):
        if method is None:
            return len(self.calls)
        return sum(1 for name, _kwargs in self.calls if name == method)

    def _record(self, method, kwargs):
        self.calls.append((method, dict(kwargs)))

    def _resolve(self, bucket, key, version_id):
        current = self._current[(bucket, key)]
        chosen = version_id or current
        return chosen, self._versions[(bucket, key)][chosen]

    @staticmethod
    def _precondition_failure():
        return ClientError(
            {
                'Error': {
                    'Code': 'PreconditionFailed',
                    'Message': 'ETag mismatch',
                },
                'ResponseMetadata': {},
            },
            'GetObject',
        )

    def head_object(self, Bucket, Key, **kwargs):
        self._record('head_object', {'Bucket': Bucket, 'Key': Key, **kwargs})
        version_id, obj = self._resolve(Bucket, Key, kwargs.get('VersionId'))
        return {
            'ContentLength': len(obj['body']),
            'ETag': f'"{obj["etag"]}"',
            'VersionId': version_id,
            'LastModified': '2026-12-09T00:00:00Z',
        }

    def get_object(
        self, Bucket, Key, Range=None, IfMatch=None, VersionId=None, **kwargs
    ):
        self._record(
            'get_object',
            {
                'Bucket': Bucket,
                'Key': Key,
                'Range': Range,
                'IfMatch': IfMatch,
                'VersionId': VersionId,
            },
        )
        version_id, obj = self._resolve(Bucket, Key, VersionId)
        body = obj['body']
        total = len(body)
        if IfMatch is not None:
            expected = str(IfMatch).strip('"')
            if expected != obj['etag']:
                raise self._precondition_failure()
        if Range:
            spec = Range[len('bytes=') :]
            start_text, end_text = spec.split('-', 1)
            start = int(start_text)
            end = int(end_text) if end_text else total - 1
            slice_body = body[start : end + 1]
            return {
                'Body': StreamingBody(io.BytesIO(slice_body), len(slice_body)),
                'ETag': f'"{obj["etag"]}"',
                'VersionId': version_id,
                'ContentLength': len(slice_body),
                'ContentRange': f'bytes {start}-{end}/{total}',
            }
        return {
            'Body': StreamingBody(io.BytesIO(body), total),
            'ETag': f'"{obj["etag"]}"',
            'VersionId': version_id,
            'ContentLength': total,
        }


# ---------------------------------------------------------------------------
# Deterministic executor with explicit pump order
# ---------------------------------------------------------------------------


class ScriptedFuture:
    """A future that only completes when the harness pumps its task."""

    def __init__(self):
        self._result = None
        self._exception = None
        self._traceback = None
        self._done = False
        self._done_callbacks = []

    def set_result(self, result):
        self._result = result
        self._set_done()

    def set_exception_info(self, exception, traceback):
        self._exception = exception
        self._traceback = traceback
        self._set_done()

    def result(self, timeout=None):
        if self._exception:
            raise self._exception.with_traceback(self._traceback)
        return self._result

    def done(self):
        return self._done

    def add_done_callback(self, fn):
        if self._done:
            fn(self)
        else:
            self._done_callbacks.append(fn)

    def _set_done(self):
        self._done = True
        callbacks = self._done_callbacks
        self._done_callbacks = []
        for callback in callbacks:
            callback(self)


class ScriptedExecutor(BaseExecutor):
    """Executor that queues tasks and runs them only when pumped."""

    def __init__(self, max_workers=None):
        self._max_workers = max_workers
        self._queue = []
        self._lock = threading.Lock()

    def submit(self, fn, *args, **kwargs):
        future = ScriptedFuture()
        with self._lock:
            self._queue.append((fn, args, kwargs, future))
        return future

    def shutdown(self, wait=True):
        return None

    def pending_count(self):
        with self._lock:
            return len(self._queue)

    def _execute_item(self, item):
        fn, args, kwargs, future = item
        try:
            result = fn(*args, **kwargs)
            future.set_result(result)
        except Exception:  # mirror NonThreadedExecutor capture semantics
            _exc, _tb = sys.exc_info()[1:]
            future.set_exception_info(_exc, _tb)

    def run_next(self):
        """Run the oldest queued task in this executor. Returns False empty."""
        with self._lock:
            if not self._queue:
                return False
            item = self._queue.pop(0)
        self._execute_item(item)
        return True

    def run_matching(self, predicate):
        """Run queued tasks selected by ``predicate(task)`` in queue order.

        Non-matching tasks (for example another transfer's pending rename)
        remain queued, which is what lets the harness freeze a precise
        cross-transfer ordering point.
        """
        pumped = 0
        while True:
            with self._lock:
                selected = None
                for index, item in enumerate(self._queue):
                    if predicate(item[0]):
                        selected = self._queue.pop(index)
                        break
            if selected is None:
                return pumped
            self._execute_item(selected)
            pumped += 1

    def run_all(self):
        pumped = 0
        while self.run_next():
            pumped += 1
        return pumped


def task_matches(task, transfer_id=None, task_class=None):
    if task_class is not None and type(task).__name__ != task_class:
        return False
    if (
        transfer_id is not None
        and getattr(task, 'transfer_id', None) != transfer_id
    ):
        return False
    return True


class ScriptedScheduler:
    """Pump the manager's three executors in a controlled order."""

    def __init__(self, manager):
        self.manager = manager
        self.submission = manager._submission_executor._executor
        self.request = manager._request_executor._executor
        self.io = manager._io_executor._executor

    def pump(self, queue, count=1):
        pumped = 0
        for _ in range(count):
            if not queue.run_next():
                break
            pumped += 1
        return pumped

    def pump_tasks(self, queue, transfer_id=None, task_class=None):
        return queue.run_matching(
            lambda task: task_matches(
                task, transfer_id=transfer_id, task_class=task_class
            )
        )

    def drain(self, max_tasks=200000):
        total = 0
        while total < max_tasks:
            progressed = False
            for queue in (self.submission, self.request, self.io):
                while queue.run_next():
                    total += 1
                    progressed = True
                    if total >= max_tasks:
                        return total
            if not progressed:
                break
        return total

    def pending_counts(self):
        return {
            'submission': self.submission.pending_count(),
            'request': self.request.pending_count(),
            'io': self.io.pending_count(),
        }

    def wait_for_record(self, ledger, kind, timeout=10.0, **match):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for record in ledger.records:
                if record['kind'] != kind:
                    continue
                payload = record.get('payload') or {}
                if all(
                    payload.get(key) == value for key, value in match.items()
                ):
                    return record
            time.sleep(0.005)
        raise AssertionError(
            f'timed out waiting for ledger event {kind} {match}; '
            f'last pending={self.pending_counts()}'
        )


# ---------------------------------------------------------------------------
# Blocking done subscriber (the "completion callback did not return" copy)
# ---------------------------------------------------------------------------


class GateDoneSubscriber(BaseSubscriber):
    def __init__(self, wait_timeout=30.0):
        self.entered = threading.Event()
        self.release_gate = threading.Event()
        self.wait_timeout = wait_timeout
        self.invocations = 0

    def on_done(self, future, **kwargs):
        self.invocations += 1
        self.entered.set()
        self.release_gate.wait(timeout=self.wait_timeout)


# ---------------------------------------------------------------------------
# Root-cause demonstration of the shutdown forwarding defect
# ---------------------------------------------------------------------------


def _shutdown_executors_quietly(manager):
    for executor in (
        manager._submission_executor,
        manager._request_executor,
        manager._io_executor,
    ):
        try:
            executor.shutdown()
        except Exception:
            logger.debug('cleanup executor shutdown failed', exc_info=True)


def demonstrate_shutdown_type_bug():
    """Prove the pre-fix forwarding raises a TypeError and the fix is typed."""
    from s3transfer.futures import TransferCoordinator

    evidence = {'buggy_forwarding': None, 'fixed_public_shutdown': None}

    buggy_manager = TransferManager(mock.Mock())
    buggy_coordinator = TransferCoordinator(transfer_id=9001)
    buggy_manager._coordinator_controller.add_transfer_coordinator(
        buggy_coordinator
    )
    try:
        # Exact pre-fix body of TransferManager.shutdown:
        #   self._shutdown(cancel, cancel, cancel_msg)
        buggy_manager._shutdown(True, True, 'night stop')
        evidence['buggy_forwarding'] = {'raised': False}
    except BaseException as exc:  # noqa: BLE001 - the defect is the point
        evidence['buggy_forwarding'] = {
            'raised': True,
            'exception_type': f'{type(exc).__module__}.{type(exc).__name__}',
            'message': str(exc),
            'expected_root_cause': "'str' object is not callable",
        }
    finally:
        _shutdown_executors_quietly(buggy_manager)

    fixed_manager = TransferManager(mock.Mock())
    fixed_coordinator = TransferCoordinator(transfer_id=9002)
    fixed_manager._coordinator_controller.add_transfer_coordinator(
        fixed_coordinator
    )
    fixed_manager.shutdown(cancel=True, cancel_msg='night stop')
    evidence['fixed_public_shutdown'] = {
        'raised': False,
        'coordinator_status': fixed_coordinator.status,
        'exception_type': (
            f'{type(fixed_coordinator.exception).__module__}.'
            f'{type(fixed_coordinator.exception).__name__}'
            if fixed_coordinator.exception is not None
            else None
        ),
        'exception_message': str(fixed_coordinator.exception or ''),
    }
    return evidence


# ---------------------------------------------------------------------------
# Scenario content
# ---------------------------------------------------------------------------


def _v1_body():
    return (
        b'{"version":"v1","shift":"night-old","note":"old queue bytes",'
        b'"padding":"' + b'1' * 120 + b'"} \n'
    )


def _v2_body():
    return (
        b'{"version":"v2","shift":"day-new","note":"new shift publish",'
        b'"padding":"' + b'2' * 120 + b'"} \n'
    )


def _cancel_body(tag, fill):
    return f'{tag}-NIGHT-MANUAL-CANCEL-BODY-'.encode() + bytes([fill]) * 179


def _ok_body():
    return b'OK-ORIGINALLY-COMPLETED-' + b'o' * 12


# ---------------------------------------------------------------------------
# Deterministic filesystem helpers
# ---------------------------------------------------------------------------


class DeterministicOSUtils(OSUtils):
    """OSUtils that writes through immediately.

    The production download path keeps the temp file in a buffered Python
    file object and only flushes on close (which the final rename task does).
    At a deliberately frozen ordering point (writes done, rename not
    pumped) the last buffered chunk would not yet be visible via stat/hash.
    Using unbuffered opens in the controlled collection makes every pumped
    write durable at its exact ordering point, so the reproduced forensic
    state is deterministic and the diagnostic hashes the same bytes the
    manager wrote.
    """

    def open(self, filename, mode):
        return open(filename, mode, buffering=0)


# ---------------------------------------------------------------------------
# Main replay
# ---------------------------------------------------------------------------


def run_controlled_replay(out_dir, run_id='night-replay-001'):
    out = os.path.abspath(out_dir)
    # The bundle is fully reproducible: reset the dedicated output tree so
    # repeated runs (and the executable wrapper with its default path) do
    # not see files recovered by a previous iteration.
    shutil.rmtree(out, ignore_errors=True)
    evidence_dir = os.path.join(out, 'evidence')
    work_dir = os.path.join(out, 'work')
    out_files_dir = os.path.join(work_dir, 'out')
    reports_dir = os.path.join(out, 'reports')
    os.makedirs(evidence_dir, exist_ok=True)
    os.makedirs(out_files_dir, exist_ok=True)
    os.makedirs(reports_dir, exist_ok=True)

    ledger_path = os.path.join(evidence_dir, 'events.jsonl')
    log_path = os.path.join(evidence_dir, 's3transfer.log')

    log_handler = logging.FileHandler(log_path, mode='w', encoding='utf-8')
    log_handler.setFormatter(
        logging.Formatter('%(asctime)s %(name)s %(levelname)s %(message)s')
    )
    s3_logger = logging.getLogger('s3transfer')
    previous_level = s3_logger.level
    s3_logger.setLevel(logging.DEBUG)
    s3_logger.addHandler(log_handler)

    ledger = DiagnosticLedger(path=ledger_path, run_id=run_id)
    client = CountingLocalVersionedS3()

    etag_v1 = client.add_version(
        'night', 'reports/night.json', 'v1', _v1_body()
    )
    # v2 exists in the version store but is not current until the new shift
    # publishes it at the controlled ordering point.
    etag_v2 = client.add_version(
        'night', 'reports/night.json', 'v2', _v2_body(), make_current=False
    )
    etag_c1 = client.add_version(
        'night', 'manual/c1.bin', 'v1', _cancel_body('C1', ord('z'))
    )
    client.add_version(
        'night', 'manual/c2.bin', 'v1', _cancel_body('C2', ord('q'))
    )
    etag_ok = client.add_version('night', 'done/ok.bin', 'v1', _ok_body())
    client.add_version(
        'night', 'queue/wait.bin', 'v1', b'queued-but-never-dequeued'
    )

    config = TransferConfig(
        multipart_threshold=64,
        multipart_chunksize=64,
        max_request_concurrency=4,
        max_submission_concurrency=2,
        max_request_queue_size=1000,
        max_submission_queue_size=1000,
        max_io_queue_size=1000,
        io_chunksize=64,
        num_download_attempts=2,
    )
    manager = TransferManager(
        client,
        config=config,
        osutil=DeterministicOSUtils(),
        executor_cls=ScriptedExecutor,
        diagnostics=ledger,
    )
    scheduler = ScriptedScheduler(manager)

    targets = {
        'done': os.path.join(out_files_dir, 'done-ok.bin'),
        'c1': os.path.join(out_files_dir, 'manual-c1.bin'),
        'c2': os.path.join(out_files_dir, 'manual-c2.bin'),
        'old_version': os.path.join(out_files_dir, 'night-report.json'),
        'new_version': os.path.join(out_files_dir, 'night-v2.json'),
        'queued': os.path.join(out_files_dir, 'queued-wait.bin'),
    }

    # --- Case D (already completed): a small non-ranged download driven to
    # full completion before the incident batch. -------------------------
    f_done = manager.download('night', 'done/ok.bin', targets['done'])
    scheduler.drain()
    assert f_done.done(), 'done case future should complete'
    f_done.result()
    assert os.path.exists(targets['done'])
    assert (
        hashlib.md5(open(targets['done'], 'rb').read()).hexdigest() == etag_ok
    )

    # --- Case B1: manually cancelled job whose full body is in the temp
    # file but the rename task was never pumped (hard stop ordering). -----
    f_c1 = manager.download('night', 'manual/c1.bin', targets['c1'])
    c1_id = f_c1.meta.transfer_id
    scheduler.pump(scheduler.submission)
    scheduler.pump_tasks(scheduler.request, transfer_id=c1_id)
    scheduler.pump_tasks(
        scheduler.io, transfer_id=c1_id, task_class='IOWriteTask'
    )  # the write tasks only; c1 rename stays queued
    temp_c1 = None
    for record in ledger.records:
        if (
            record['kind'] == 'temp_allocated'
            and record.get('transfer_id') == c1_id
        ):
            temp_c1 = record['payload']['temp_path']
    assert temp_c1 is not None and os.path.exists(temp_c1), (
        'c1 temp file should exist after writes'
    )
    assert os.path.getsize(temp_c1) == len(_cancel_body('C1', ord('z'))), (
        'c1 temp size',
        temp_c1,
        os.path.getsize(temp_c1),
        len(_cancel_body('C1', ord('z'))),
    )
    assert not os.path.exists(targets['c1'])
    f_c1.cancel('manual cancel c1, one by one')

    # --- Case B2: rename completed and final file committed, but the user
    # done callback blocks and never returns. -----------------------------
    gate_subscriber = GateDoneSubscriber()
    f_c2 = manager.download(
        'night',
        'manual/c2.bin',
        targets['c2'],
        subscribers=[gate_subscriber],
    )
    c2_id = f_c2.meta.transfer_id
    scheduler.pump(scheduler.submission)
    scheduler.pump_tasks(scheduler.request, transfer_id=c2_id)
    scheduler.pump_tasks(
        scheduler.io, transfer_id=c2_id, task_class='IOWriteTask'
    )  # four writes; c2 rename is the matching next task
    rename_thread = threading.Thread(
        target=scheduler.pump_tasks,
        args=(scheduler.io,),
        kwargs={'transfer_id': c2_id, 'task_class': 'IORenameFileTask'},
        name='c2-rename-pump',
    )
    rename_thread.start()
    if not gate_subscriber.entered.wait(timeout=10):
        raise AssertionError('c2 blocking done callback was not entered')
    scheduler.wait_for_record(
        ledger, 'callback_begin', callback='partial:on_done'
    )
    assert os.path.exists(targets['c2']), 'c2 final file should be renamed'

    # --- Case C: old-queue rename ordered after the new-shift publish of
    # a new version; the GET credentials still prove the old version. -----
    f_old = manager.download(
        'night', 'reports/night.json', targets['old_version']
    )
    old_id = f_old.meta.transfer_id
    scheduler.pump(scheduler.submission)
    scheduler.pump_tasks(scheduler.request, transfer_id=old_id)
    scheduler.pump_tasks(
        scheduler.io, transfer_id=old_id, task_class='IOWriteTask'
    )  # writes only; old rename not yet executed
    # The new shift publishes v2 while the old transfer is mid-flight.
    client.publish('night', 'reports/night.json', 'v2')
    ledger.record(
        'external_publish',
        bucket='night',
        key='reports/night.json',
        version_id='v2',
        etag=etag_v2,
        label='new-shift-publish',
    )
    scheduler.pump_tasks(
        scheduler.io, transfer_id=old_id, task_class='IORenameFileTask'
    )  # old queue rename now lands after the publish

    # The new shift's own job fetches the published v2 and completes.
    f_new = manager.download(
        'night', 'reports/night.json', targets['new_version']
    )
    new_id = f_new.meta.transfer_id
    scheduler.pump(scheduler.submission)
    scheduler.pump_tasks(scheduler.request, transfer_id=new_id)
    scheduler.pump_tasks(scheduler.io, transfer_id=new_id)
    f_new.result()
    assert (
        hashlib.md5(open(targets['new_version'], 'rb').read()).hexdigest()
        == etag_v2
    )

    # --- Case D (not yet dequeued): submitted last, submission task never
    # pumped. --------------------------------------------------------------
    f_queued = manager.download('night', 'queue/wait.bin', targets['queued'])

    # --- Mid-incident diagnostic, read from the persisted JSONL exactly as
    # the second shift would read it after the night process is gone. -----
    ledger.flush()
    mid_records = read_jsonl(ledger_path)
    report_mid = diagnose(
        records=mid_records, roots=[out_files_dir], hash_files=True
    )
    paths_mid = write_bundle(report_mid, os.path.join(reports_dir, 'mid'))

    root_cause = demonstrate_shutdown_type_bug()
    with open(
        os.path.join(evidence_dir, 'root-cause.json'), 'w', encoding='utf-8'
    ) as handle:
        json.dump(
            root_cause, handle, ensure_ascii=False, indent=2, sort_keys=True
        )
        handle.write('\n')

    checks = _evaluate_expectations(
        report_mid, root_cause, client, etag_v1, etag_v2, targets, temp_c1
    )
    with open(
        os.path.join(out, 'expectations.json'), 'w', encoding='utf-8'
    ) as handle:
        json.dump(checks, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write('\n')
    if not all(check['passed'] for check in checks['checks']):
        failed = [c for c in checks['checks'] if not c['passed']]
        raise AssertionError(f'replay expectation failures: {failed}')

    # --- Next-shift disposition: release the blocked callback; verify the
    # c1 temp bytes against the recorded credential and recover with a
    # local rename only (zero new S3 calls). ------------------------------
    calls_before_recovery = client.call_count()
    gate_subscriber.release_gate.set()
    rename_thread.join(timeout=10)
    if rename_thread.is_alive():
        raise AssertionError('c2 rename pump thread did not finish after gate')

    c1_temp_hash = hashlib.md5(open(temp_c1, 'rb').read()).hexdigest()
    c1_verified = c1_temp_hash == etag_c1
    if not c1_verified:
        raise AssertionError('c1 temp content does not match recorded ETag')
    os.rename(temp_c1, targets['c1'])
    ledger.record(
        'manual_recovery',
        transfer_id=f_c1.meta.transfer_id,
        action='verified_temp_renamed_by_next_shift',
        temp_path=temp_c1,
        final_path=targets['c1'],
        md5=c1_temp_hash,
        verified=True,
    )

    # Disposition the never-dequeued job by cancelling it; then drain all
    # remaining scripted tasks so coordinator announcements/cleanups run.
    f_queued.cancel('next shift disposition: cancel queued job')
    scheduler.drain()
    manager.shutdown(cancel=False)
    ledger.close()
    log_handler.close()
    s3_logger.removeHandler(log_handler)
    s3_logger.setLevel(previous_level)

    calls_after_recovery = client.call_count()
    recovery_no_download = calls_after_recovery == calls_before_recovery

    final_records = read_jsonl(ledger_path)
    report_final = diagnose(
        records=final_records, roots=[out_files_dir], hash_files=True
    )
    paths_final = write_bundle(
        report_final, os.path.join(reports_dir, 'final')
    )

    final_checks = _evaluate_final_expectations(
        report_final,
        recovery_no_download,
        calls_before_recovery,
        calls_after_recovery,
    )
    with open(
        os.path.join(out, 'final-expectations.json'), 'w', encoding='utf-8'
    ) as handle:
        json.dump(
            final_checks, handle, ensure_ascii=False, indent=2, sort_keys=True
        )
        handle.write('\n')
    if not all(check['passed'] for check in final_checks['checks']):
        failed = [c for c in final_checks['checks'] if not c['passed']]
        raise AssertionError(f'final expectation failures: {failed}')

    summary = {
        'out_dir': out,
        'ledger_path': ledger_path,
        'log_path': log_path,
        'paths': {
            'mid': paths_mid,
            'final': paths_final,
            'root_cause': os.path.join(evidence_dir, 'root-cause.json'),
            'expectations': os.path.join(out, 'expectations.json'),
            'final_expectations': os.path.join(out, 'final-expectations.json'),
        },
        'mid_summary': report_mid['summary'],
        'final_summary': report_final['summary'],
        'root_cause': root_cause,
        'client_calls_total': client.call_count(),
        'recovery_zero_new_calls': recovery_no_download,
        'checks': checks,
        'final_checks': final_checks,
    }
    with open(
        os.path.join(out, 'bundle-summary.json'), 'w', encoding='utf-8'
    ) as handle:
        json.dump(
            summary, handle, ensure_ascii=False, indent=2, sort_keys=True
        )
        handle.write('\n')
    return summary


def _transfer_by_id(report, transfer_id):
    for item in report['transfers']:
        if item['transfer_id'] == transfer_id:
            return item
    raise KeyError(f'transfer {transfer_id} not in report')


def _check(name, condition, detail=''):
    return {'name': name, 'passed': bool(condition), 'detail': detail}


def _evaluate_expectations(
    report, root_cause, client, etag_v1, etag_v2, targets, temp_c1
):
    by_id = {item['transfer_id']: item for item in report['transfers']}
    checks = []

    expected_codes = {
        0: COMPLETED_VERIFIED,
        1: TEMP_WRITTEN_CANCELLED,
        2: CALLBACK_PENDING,
        3: VERSION_CROSSED,
        4: COMPLETED_VERIFIED,
        5: QUEUED_NOT_DEQUEUED,
    }
    for transfer_id, expected_code in expected_codes.items():
        item = by_id[transfer_id]
        checks.append(
            _check(
                f'mid-t{transfer_id}-stop-{expected_code}',
                item['stop_code'] == expected_code,
                f"got {item['stop_code']}",
            )
        )

    mid_recheck_ids = {item['transfer_id'] for item in report['recheck']}
    checks.append(
        _check(
            'mid-recheck-exactly-segment',
            mid_recheck_ids == {1, 2, 3, 5},
            f'got {sorted(mid_recheck_ids)}',
        )
    )

    t2 = by_id[2]
    checks.append(
        _check(
            't2-log-success-but-callback-pending',
            t2['log']['status'] == 'success'
            and bool(t2['log']['pending_callbacks'])
            and any(
                d['kind'] == 'CALLBACK_PENDING_WHILE_LOG_SUCCESS'
                for d in t2['divergences']
            ),
            json.dumps(t2['log'], ensure_ascii=False),
        )
    )

    t3 = by_id[3]
    checks.append(
        _check(
            't3-provable-old-version-v1',
            t3['credentials']['committed_version_id'] == 'v1'
            and t3['credentials']['committed_etag'] == etag_v1
            and any(
                d['kind'] == 'VERSION_CROSSED_RENAME_AFTER_PUBLISH'
                for d in t3['divergences']
            ),
            json.dumps(t3['credentials'], ensure_ascii=False),
        )
    )
    checks.append(
        _check(
            't3-rename-after-publish-ordering',
            any(c['rename_after_publish'] for c in t3['ordering']),
            json.dumps(t3['ordering'], ensure_ascii=False),
        )
    )
    checks.append(
        _check(
            't3-final-bytes-are-v1',
            os.path.exists(targets['old_version'])
            and hashlib.md5(
                open(targets['old_version'], 'rb').read()
            ).hexdigest()
            == etag_v1,
            targets['old_version'],
        )
    )

    t4 = by_id[4]
    checks.append(
        _check(
            't4-new-shift-version-v2-completed',
            t4['stop_code'] == COMPLETED_VERIFIED
            and t4['credentials']['committed_version_id'] == 'v2'
            and t4['credentials']['committed_etag'] == etag_v2,
        )
    )

    t5 = by_id[5]
    checks.append(
        _check(
            't5-never-dequeued-covered',
            t5['stop_code'] == QUEUED_NOT_DEQUEUED
            and t5['log']['status'] == 'not-started',
        )
    )

    checks.append(
        _check(
            'c1-temp-bytes-complete',
            os.path.exists(temp_c1)
            and hashlib.md5(open(temp_c1, 'rb').read()).hexdigest()
            == by_id[1]['credentials']['committed_etag'],
        )
    )

    checks.append(
        _check(
            'root-cause-buggy-forwarding-typeerror',
            root_cause['buggy_forwarding']['raised']
            and root_cause['buggy_forwarding']['exception_type']
            == 'builtins.TypeError'
            and 'str' in root_cause['buggy_forwarding']['message'],
            json.dumps(root_cause['buggy_forwarding'], ensure_ascii=False),
        )
    )
    checks.append(
        _check(
            'root-cause-fixed-shutdown-typed-cancel',
            not root_cause['fixed_public_shutdown']['raised']
            and root_cause['fixed_public_shutdown']['coordinator_status']
            == 'cancelled'
            and root_cause['fixed_public_shutdown']['exception_type']
            == 'concurrent.futures._base.CancelledError'
            and root_cause['fixed_public_shutdown']['exception_message']
            == 'night stop',
            json.dumps(
                root_cause['fixed_public_shutdown'], ensure_ascii=False
            ),
        )
    )

    checks.append(
        _check(
            'diagnostic-makes-no-network-calls',
            report['summary']['network_calls_made_by_diagnostic'] == 0
            and report['summary']['redownloads_performed'] == 0,
        )
    )
    checks.append(
        _check(
            'local-collection-used-fake-s3',
            client.call_count('get_object') >= 6
            and client.call_count('head_object') >= 5,
            f"calls={client.calls}",
        )
    )
    return {'checks': checks}


def _evaluate_final_expectations(
    report_final, recovery_no_download, calls_before, calls_after
):
    by_id = {item['transfer_id']: item for item in report_final['transfers']}
    checks = []
    checks.append(
        _check(
            'final-t1-recovered-verified',
            by_id[1]['stop_code'] == RECOVERED_VERIFIED,
            by_id[1]['stop_code'],
        )
    )
    checks.append(
        _check(
            'final-t2-callback-returned-completed',
            by_id[2]['stop_code'] == COMPLETED_VERIFIED
            and not by_id[2]['log']['pending_callbacks'],
            by_id[2]['stop_code'],
        )
    )
    checks.append(
        _check(
            'final-t3-still-version-crossing',
            by_id[3]['stop_code'] == VERSION_CROSSED,
            by_id[3]['stop_code'],
        )
    )
    checks.append(
        _check(
            'final-t5-clean-cancelled',
            by_id[5]['stop_code'] == 'CANCELLED_CLEAN',
            by_id[5]['stop_code'],
        )
    )
    final_recheck_ids = {
        item['transfer_id'] for item in report_final['recheck']
    }
    checks.append(
        _check(
            'final-recheck-only-version-crossing',
            final_recheck_ids == {3},
            f'got {sorted(final_recheck_ids)}',
        )
    )
    checks.append(
        _check(
            'recovery-did-not-redownload',
            recovery_no_download and calls_after == calls_before,
            f'calls before={calls_before} after={calls_after}',
        )
    )
    return {'checks': checks}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog='python -m s3transfer.diagnostics_replay',
        description='Run the controlled-order shutdown replay.',
    )
    parser.add_argument('--out-dir', default='diagnostics-out/replay')
    args = parser.parse_args(argv)
    summary = run_controlled_replay(args.out_dir)
    print(f"Replay bundle: {summary['out_dir']}")
    print(f"Mid report:   {summary['paths']['mid']['markdown']}")
    print(f"Final report:  {summary['paths']['final']['markdown']}")
    print(
        f"Mid summary: recheck={summary['mid_summary']['recheck_count']} "
        f"divergences={summary['mid_summary']['divergence_count']}"
    )
    print(
        f"Final summary: recheck={summary['final_summary']['recheck_count']} "
        f"divergences={summary['final_summary']['divergence_count']}"
    )
    failed = [c for c in summary['checks']['checks'] if not c['passed']]
    failed += [c for c in summary['final_checks']['checks'] if not c['passed']]
    if failed:
        for check in failed:
            print(f"FAIL {check['name']}: {check['detail']}")
        return 1
    print('All controlled replay expectations passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
