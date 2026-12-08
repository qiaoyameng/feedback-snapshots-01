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
from io import BytesIO

from botocore.client import Config

from s3transfer.compat import SOCKET_ERROR
from s3transfer.exceptions import (
    S3DownloadFailedError,
    S3ValidationError,
)
from s3transfer.manager import TransferConfig, TransferManager
from tests import (
    ETagProvider,
    FileSizeProvider,
    StreamWithError,
    StubbedClientTest,
    md5_checksum,
)


def _md5(content):
    return hashlib.md5(content).hexdigest()


class _HeadlessDownloadBase(StubbedClientTest):
    """Tests for the download path that skips the HEAD request.

    The client is configured with ``response_checksum_validation=
    'when_required'`` so the manager must establish size and source version
    from the first ranged response instead of a HEAD call.
    """

    def setUp(self):
        super().setUp()
        self.reset_stubber_with_new_client(
            {'config': Config(response_checksum_validation='when_required')}
        )
        self.tempdir = tempfile.mkdtemp()
        self.filename = os.path.join(self.tempdir, 'myfile')
        self.bucket = 'mybucket'
        self.key = 'mykey'
        self.content = b'abcd'
        self.config = TransferConfig(
            max_request_concurrency=1,
            multipart_threshold=1,
            multipart_chunksize=8,
        )
        self.manager = TransferManager(self.client, self.config)

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def read_output(self):
        with open(self.filename, 'rb') as f:
            return f.read()

    def assert_no_output(self):
        self.assertFalse(os.path.exists(self.filename))

    def add_single_response(self, data=None, etag='etag-1', total_size=None):
        """Stub the first ranged GET that the headless path sends."""
        data = self.content if data is None else data
        total_size = len(self.content) if total_size is None else total_size
        end = len(data) - 1
        response = {
            'Body': BytesIO(data),
            'ContentRange': f'bytes 0-{end}/{total_size}',
        }
        if etag is not None:
            response['ETag'] = etag
        self.stubber.add_response('get_object', response)

    def add_multipart_response(self, start, data, etag='etag-1', end=None):
        """Stub one of the remaining ranged GETs of a multipart download."""
        if end is None:
            end = start + len(data) - 1
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(data),
                'ContentRange': f'bytes {start}-{end}/{len(self.content)}',
                'ETag': etag,
            },
        )

    def run_download(self, subscribers=None):
        return self.manager.download(
            self.bucket,
            self.key,
            self.filename,
            subscribers=subscribers,
        )


class TestHeadlessDownloadEvidence(_HeadlessDownloadBase):
    """Verify the evidence used to sign off each download."""

    def test_result_reports_size_etag_response_and_real_bytes(self):
        self.add_single_response()
        result = self.run_download().result()

        self.assertEqual(result['size'], len(self.content))
        self.assertEqual(result['etag'], 'etag-1')
        self.assertEqual(result['response']['ETag'], 'etag-1')
        self.assertEqual(result['response']['ContentRange'], 'bytes 0-3/4')
        self.assertEqual(result['bytes_written'], len(self.content))
        self.assertEqual(
            result['bytes_written'], os.path.getsize(self.filename)
        )
        self.assertEqual(result.bytes_written, len(self.content))
        self.assertEqual(self.read_output(), self.content)
        self.assertEqual(md5_checksum(self.filename), _md5(self.content))

    def test_multipart_result_is_compared_with_real_file_bytes(self):
        self.content = bytes(range(32))
        self.config.multipart_chunksize = 8
        for start in range(0, len(self.content), 8):
            self.add_multipart_response(start, self.content[start : start + 8])
        result = self.run_download().result()

        self.assertEqual(result['size'], len(self.content))
        self.assertEqual(result['etag'], 'etag-1')
        self.assertEqual(result['bytes_written'], len(self.content))
        self.assertEqual(
            result['bytes_written'], os.path.getsize(self.filename)
        )
        self.assertEqual(self.read_output(), self.content)

    def test_size_and_etag_hints_that_match_are_accepted(self):
        self.add_single_response()
        result = self.run_download(
            subscribers=[
                FileSizeProvider(len(self.content)),
                ETagProvider('etag-1'),
            ]
        ).result()
        self.assertEqual(result['size'], len(self.content))
        self.assertEqual(result['bytes_written'], len(self.content))
        self.assertEqual(self.read_output(), self.content)

    def test_size_hint_that_disagrees_with_response_fails(self):
        # The caller pre-registered one size, the response proves another.
        # The range itself is consistent so the failure is attributable to
        # the size evidence, not to a malformed range header.
        response_body = b'abcdefgh'
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(response_body),
                'ContentRange': f'bytes 0-{len(response_body) - 1}/14',
                'ContentLength': len(response_body),
                'ETag': 'etag-1',
            },
        )
        future = self.run_download(
            subscribers=[FileSizeProvider(len(self.content))]
        )
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('does not match', str(e.exception))
        self.assertIn('size', str(e.exception))
        self.assert_no_output()

    def test_etag_hint_that_disagrees_with_response_fails(self):
        self.add_single_response(etag='etag-2')
        future = self.run_download(subscribers=[ETagProvider('etag-1')])
        with self.assertRaises(S3DownloadFailedError) as e:
            future.result()
        self.assertIn('etag-1', str(e.exception))
        self.assert_no_output()

    def test_response_without_content_range_for_nonempty_range_fails(self):
        # A 200 with Content-Length cannot prove the total object size for a
        # ranged request.
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content),
                'ContentLength': len(self.content),
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('Content-Range', str(e.exception))
        self.assert_no_output()

    def test_response_with_wrong_total_size_fails(self):
        # The response advertises an object one byte longer than the bytes it
        # actually returned, so the final file size cannot match.
        wrong_total = len(self.content) + 1
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content),
                'ContentRange': f'bytes 0-{len(self.content) - 1}/{wrong_total}',
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('does not match', str(e.exception))
        self.assert_no_output()

    def test_short_body_fails_instead_of_writing_truncated_file(self):
        # The range header still advertises the full requested span but the
        # body stops early, so the per-request byte check must fail.
        short = self.content[:-2]
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(short),
                'ContentRange': (
                    f'bytes 0-{len(self.content) - 1}/{len(self.content)}'
                ),
                'ContentLength': len(self.content),
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('Downloaded', str(e.exception))
        self.assert_no_output()

    def test_source_change_on_later_range_names_the_range(self):
        self.content = bytes(range(32))
        self.config.multipart_chunksize = 8
        self.add_multipart_response(0, self.content[0:8], etag='etag-1')
        self.add_multipart_response(8, self.content[8:16], etag='etag-2')
        future = self.run_download()
        with self.assertRaises(S3DownloadFailedError) as e:
            future.result()
        message = str(e.exception)
        self.assertIn('etag-2', message)
        self.assertIn('bytes=8-15', message)
        self.assert_no_output()

    def test_source_size_change_on_later_range_names_the_range(self):
        self.content = bytes(range(32))
        self.config.multipart_chunksize = 8
        self.add_multipart_response(0, self.content[0:8], etag='etag-1')
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content[8:16]),
                'ContentRange': 'bytes 8-15/31',
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('bytes=8-15', str(e.exception))
        self.assert_no_output()

    def test_empty_object_result_is_reported(self):
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(b''),
                'ContentLength': 0,
                'ETag': 'etag-empty',
            },
        )
        result = self.run_download().result()
        self.assertEqual(result['size'], 0)
        self.assertEqual(result['bytes_written'], 0)
        self.assertEqual(result['etag'], 'etag-empty')
        self.assertEqual(self.read_output(), b'')

    def test_retry_does_not_duplicate_bytes(self):
        self.content = b'abcd'
        self.stubber.add_response(
            'get_object',
            {
                'Body': StreamWithError(
                    BytesIO(self.content), SOCKET_ERROR, num_reads=1
                ),
                'ContentRange': 'bytes 0-3/4',
                'ETag': 'etag-1',
            },
        )
        self.add_single_response()
        result = self.run_download().result()
        self.assertEqual(self.read_output(), self.content)
        self.assertEqual(result['bytes_written'], len(self.content))

    def test_stale_receipt_from_previous_download_is_rejected(self):
        # Download A finishes and leaves a response that matches request B's
        # range but not B's body. B must notice the byte count mismatch even
        # though the stale range header itself looks plausible.
        self.content = bytes(range(16))
        self.config.multipart_chunksize = 8
        self.add_multipart_response(0, self.content[0:8], etag='etag-a')
        self.add_multipart_response(8, self.content[8:], etag='etag-a')
        first = self.manager.download(self.bucket, self.key, self.filename)
        first.result()
        self.assertEqual(self.read_output(), self.content)

        self.remove_output()

        # Second request asked for a new source version, but the second
        # range's response still carries the old source ETag.
        self.add_multipart_response(0, self.content[0:8], etag='etag-b')
        self.add_multipart_response(8, self.content[8:], etag='etag-a')
        second = self.run_download()
        with self.assertRaises(S3DownloadFailedError) as e:
            second.result()
        self.assertIn('etag-a', str(e.exception))
        self.assertIn('bytes=8-', str(e.exception))
        self.assert_no_output()

    def test_stale_receipt_that_duplicates_the_first_range_is_rejected(self):
        # The second range gets a receipt for the first range. Even though
        # the source size and ETag agree, the requested bytes are not what
        # the response declares, so the download must fail.
        self.content = bytes(range(16))
        self.config.multipart_chunksize = 8
        self.add_multipart_response(0, self.content[0:8], etag='etag-1')
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content[0:8]),
                'ContentRange': 'bytes 0-7/16',
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('bytes=8-', str(e.exception))
        self.assert_no_output()

    def test_stale_receipt_with_matching_headers_but_wrong_body_fails(self):
        # The range header matches the request exactly, but the body belongs
        # to the previous receipt and is one byte short.
        self.content = bytes(range(16))
        self.config.multipart_chunksize = 8
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content[0:8]),
                'ContentRange': 'bytes 0-7/16',
                'ETag': 'etag-1',
            },
        )
        self.stubber.add_response(
            'get_object',
            {
                'Body': BytesIO(self.content[8:-1]),
                'ContentRange': 'bytes 8-15/16',
                'ETag': 'etag-1',
            },
        )
        future = self.run_download()
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('bytes=8-', str(e.exception))
        self.assert_no_output()

    def remove_output(self):
        os.remove(self.filename)
