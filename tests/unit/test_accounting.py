# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import json
import os
import tempfile
from io import BytesIO

import botocore.session
from botocore.stub import ANY, Stubber

from s3transfer.accounting import (
    CUMULATIVE_BYTES,
    DailyReport,
    DigestingReader,
    SETTLED_BYTES,
    TransferLedger,
    daily_report,
    digest_bytes,
)
from s3transfer.manager import TransferConfig, TransferManager
from tests import unittest


class _LenReader:
    """A seekable body that reports its length and can be rewound."""

    def __init__(self, data):
        self._stream = BytesIO(data)
        self._callbacks_enabled = True

    def read(self, amount=-1):
        return self._stream.read(amount)

    def seek(self, where, whence=0):
        return self._stream.seek(where, whence)

    def tell(self):
        return self._stream.tell()

    def __len__(self):
        return len(self._stream.getvalue())

    def signal_transferring(self):
        self._callbacks_enabled = True

    def signal_not_transferring(self):
        self._callbacks_enabled = False


class TestTransferLedger(unittest.TestCase):
    def test_wire_and_settled_are_independent(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key', expected_size=10)
        job.sent(4, digest_bytes(b'abcd'))
        job.sent(10, digest_bytes(b'0123456789'))
        job.settle(byte_count=10, etag='"final"')
        job.finish()

        self.assertEqual(ledger.wire_bytes(), 14)
        self.assertEqual(ledger.settled_bytes(), 10)
        self.assertEqual(ledger.totals()[CUMULATIVE_BYTES], 14)
        self.assertEqual(ledger.totals()[SETTLED_BYTES], 10)

    def test_only_final_selected_parts_settle(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key', expected_size=9)
        job.part(1, byte_count=4, etag='"p1"')
        job.part(2, byte_count=5, etag='"p2"')
        job.settle(
            byte_count=9,
            etag='"final"',
            selected_parts=[{'PartNumber': 1}, {'PartNumber': 2}],
        )
        job.finish()

        self.assertEqual(ledger.settled_bytes(), 9)
        evidence = ledger.evidence(job.job_id)
        self.assertEqual(
            evidence.selected_parts(),
            [{'PartNumber': 1}, {'PartNumber': 2}],
        )
        self.assertEqual(len(evidence.artifacts), 3)

    def test_same_target_from_two_jobs_does_not_merge_receipts(self):
        ledger = TransferLedger()
        first = ledger.start_job('upload', 'bucket', 'key')
        second = ledger.start_job('upload', 'bucket', 'key')
        first.settle(byte_count=1, etag='"first"')
        first.finish()
        second.settle(byte_count=2, etag='"second"')
        second.finish()

        self.assertEqual(ledger.settled_bytes(), 3)
        self.assertNotEqual(first.job_id, second.job_id)
        self.assertEqual(
            ledger.evidence(first.job_id).final_artifact().etag, '"first"'
        )
        self.assertEqual(
            ledger.evidence(second.job_id).final_artifact().etag, '"second"'
        )

    def test_recompute_matches_live_counts(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        job.sent(7)
        job.settle(byte_count=7, etag='"e"')
        job.finish()
        report = ledger.recompute()
        self.assertEqual(report.totals(), ledger.totals())
        self.assertEqual(report.wire_bytes(), 7)
        self.assertEqual(report.settled_bytes(), 7)

    def test_zero_byte_success_is_distinct_from_failure(self):
        ledger = TransferLedger()
        empty = ledger.start_job('download', 'bucket', 'key')
        empty.received(0, body_present=False)
        empty.settle(byte_count=0, etag='"empty"')
        empty.finish()

        failed = ledger.start_job('upload', 'bucket', 'other')
        failed.fail(error='client rejected')

        self.assertTrue(ledger.evidence(empty.job_id).zero_byte_success)
        self.assertEqual(ledger.evidence(empty.job_id).settled_bytes, 0)
        self.assertFalse(
            ledger.evidence(failed.job_id).zero_byte_success
        )
        self.assertTrue(
            ledger.evidence(failed.job_id).failure_without_evidence
        )
        self.assertIsNone(ledger.evidence(failed.job_id).settled_bytes)

    def test_failed_job_can_be_backfilled_with_evidence(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        job.sent(3)
        job.fail(error='completion receipt lost')
        self.assertTrue(ledger.evidence(job.job_id).failure_without_evidence)

        job.backfill(byte_count=3, etag='"signed-locally"')
        evidence = ledger.evidence(job.job_id)
        self.assertTrue(evidence.backfilled)
        self.assertFalse(evidence.failure_without_evidence)
        self.assertEqual(evidence.settled_bytes, 3)
        self.assertEqual(
            evidence.final_artifact().etag, '"signed-locally"'
        )

    def test_reopen_report_survives_process_restart(self):
        tempdir = tempfile.mkdtemp()
        path = os.path.join(tempdir, 'journal.jsonl')
        try:
            ledger = TransferLedger(journal_path=path)
            first = ledger.start_job('upload', 'bucket', 'key')
            first.sent(4, digest=digest_bytes(b''))
            first.fail(error='unknown')
            first.backfill(byte_count=4, etag='"a"')
            second = ledger.start_job('upload', 'bucket', 'key')
            second.settle(byte_count=2, etag='"b"')
            second.finish()
            live = ledger.totals()

            report = DailyReport.reopen(path)
            self.assertEqual(report.totals, live)
            entries = report.entries()
            self.assertEqual(len(entries), 2)
            self.assertTrue(entries[0]['backfilled'])
            self.assertEqual(entries[1]['settled_bytes'], 2)
            self.assertEqual(entries[1]['wire_bytes'], 0)
            self.assertEqual(
                entries[0]['requests'][0]['digest'],
                digest_bytes(b''),
            )
        finally:
            import shutil

            shutil.rmtree(tempdir)

    def test_journal_records_no_payload_bytes(self):
        tempdir = tempfile.mkdtemp()
        path = os.path.join(tempdir, 'journal.jsonl')
        try:
            ledger = TransferLedger(journal_path=path)
            job = ledger.start_job('upload', 'bucket', 'key')
            secret = b'do-not-retain-this-body'
            job.sent(len(secret), digest=digest_bytes(secret))
            job.settle(byte_count=len(secret), etag='"e"')
            job.finish()
            with open(path, encoding='utf-8') as f:
                journal = f.read()
            self.assertNotIn(secret.decode(), journal)
            record = json.loads(journal.splitlines()[1])
            self.assertEqual(record['bytes'], len(secret))
        finally:
            import shutil

            shutil.rmtree(tempdir)

    def test_snapshot_retains_no_body(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        secret = b'payload'
        job.sent(len(secret), digest=digest_bytes(secret))
        job.finish()
        snapshot = ledger.snapshot()
        self.assertEqual(snapshot.totals()[CUMULATIVE_BYTES], len(secret))
        self.assertNotIn(secret.decode(), snapshot.to_json())

    def test_module_level_daily_report_opens_journal(self):
        tempdir = tempfile.mkdtemp()
        path = os.path.join(tempdir, 'journal.jsonl')
        try:
            ledger = TransferLedger(journal_path=path)
            job = ledger.start_job('upload', 'bucket', 'key')
            job.settle(byte_count=3, etag='"e"')
            job.finish()
            report = daily_report(path)
            self.assertEqual(
                report.totals,
                {SETTLED_BYTES: 3, CUMULATIVE_BYTES: 0},
            )
        finally:
            import shutil

            shutil.rmtree(tempdir)


class TestDigestingReader(unittest.TestCase):
    def test_records_each_retried_attempt(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key', expected_size=10)
        reader = DigestingReader(
            _LenReader(b'0123456789'),
            ledger,
            job.job_id,
            operation='PutObject',
        )
        self.assertEqual(reader.read(4), b'0123')
        reader.seek(0)
        self.assertEqual(reader.read(), b'0123456789')
        reader.finish()

        self.assertEqual([r.byte_count for r in reader.receipts], [4, 10])
        self.assertEqual([r.attempt for r in reader.receipts], [0, 1])
        self.assertEqual(ledger.wire_bytes(), 14)

    def test_signature_reads_without_callbacks_are_not_wire_sends(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        reader = DigestingReader(_LenReader(b'body'), ledger, job.job_id)
        reader.signal_not_transferring()
        reader.read()
        reader.signal_transferring()
        reader.seek(0)
        reader.read()
        reader.finish()

        receipts = ledger.evidence(job.job_id).requests
        self.assertEqual([1 for _ in receipts if False], [])
        self.assertEqual(receipts[-1].byte_count, 4)
        self.assertTrue(receipts[-1].body_present)

    def test_duplicate_finish_does_not_double_count(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        reader = DigestingReader(_LenReader(b'abc'), ledger, job.job_id)
        reader.read()
        reader.finish()
        reader.finish()
        self.assertEqual(len(reader.receipts), 1)
        self.assertEqual(ledger.wire_bytes(), 3)

    def test_cursor_metadata_not_retained(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'key')
        reader = DigestingReader(_LenReader(b'x' * 100), ledger, job.job_id)
        reader.read()
        self.assertEqual(reader.witnessed_bytes, 100)
        self.assertFalse(hasattr(reader, '_payload'))


class TestTransferManagerAccounting(unittest.TestCase):
    def setUp(self):
        self.session = botocore.session.get_session()
        self.client = self.session.create_client(
            's3',
            'us-west-2',
            aws_access_key_id='foo',
            aws_secret_access_key='bar',
        )
        self.stubber = Stubber(self.client)
        self.stubber.activate()

    def tearDown(self):
        self.stubber.deactivate()

    def test_upload_records_wire_and_settled_separately(self):
        self.stubber.add_response(
            'put_object',
            {'ETag': '"etag"'},
            {'Bucket': 'b', 'Key': 'k', 'Body': ANY, 'ChecksumAlgorithm': 'CRC32'},
        )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        future = manager.upload(BytesIO(b'hello'), 'b', 'k')
        future.result()

        jobs = manager.accounting.jobs()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.operation, 'upload')
        self.assertEqual(job.status, 'success')
        self.assertEqual(job.settled_bytes, 5)
        self.assertTrue(manager.accounting.verify())

    def test_two_uploads_to_same_key_keep_distinct_receipts(self):
        for etag in ('"first"', '"second"'):
            self.stubber.add_response(
                'put_object',
                {'ETag': etag},
                {
                    'Bucket': 'b',
                    'Key': 'k',
                    'Body': ANY,
                    'ChecksumAlgorithm': 'CRC32',
                },
            )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        manager.upload(BytesIO(b'one'), 'b', 'k').result()
        manager.upload(BytesIO(b'two!'), 'b', 'k').result()
        jobs = manager.accounting.jobs()
        self.assertEqual([j.settled_bytes for j in jobs], [3, 4])
        self.assertEqual(manager.accounting.settled_bytes(), 7)

    def test_copy_does_not_send_local_body_bytes(self):
        self.stubber.add_response(
            'head_object',
            {'ContentLength': 5, 'ETag': '"source"'},
            {'Bucket': 'src', 'Key': 'key'},
        )
        self.stubber.add_response(
            'copy_object',
            {'CopyObjectResult': {'ETag': '"copied"'}},
            {
                'Bucket': 'dest',
                'Key': 'key',
                'CopySource': {'Bucket': 'src', 'Key': 'key'},
            },
        )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        future = manager.copy(
            {'Bucket': 'src', 'Key': 'key'}, 'dest', 'key'
        )
        future.result()
        job = manager.accounting.jobs()[0]
        self.assertEqual(job.operation, 'copy')
        self.assertEqual(job.wire_bytes, 0)
        # The wire measure is zero because this host sends no copy body, but
        # the destination artifact still settles to the copied object size.
        self.assertEqual(job.settled_bytes, 5)

    def test_download_received_bytes_and_empty_success(self):
        self.stubber.add_response(
            'head_object',
            {'ContentLength': 5, 'ETag': '"etag"'},
            {'Bucket': 'b', 'Key': 'k'},
        )
        self.stubber.add_response(
            'get_object',
            {'Body': BytesIO(b'hello'), 'ETag': '"etag"'},
            {'Bucket': 'b', 'Key': 'k'},
        )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        output = BytesIO()
        manager.download('b', 'k', output).result()
        job = manager.accounting.jobs()[0]
        self.assertEqual(job.operation, 'download')
        self.assertEqual(job.wire_bytes, 5)
        self.assertEqual(job.settled_bytes, 5)

    def test_empty_download_is_zero_byte_success(self):
        self.stubber.add_response(
            'head_object',
            {'ContentLength': 0, 'ETag': '"empty"'},
            {'Bucket': 'b', 'Key': 'k'},
        )
        self.stubber.add_response(
            'get_object',
            {'Body': BytesIO(b''), 'ContentLength': 0, 'ETag': '"empty"'},
            {'Bucket': 'b', 'Key': 'k'},
        )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        manager.download('b', 'k', BytesIO()).result()
        job = manager.accounting.jobs()[0]
        evidence = manager.accounting.evidence(job.job_id)
        self.assertEqual(job.status, 'success')
        self.assertEqual(job.wire_bytes, 0)
        self.assertEqual(job.settled_bytes, 0)
        self.assertTrue(evidence.zero_byte_success)
        self.assertFalse(evidence.failure_without_evidence)

    def test_failed_upload_has_no_settlement_evidence(self):
        self.stubber.add_client_error(
            'put_object',
            service_error_code='AccessDenied',
            service_message='denied',
            expected_params={
                'Bucket': 'b',
                'Key': 'k',
                'Body': ANY,
                'ChecksumAlgorithm': 'CRC32',
            },
        )
        manager = TransferManager(
            self.client, TransferConfig(max_request_concurrency=1)
        )
        future = manager.upload(BytesIO(b'body'), 'b', 'k')
        with self.assertRaises(Exception):
            future.result()
        job = manager.accounting.jobs()[0]
        evidence = manager.accounting.evidence(job.job_id)
        self.assertNotEqual(job.status, 'success')
        self.assertIsNone(job.settled_bytes)
        self.assertTrue(evidence.failure_without_evidence)
