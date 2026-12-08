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
import hashlib
import inspect
import json
from pathlib import Path
from unittest import mock

import pytest

from s3transfer import diagnostics as diag
from s3transfer.diagnostics import (
    ANNOUNCE_BEGIN,
    ANNOUNCE_COMPLETE,
    BODY_COMPLETE,
    CALLBACK_BEGIN,
    CALLBACK_END,
    CALLBACK_PENDING,
    CANCELLED_CLEAN,
    COMPLETED_VERIFIED,
    COORDINATOR_STATE,
    CREDENTIAL_GET,
    EXTERNAL_PUBLISH,
    MANAGER_SHUTDOWN_BEGIN,
    ORPHAN_TEMP,
    QUEUED_NOT_DEQUEUED,
    RENAME_COMPLETED,
    TEMP_ALLOCATED,
    TEMP_WRITTEN_CANCELLED,
    TRANSFER_SUBMITTED,
    VERSION_CROSSED,
    DiagnosticLedger,
    diagnose,
    read_jsonl,
    render_markdown,
)
from s3transfer.diagnostics import (
    main as diagnostics_main,
)
from s3transfer.diagnostics_bench import measure_queue_segment
from s3transfer.diagnostics_replay import (
    CountingLocalVersionedS3,
    run_controlled_replay,
)
from s3transfer.exceptions import CancelledError
from s3transfer.futures import TransferCoordinator
from s3transfer.manager import TransferConfig, TransferManager


class RecordBuilder:
    """Build ordered evidence records with a monotonic sequence."""

    def __init__(self, run_id='unit-test'):
        self.seq = 0
        self.run_id = run_id
        self.records = []

    def add(self, kind, transfer_id=1, **payload):
        self.seq += 1
        record = {
            'seq': self.seq,
            'run_id': self.run_id,
            'ts_wall': '2026-12-09T00:00:00+00:00',
            'ts_ns': self.seq,
            'thread': 'MainThread',
            'kind': kind,
            'transfer_id': transfer_id,
            'payload': payload,
        }
        self.records.append(record)
        return record


def md5_hex(body):
    return hashlib.md5(body).hexdigest()


def write_file(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, str):
        body = body.encode()
    path.write_bytes(body)
    return path


def test_ledger_assigns_ordered_seq_and_roundtrips_jsonl(tmp_path):
    ledger_path = tmp_path / 'events.jsonl'
    with DiagnosticLedger(path=str(ledger_path), run_id='r1') as ledger:
        first = ledger.record('event_a', transfer_id=1, value='x')
        second = ledger.record('event_b', transfer_id=1, value=2)
        ledger.flush()
    assert first['seq'] == 1
    assert second['seq'] == 2
    records = read_jsonl(str(ledger_path))
    assert [record['seq'] for record in records] == [1, 2]
    assert records[0]['kind'] == 'event_a'
    assert records[0]['payload'] == {'value': 'x'}
    assert records[1]['payload']['value'] == 2


def test_in_memory_ledger_records_are_available():
    ledger = DiagnosticLedger(path=None)
    ledger.record('only', transfer_id=3)
    records = ledger.records
    assert len(records) == 1
    # The returned list is a snapshot.
    records.append('mutated')
    assert len(ledger.records) == 1


def test_queued_not_dequeued_is_covered_in_inventory(tmp_path):
    builder = RecordBuilder()
    target = tmp_path / 'queued.bin'
    builder.add(
        TRANSFER_SUBMITTED,
        transfer_id=7,
        operation='download',
        bucket='night',
        key='queue/wait.bin',
        target=str(target),
        target_is_path=True,
    )
    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    assert report['summary']['transfers'] == 1
    item = report['transfers'][0]
    assert item['transfer_id'] == 7
    assert item['stop_code'] == QUEUED_NOT_DEQUEUED
    assert item['recheck'] is True
    assert report['summary']['queued_not_dequeued'] == 1
    assert report['summary']['completed_verified'] == 0


def test_completed_download_three_sources_agree(tmp_path):
    body = b'completed-body-bytes' * 4
    etag = md5_hex(body)
    final_path = write_file(tmp_path / 'out' / 'done.bin', body)
    temp_path = tmp_path / 'out' / 'done.bin.12345678'
    builder = RecordBuilder()
    builder.add(
        TRANSFER_SUBMITTED,
        operation='download',
        bucket='b',
        key='k',
        target=str(final_path),
        target_is_path=True,
    )
    builder.add(COORDINATOR_STATE, status='queued')
    builder.add(COORDINATOR_STATE, status='running')
    builder.add(
        CREDENTIAL_GET,
        version_id='v-1',
        etag=f'"{etag}"',
        content_length=len(body),
        part_index=0,
    )
    builder.add(
        BODY_COMPLETE,
        bytes_read=len(body),
        version_id='v-1',
        etag=f'"{etag}"',
        part_index=0,
    )
    builder.add(
        TEMP_ALLOCATED, temp_path=str(temp_path), final_path=str(final_path)
    )
    builder.add(
        RENAME_COMPLETED,
        temp_path=str(temp_path),
        final_path=str(final_path),
        size=len(body),
    )
    builder.add(COORDINATOR_STATE, status='success')
    builder.add(ANNOUNCE_BEGIN, status='success')
    builder.add(
        CALLBACK_BEGIN,
        phase='done',
        index=0,
        callback='remove_transfer_coordinator',
    )
    builder.add(
        CALLBACK_END,
        phase='done',
        index=0,
        callback='remove_transfer_coordinator',
    )
    builder.add(ANNOUNCE_COMPLETE, status='success')

    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    item = report['transfers'][0]
    assert item['stop_code'] == COMPLETED_VERIFIED
    assert item['recheck'] is False
    assert item['sources_agree'] is True
    assert item['credentials']['committed_version_id'] == 'v-1'
    assert item['verification']['etag_md5_match'] is True
    assert item['files']['final']['md5'] == etag
    assert report['summary']['completed_verified'] == 1
    assert report['divergences'] == []


def test_temp_written_cancelled_is_recheck_without_redownload(tmp_path):
    body = b'fully-read-temp-body' * 10
    etag = md5_hex(body)
    out_dir = tmp_path / 'out'
    final_path = out_dir / 'manual-c1.bin'
    temp_path = write_file(out_dir / 'manual-c1.bin.deadbeef', body)
    builder = RecordBuilder()
    builder.add(
        TRANSFER_SUBMITTED,
        operation='download',
        bucket='night',
        key='manual/c1.bin',
        target=str(final_path),
        target_is_path=True,
    )
    builder.add(COORDINATOR_STATE, status='running')
    builder.add(
        CREDENTIAL_GET,
        version_id='v1',
        etag=f'"{etag}"',
        content_length=len(body),
    )
    builder.add(
        BODY_COMPLETE, bytes_read=len(body), version_id='v1', etag=f'"{etag}"'
    )
    builder.add(
        TEMP_ALLOCATED, temp_path=str(temp_path), final_path=str(final_path)
    )
    builder.add(
        COORDINATOR_STATE,
        status='cancelled',
        exception_type='concurrent.futures._base.CancelledError',
        exception_message='manual cancel',
    )

    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    item = report['transfers'][0]
    assert item['stop_code'] == TEMP_WRITTEN_CANCELLED
    assert 'TEMP_NOT_RENAMED' in item['recheck_reasons']
    assert item['recheck'] is True
    assert item['verification']['etag_md5_match'] is True
    assert item['objects_to_recheck'] == [str(temp_path)]
    assert not Path(final_path).exists()
    # The diagnostic reports zero network activity.
    assert report['summary']['network_calls_made_by_diagnostic'] == 0
    assert report['summary']['redownloads_performed'] == 0
    recheck_codes = {entry['stop_code'] for entry in report['recheck']}
    assert TEMP_WRITTEN_CANCELLED in recheck_codes


def test_callback_pending_while_log_says_success(tmp_path):
    body = b'renamed-but-callback-blocked' * 6
    etag = md5_hex(body)
    final_path = write_file(tmp_path / 'c2.bin', body)
    builder = RecordBuilder()
    builder.add(
        TRANSFER_SUBMITTED,
        operation='download',
        bucket='b',
        key='c2',
        target=str(final_path),
        target_is_path=True,
    )
    builder.add(
        CREDENTIAL_GET,
        version_id='v1',
        etag=f'"{etag}"',
        content_length=len(body),
    )
    builder.add(
        BODY_COMPLETE, bytes_read=len(body), version_id='v1', etag=f'"{etag}"'
    )
    builder.add(
        RENAME_COMPLETED,
        final_path=str(final_path),
        temp_path=str(tmp_path / 'c2.bin.00000000'),
    )
    builder.add(COORDINATOR_STATE, status='success')
    builder.add(ANNOUNCE_BEGIN, status='success')
    builder.add(
        CALLBACK_BEGIN,
        phase='done',
        index=0,
        callback='remove_transfer_coordinator',
    )
    builder.add(
        CALLBACK_END,
        phase='done',
        index=0,
        callback='remove_transfer_coordinator',
    )
    builder.add(
        CALLBACK_BEGIN, phase='done', index=1, callback='partial:on_done'
    )

    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    item = report['transfers'][0]
    assert item['stop_code'] == CALLBACK_PENDING
    assert item['log']['status'] == 'success'
    assert len(item['log']['pending_callbacks']) == 1
    assert item['log']['pending_callbacks'][0]['name'] == 'partial:on_done'
    assert any(
        divergence['kind'] == 'CALLBACK_PENDING_WHILE_LOG_SUCCESS'
        for divergence in item['divergences']
    )
    markdown = render_markdown(report)
    assert '完成回调未返回' in markdown


def test_version_crossing_uses_global_publish_and_recorded_credential(
    tmp_path,
):
    v1_body = b'old-version-bytes' * 8
    v2_body = b'new-version-bytes' * 8
    e1 = md5_hex(v1_body)
    e2 = md5_hex(v2_body)
    old_final = write_file(tmp_path / 'night-report.json', v1_body)
    new_final = write_file(tmp_path / 'night-v2.json', v2_body)

    builder = RecordBuilder()
    # Global publish marker has no transfer id and is ordered before the
    # old queue's rename (seq 9 vs rename seq 12).
    builder.add(
        EXTERNAL_PUBLISH,
        transfer_id=None,
        bucket='night',
        key='reports/night.json',
        version_id='v2',
        etag=e2,
        label='new-shift-publish',
    )
    # Old transfer (id 3): credentials prove v1, rename lands after publish.
    builder.add(
        TRANSFER_SUBMITTED,
        transfer_id=3,
        operation='download',
        bucket='night',
        key='reports/night.json',
        target=str(old_final),
        target_is_path=True,
    )
    builder.add(
        CREDENTIAL_GET,
        transfer_id=3,
        version_id='v1',
        etag=f'"{e1}"',
        content_length=len(v1_body),
    )
    builder.add(
        BODY_COMPLETE,
        transfer_id=3,
        bytes_read=len(v1_body),
        version_id='v1',
        etag=f'"{e1}"',
    )
    builder.add(
        RENAME_COMPLETED,
        transfer_id=3,
        final_path=str(old_final),
        temp_path=str(tmp_path / 'night-report.json.aaaaaaaa'),
    )
    builder.add(COORDINATOR_STATE, transfer_id=3, status='success')
    # New shift transfer (id 4) fetches v2 and renames later.
    builder.add(
        TRANSFER_SUBMITTED,
        transfer_id=4,
        operation='download',
        bucket='night',
        key='reports/night.json',
        target=str(new_final),
        target_is_path=True,
    )
    builder.add(
        CREDENTIAL_GET,
        transfer_id=4,
        version_id='v2',
        etag=f'"{e2}"',
        content_length=len(v2_body),
    )
    builder.add(
        BODY_COMPLETE,
        transfer_id=4,
        bytes_read=len(v2_body),
        version_id='v2',
        etag=f'"{e2}"',
    )
    builder.add(
        RENAME_COMPLETED,
        transfer_id=4,
        final_path=str(new_final),
        temp_path=str(tmp_path / 'night-v2.json.bbbbbbbb'),
    )
    builder.add(COORDINATOR_STATE, transfer_id=4, status='success')

    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    by_id = {item['transfer_id']: item for item in report['transfers']}
    old = by_id[3]
    new = by_id[4]
    assert old['stop_code'] == VERSION_CROSSED
    assert old['credentials']['committed_version_id'] == 'v1'
    assert old['verification']['etag_md5_match'] is True
    assert any(
        d['kind'] == 'VERSION_CROSSED_RENAME_AFTER_PUBLISH'
        for d in old['divergences']
    )
    assert old['ordering'][0]['rename_after_publish'] is True
    assert new['stop_code'] == COMPLETED_VERIFIED
    assert new['credentials']['committed_version_id'] == 'v2'
    recheck_ids = {
        entry['transfer_id']
        for entry in report['recheck']
        if entry['transfer_id'] is not None
    }
    assert recheck_ids == {3}
    markdown = render_markdown(report)
    assert '改名序号' in markdown and 'v1' in markdown


def test_clean_cancelled_without_files_is_not_recheck(tmp_path):
    builder = RecordBuilder()
    builder.add(
        TRANSFER_SUBMITTED,
        operation='download',
        bucket='b',
        key='k',
        target=str(tmp_path / 'k.bin'),
        target_is_path=True,
    )
    builder.add(
        COORDINATOR_STATE,
        status='cancelled',
        exception_type='concurrent.futures._base.CancelledError',
        exception_message='stop',
    )
    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    item = report['transfers'][0]
    assert item['stop_code'] == CANCELLED_CLEAN
    assert item['recheck'] is False
    assert report['summary']['cancelled_clean'] == 1
    assert report['recheck'] == []


def test_log_success_but_final_missing_is_a_divergence(tmp_path):
    missing = tmp_path / 'gone.bin'
    builder = RecordBuilder()
    builder.add(
        TRANSFER_SUBMITTED,
        operation='download',
        bucket='b',
        key='k',
        target=str(missing),
        target_is_path=True,
    )
    builder.add(COORDINATOR_STATE, status='success')
    report = diagnose(records=builder.records, roots=[str(tmp_path)])
    item = report['transfers'][0]
    assert item['stop_code'] == COMPLETED_VERIFIED
    assert any(
        d['kind'] == 'LOG_SUCCESS_BUT_FINAL_MISSING'
        for d in item['divergences']
    )
    assert item['recheck'] is True


def test_orphan_temp_file_appears_in_recheck(tmp_path):
    orphan = write_file(tmp_path / 'leftover.0a1b2c3d', b'orphan bytes')
    report = diagnose(records=[], roots=[str(tmp_path)])
    assert len(report['orphan_files']) == 1
    assert report['orphan_files'][0]['path'] == str(orphan)
    assert report['orphan_files'][0]['md5'] == md5_hex(b'orphan bytes')
    assert any(
        entry['stop_code'] == ORPHAN_TEMP for entry in report['recheck']
    )
    assert '无台账临时文件' in render_markdown(report)


def test_diagnostic_surface_has_no_network_client():
    assert 'client' not in inspect.signature(diagnose).parameters
    source = Path(diag.__file__).read_text(encoding='utf-8')
    assert 'botocore' not in source
    assert 'import requests' not in source
    assert 'from requests' not in source


def test_shutdown_cancel_message_forwards_typed_exception():
    client = mock.Mock()
    manager = TransferManager(client)
    coordinator = TransferCoordinator(transfer_id=999)
    manager._coordinator_controller.add_transfer_coordinator(coordinator)
    try:
        manager.shutdown(cancel=True, cancel_msg='night stop')
    finally:
        pass
    assert coordinator.status == 'cancelled'
    assert isinstance(coordinator.exception, CancelledError)
    assert str(coordinator.exception) == 'night stop'


def test_buggy_shutdown_forwarding_shape_raises_type_error():
    manager = TransferManager(mock.Mock())
    coordinator = TransferCoordinator(transfer_id=1000)
    manager._coordinator_controller.add_transfer_coordinator(coordinator)
    try:
        with pytest.raises(TypeError, match='str'):
            # This is the pre-fix forwarding: _shutdown(cancel, cancel, msg)
            manager._shutdown(True, True, 'night stop')
    finally:
        for executor in (
            manager._submission_executor,
            manager._request_executor,
            manager._io_executor,
        ):
            executor.shutdown()


def test_manager_attaches_ledger_and_records_shutdown_markers():
    ledger = DiagnosticLedger(path=None)
    manager = TransferManager(mock.Mock(), diagnostics=ledger)
    coordinator = TransferCoordinator(transfer_id=1234)
    manager._coordinator_controller.add_transfer_coordinator(coordinator)
    manager.shutdown(cancel=True, cancel_msg='typed stop')
    kinds = [record['kind'] for record in ledger.records]
    assert 'manager_shutdown_begin' in kinds
    assert 'manager_shutdown_cancel_dispatched' in kinds
    assert 'manager_executors_shutdown' in kinds
    begin = next(
        r for r in ledger.records if r['kind'] == 'manager_shutdown_begin'
    )
    assert begin['payload']['exc_type'] == 'CancelledError'


def test_threaded_manager_with_ledger_produces_provable_report(tmp_path):
    client = CountingLocalVersionedS3()
    body = b'threaded-ledger-download-body' * 8
    etag = client.add_version('b', 'k', 'v9', body)
    ledger_path = tmp_path / 'events.jsonl'
    ledger = DiagnosticLedger(path=str(ledger_path))
    target = tmp_path / 'out' / 'k.bin'
    target.parent.mkdir(parents=True, exist_ok=True)
    manager = TransferManager(
        client,
        config=TransferConfig(
            max_request_concurrency=4, max_submission_concurrency=2
        ),
        diagnostics=ledger,
    )
    try:
        future = manager.download('b', 'k', str(target))
        assert future.result() is None
        manager.shutdown(cancel=False)
    finally:
        ledger.close()
    assert target.read_bytes() == body
    assert client.call_count('get_object') == 1
    records = read_jsonl(str(ledger_path))
    assert any(
        r['kind'] == CREDENTIAL_GET and r['payload']['version_id'] == 'v9'
        for r in records
    )
    assert any(r['kind'] == RENAME_COMPLETED for r in records)
    report = diagnose(records=records, roots=[str(tmp_path / 'out')])
    item = report['transfers'][0]
    assert item['stop_code'] == COMPLETED_VERIFIED
    assert item['credentials']['committed_version_id'] == 'v9'
    assert item['verification']['etag_md5_match'] is True
    assert etag == md5_hex(body)
    assert report['shutdown']['findings'] == []


def test_shutdown_analysis_detects_string_exception_type_defect():
    builder = RecordBuilder()
    # Buggy forwarding: the cancel message string was recorded as the
    # exception type name (repr of the str) and no later markers exist.
    builder.add(
        MANAGER_SHUTDOWN_BEGIN,
        transfer_id=None,
        cancel=True,
        cancel_msg='night stop',
        exc_type="'night stop'",
    )
    report = diagnose(records=builder.records, roots=[])
    finding_kinds = {
        finding['kind'] for finding in report['shutdown']['findings']
    }
    assert 'SHUTDOWN_EXCEPTION_TYPE_ABNORMAL' in finding_kinds
    assert 'SHUTDOWN_CANCEL_INTERRUPTED' in finding_kinds
    assert 'SHUTDOWN_EXECUTORS_NOT_CLOSED' in finding_kinds
    markdown = render_markdown(report)
    assert '关机入口轨迹' in markdown
    assert 'SHUTDOWN_EXCEPTION_TYPE_ABNORMAL' in markdown


def test_controlled_replay_bundle_passes_all_expectations(tmp_path):
    bundle = run_controlled_replay(str(tmp_path / 'replay'))
    assert all(check['passed'] for check in bundle['checks']['checks'])
    assert all(check['passed'] for check in bundle['final_checks']['checks'])
    mid_report = json.loads(Path(bundle['paths']['mid']['json']).read_text())
    final_report = json.loads(
        Path(bundle['paths']['final']['json']).read_text()
    )
    mid_codes = {
        item['transfer_id']: item['stop_code']
        for item in mid_report['transfers']
    }
    assert mid_codes == {
        0: COMPLETED_VERIFIED,
        1: TEMP_WRITTEN_CANCELLED,
        2: CALLBACK_PENDING,
        3: VERSION_CROSSED,
        4: COMPLETED_VERIFIED,
        5: QUEUED_NOT_DEQUEUED,
    }
    final_recheck = {
        entry['transfer_id']
        for entry in final_report['recheck']
        if entry['transfer_id'] is not None
    }
    assert final_recheck == {3}
    assert bundle['recovery_zero_new_calls'] is True
    root_cause = bundle['root_cause']
    assert root_cause['buggy_forwarding']['raised'] is True
    assert (
        root_cause['buggy_forwarding']['exception_type']
        == 'builtins.TypeError'
    )
    assert (
        root_cause['fixed_public_shutdown']['coordinator_status']
        == 'cancelled'
    )
    assert Path(bundle['paths']['mid']['markdown']).exists()
    assert Path(bundle['ledger_path']).exists()


def test_queue_segment_cost_measurement_is_segment_scoped(tmp_path):
    measurement, _report = measure_queue_segment(
        str(tmp_path / 'bench'), queue_size=300, segment_size=6
    )
    assert measurement['passes'] is True
    assert measurement['queue_size'] == 300
    assert measurement['segment_size'] == 6
    assert (
        measurement['files_hashed_by_diagnose']
        == measurement['segment_evidence_files']
    )
    assert measurement['checks']['inventory_covers_all_queue_requests']


def test_cli_report_command_writes_bundle(tmp_path):
    body = b'cli-report-body' * 5
    etag = md5_hex(body)
    out_dir = tmp_path / 'files'
    final_path = write_file(out_dir / 'k.bin', body)
    ledger = DiagnosticLedger(path=str(tmp_path / 'events.jsonl'))
    ledger.record(
        TRANSFER_SUBMITTED,
        transfer_id=1,
        operation='download',
        bucket='b',
        key='k',
        target=str(final_path),
        target_is_path=True,
    )
    ledger.record(
        CREDENTIAL_GET,
        transfer_id=1,
        version_id='v1',
        etag=f'"{etag}"',
        content_length=len(body),
    )
    ledger.record(
        BODY_COMPLETE,
        transfer_id=1,
        bytes_read=len(body),
        version_id='v1',
        etag=f'"{etag}"',
    )
    ledger.record(RENAME_COMPLETED, transfer_id=1, final_path=str(final_path))
    ledger.record(COORDINATOR_STATE, transfer_id=1, status='success')
    ledger.close()
    output_dir = tmp_path / 'report'
    rc = diagnostics_main(
        [
            'report',
            '--ledger',
            str(tmp_path / 'events.jsonl'),
            '--root',
            str(out_dir),
            '--out-dir',
            str(output_dir),
        ]
    )
    assert rc == 0
    assert (output_dir / 'report.json').exists()
    assert (output_dir / 'report.md').exists()
    assert (output_dir / 'recheck.json').exists()
