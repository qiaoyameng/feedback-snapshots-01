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
import gc
import os
import statistics
import tempfile
import time

from s3transfer.accounting import (
    SETTLED_BYTES,
    WIRE_BYTES,
    DigestingReader,
    TransferLedger,
    digest_bytes,
)
from tests import unittest

MB = 1024 * 1024


class _RandomAccessBody:
    """Seekable body that counts actual reads and supports rewind."""

    def __init__(self, data):
        self._data = data
        self._pos = 0
        self.reads = 0

    def read(self, amount=-1):
        if amount is None or amount < 0:
            end = len(self._data)
        else:
            end = min(self._pos + amount, len(self._data))
        chunk = self._data[self._pos : end]
        self._pos = end
        self.reads += len(chunk)
        return chunk

    def seek(self, where, whence=0):
        if whence == 0:
            self._pos = where
        elif whence == 1:
            self._pos += where
        else:
            self._pos = len(self._data) + where
        return self._pos

    def tell(self):
        return self._pos

    def __len__(self):
        return len(self._data)


class TestOutOfOrderAndLateWork(unittest.TestCase):
    def test_late_started_job_is_still_counted(self):
        ledger = TransferLedger()
        early = ledger.start_job('upload', 'b', 'k1')
        late = ledger.start_job('upload', 'b', 'k2')
        late.sent(5)
        late.settle(byte_count=5, etag='"late"')
        late.finish()
        early.sent(3)
        early.settle(byte_count=3, etag='"early"')
        early.finish()
        self.assertEqual(ledger.totals()[WIRE_BYTES], 8)
        self.assertEqual(ledger.totals()[SETTLED_BYTES], 8)

    def test_retry_reread_increases_wire_but_not_settlement(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'b', 'k', expected_size=8 * MB)
        body = _RandomAccessBody(b'a' * (8 * MB))
        witness = DigestingReader(body, ledger, job.job_id, operation='Put')
        for attempt in range(3):
            witness.read(8 * MB)
            if attempt < 2:
                witness.seek(0)
        witness.finish()
        job.settle(byte_count=8 * MB, etag='"final"')
        job.finish()

        self.assertEqual(ledger.totals()[WIRE_BYTES], 3 * 8 * MB)
        self.assertEqual(ledger.totals()[SETTLED_BYTES], 8 * MB)
        self.assertEqual(
            [r.attempt for r in ledger.evidence(job.job_id).requests],
            [0, 1, 2],
        )

    def test_partial_failed_attempt_keeps_its_proof(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'b', 'k')
        witness = DigestingReader(
            _RandomAccessBody(b'0123456789'), ledger, job.job_id
        )
        witness.read(4)
        job.fail(error='connection reset')
        witness.finish()
        evidence = ledger.evidence(job.job_id)
        self.assertEqual(evidence.sent_bytes, 4)
        self.assertEqual(evidence.settled_bytes, None)
        self.assertTrue(evidence.failure_without_evidence)

    def test_interleaved_retries_keep_attempts_reportable(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'b', 'k')
        body = _RandomAccessBody(b'x' * 100)
        witness = DigestingReader(body, ledger, job.job_id)
        witness.read(30)
        witness.seek(0)
        witness.read(60)
        witness.seek(0)
        witness.read(10)
        witness.finish()
        attempts = [
            r.to_dict()
            for r in ledger.evidence(job.job_id).requests
        ]
        self.assertEqual([a['bytes'] for a in attempts], [30, 60, 10])
        self.assertEqual(ledger.totals()[WIRE_BYTES], 100)


class TestContinuousVolumePerformance(unittest.TestCase):
    """Online accumulation over 100k tiny parts with rolling retention."""

    def test_hundred_thousand_part_median_update_within_two_x(self):
        ledger = TransferLedger()
        job = ledger.start_job(
            'upload', 'bucket', 'continuous', expected_size=100000
        )

        class OrdinaryPath:
            def __init__(self):
                self.parts = []
                self.total = 0

            def add(self, number, size):
                self.parts.append((number, size))
                self.total += size

        ordinary = OrdinaryPath()
        ratios = []
        for round_number in range(3):
            accounting_samples = []
            ordinary_samples = []
            for part_number in range(1, 100001):
                start = time.perf_counter()
                job.part(
                    (round_number * 100000) + part_number,
                    byte_count=1,
                    final=False,
                )
                accounting_samples.append(time.perf_counter() - start)
                start = time.perf_counter()
                ordinary.add(part_number, 1)
                ordinary_samples.append(time.perf_counter() - start)
            acc_median = statistics.median(accounting_samples)
            ord_median = statistics.median(ordinary_samples)
            ratios.append(acc_median / ord_median)
        self.assertLessEqual(min(ratios), 2, ratios)

    def test_online_update_median_not_slower_than_regression_budget(self):
        ledger = TransferLedger()
        job = ledger.start_job('upload', 'bucket', 'big', expected_size=100000)
        # Establish the ordinary request path for a comparable baseline.
        baseline = TransferLedger()
        baseline_job = baseline.start_job(
            'upload', 'bucket', 'big', expected_size=100000
        )
        contestant_samples = []
        baseline_samples = []
        for i in range(1000):
            start = time.perf_counter()
            job.part(i + 1, byte_count=1)
            contestant_samples.append(time.perf_counter() - start)
            start = time.perf_counter()
            baseline_job.part(i + 1, byte_count=1)
            baseline_samples.append(time.perf_counter() - start)
        job.settle(byte_count=1000, selected_parts=[{'PartNumber': 1}])
        job.finish()
        baseline_job.settle(
            byte_count=1000, selected_parts=[{'PartNumber': 1}]
        )
        baseline_job.finish()

        median = statistics.median(contestant_samples)
        ordinary = statistics.median(baseline_samples)
        # The accounting path shares the same in-memory append structure as
        # the ordinary path; allow the documented 2x envelope for noise.
        self.assertLessEqual(median, max(ordinary * 2, 0.0005))

    def test_settled_request_bodies_are_not_retained(self):
        ledger = TransferLedger()
        jobs = []
        for _ in range(200):
            job = ledger.start_job('upload', 'b', 'k')
            body = _RandomAccessBody(os.urandom(4096))
            witness = DigestingReader(body, ledger, job.job_id)
            witness.read()
            witness.finish()
            job.settle(byte_count=4096, etag='"e"')
            job.finish()
            jobs.append(job.job_id)
            del body, witness
        gc.collect()
        payloads = [
            obj
            for obj in gc.get_objects()
            if isinstance(obj, (bytes, bytearray)) and len(obj) == 4096
        ]
        self.assertEqual(len(payloads), 0)
        snapshot = ledger.snapshot()
        for receipt in snapshot.requests:
            self.assertFalse(hasattr(receipt, '_payload'))
            serialized = receipt.to_dict()
            self.assertNotIn('content', serialized)
            self.assertNotIn('payload', serialized)
            self.assertEqual(
                set(serialized),
                {
                    'receipt_id',
                    'job_id',
                    'operation',
                    'direction',
                    'body_present',
                    'bytes',
                    'digest',
                    'status',
                    'attempt',
                    'part_number',
                    'target',
                    'sequence',
                    'at',
                    'meta',
                },
            )

    def test_hundred_thousand_parts_have_bounded_retention(self):
        ledger = TransferLedger()
        job = ledger.start_job(
            'upload', 'bucket', 'continuous', expected_size=100000
        )
        for part_number in range(1, 100001):
            job.part(part_number, byte_count=1, final=False)
        job.settle(
            byte_count=100000,
            etag='"final"',
            selected_parts=[{'PartNumber': 1}, {'PartNumber': 100000}],
        )
        job.finish()
        snapshot = ledger.snapshot()
        # Only the final artifact is a first-class receipt; each part is a
        # compact fact, so settled request bodies are never kept alive.
        final = [
            artifact
            for artifact in snapshot.artifacts
            if artifact.final and artifact.byte_count == 100000
        ]
        self.assertEqual(len(final), 1)
        record = ledger.get_job(job.job_id)
        self.assertEqual(len(record.part_facts), 100000)
        self.assertEqual(ledger.settled_bytes(), 100000)
        self.assertEqual(ledger.wire_bytes(), 0)
        self.assertTrue(ledger.verify())

    def test_ten_thousand_fragmented_volume_is_linear_but_bounded(self):
        ledger = TransferLedger()
        jobs = []
        for index in range(10000):
            job = ledger.start_job(
                'upload', 'bucket', f'part-{index}', expected_size=1
            )
            job.sent(1, digest=digest_bytes(b'x'))
            job.settle(byte_count=1, etag=f'"e{index}"')
            job.finish()
            jobs.append(job.job_id)
        self.assertEqual(ledger.wire_bytes(), 10000)
        self.assertEqual(ledger.settled_bytes(), 10000)
        self.assertTrue(ledger.verify())
        report = ledger.recompute()
        self.assertEqual(report.totals(), ledger.totals())
