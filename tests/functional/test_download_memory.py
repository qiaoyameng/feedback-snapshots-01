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
import hashlib
import os
import shutil
import tempfile
import tracemalloc

from botocore.client import Config

from s3transfer.compat import SOCKET_ERROR
from s3transfer.manager import TransferConfig, TransferManager
from tests import StreamWithError, StubbedClientTest

TOKEN_SIZE = 32 * 1024


def _byte_at(offset):
    return offset % 251


def _iter_expected_bytes(start, length, block=8192):
    """Yield the deterministic object bytes without materializing the object."""
    end = start + length
    cursor = start
    while cursor < end:
        stop = min(cursor + block, end)
        yield bytes(_byte_at(i) for i in range(cursor, stop))
        cursor = stop


def _expected_md5(total_size):
    digest = hashlib.md5()
    for block in _iter_expected_bytes(0, total_size):
        digest.update(block)
    return digest.hexdigest()


def _file_md5(filename):
    digest = hashlib.md5()
    with open(filename, 'rb') as f:
        for block in iter(lambda: f.read(8192), b''):
            digest.update(block)
    return digest.hexdigest()


def _assert_file_matches_pattern(filename, total_size):
    assert os.path.getsize(filename) == total_size
    with open(filename, 'rb') as f:
        position = 0
        while True:
            block = f.read(8192)
            if not block:
                break
            expected = bytes(
                _byte_at(i) for i in range(position, position + len(block))
            )
            assert block == expected
            position += len(block)
        assert position == total_size


class _SyntheticBody:
    """A streaming body that generates bytes without buffering the object."""

    def __init__(self, start, length):
        self._start = start
        self._length = length
        self._position = 0

    def read(self, n=-1):
        if n is None or n < 0:
            n = self._length - self._position
        remaining = self._length - self._position
        amount = min(n, remaining)
        if amount <= 0:
            return b''
        start = self._start + self._position
        self._position += amount
        return bytes(_byte_at(i) for i in range(start, start + amount))


def _add_synthetic_response(stubber, start, end, total_size, etag='etag-1'):
    stubber.add_response(
        'get_object',
        {
            'Body': _SyntheticBody(start, end - start + 1),
            'ContentRange': f'bytes {start}-{end}/{total_size}',
            'ContentLength': end - start + 1,
            'ETag': etag,
        },
    )


class TestDownloadMemoryBounds(StubbedClientTest):
    """Downloads must stream an object, never copy it into memory whole."""

    def setUp(self):
        super().setUp()
        self.reset_stubber_with_new_client(
            {'config': Config(response_checksum_validation='when_required')}
        )
        self.tempdir = tempfile.mkdtemp()
        self.filename = os.path.join(self.tempdir, 'myfile')
        self.bucket = 'mybucket'
        self.key = 'mykey'

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def create_manager(self, **config_kwargs):
        config_kwargs.setdefault('max_request_concurrency', 1)
        return TransferManager(self.client, TransferConfig(**config_kwargs))

    def test_large_multipart_peak_stays_under_48_mib(self):
        # An object larger than the allowed peak proves the object cannot be
        # pulled into memory whole. The temporary file is read back block
        # by block so sign-off is based on the real product, not on logs.
        total_size = 48 * 1024 * 1024 + 4096
        chunk_size = 8 * 1024 * 1024
        manager = self.create_manager(
            multipart_threshold=1,
            multipart_chunksize=chunk_size,
            io_chunksize=256 * 1024,
        )
        for start in range(0, total_size, chunk_size):
            _add_synthetic_response(
                self.stubber,
                start,
                min(start + chunk_size, total_size) - 1,
                total_size,
            )

        tracemalloc.start()
        try:
            future = manager.download(self.bucket, self.key, self.filename)
            result = future.result()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            manager.shutdown()

        self.assertEqual(result['size'], total_size)
        self.assertEqual(result['bytes_written'], total_size)
        self.assertEqual(result['etag'], 'etag-1')
        self.assertLessEqual(peak, 48 * 1024 * 1024)
        _assert_file_matches_pattern(self.filename, total_size)
        self.assertEqual(_file_md5(self.filename), _expected_md5(total_size))

    def test_plain_small_path_is_repeatable(self):
        # The healthy, ordinary path must keep completing, not just the
        # failure probes. Each iteration reads the real file back.
        total_size = TOKEN_SIZE
        manager = self.create_manager(
            multipart_threshold=total_size + 1,
            multipart_chunksize=TOKEN_SIZE,
        )
        for _ in range(20):
            self.stubber.add_response(
                'get_object',
                {
                    'Body': _SyntheticBody(0, total_size),
                    'ContentRange': f'bytes 0-{total_size - 1}/{total_size}',
                    'ContentLength': total_size,
                    'ETag': 'etag-1',
                },
            )
            result = manager.download(
                self.bucket, self.key, self.filename
            ).result()
            self.assertEqual(result['bytes_written'], total_size)
            self.assertEqual(result['size'], total_size)
            self.assertEqual(os.path.getsize(self.filename), total_size)
            _assert_file_matches_pattern(self.filename, total_size)
        manager.shutdown()

    def test_many_retry_samples_verify_real_output(self):
        # Every attempt streams the first block and then fails. Only the
        # final attempt finishes. Verification reads the file back; it never
        # trusts a counter or log line.
        total_size = 2 * 1024 * 1024
        attempts = 20
        manager = self.create_manager(
            multipart_threshold=1,
            multipart_chunksize=total_size,
            io_chunksize=64 * 1024,
            num_download_attempts=attempts + 1,
        )
        for _ in range(attempts):
            partial = _SyntheticBody(0, 64 * 1024)
            self.stubber.add_response(
                'get_object',
                {
                    'Body': StreamWithError(partial, SOCKET_ERROR, 1),
                    'ContentRange': (f'bytes 0-{total_size - 1}/{total_size}'),
                    'ContentLength': total_size,
                    'ETag': 'etag-1',
                },
            )
        _add_synthetic_response(self.stubber, 0, total_size - 1, total_size)
        result = manager.download(
            self.bucket, self.key, self.filename
        ).result()
        manager.shutdown()

        self.assertEqual(result['bytes_written'], total_size)
        self.assertEqual(os.path.getsize(self.filename), total_size)
        _assert_file_matches_pattern(self.filename, total_size)
