# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import copy
import glob
import os
import shutil
import tempfile
import threading
import time
from io import BytesIO

from botocore.client import Config
from botocore.exceptions import ClientError

from s3transfer.compat import SOCKET_ERROR
from s3transfer.exceptions import (
    CancelledError,
    RetriesExceededError,
    S3DownloadFailedError,
    S3ValidationError,
)
from s3transfer.manager import TransferConfig, TransferManager
from tests import (
    BaseGeneralInterfaceTest,
    ETagProvider,
    FileSizeProvider,
    NonSeekableWriter,
    RecordingOSUtils,
    RecordingSubscriber,
    StreamWithError,
    StubbedClientTest,
    skip_if_using_serial_implementation,
    skip_if_windows,
)


class BaseDownloadTest(BaseGeneralInterfaceTest):
    def setUp(self):
        super().setUp()
        self.config = TransferConfig(max_request_concurrency=1)
        self._manager = TransferManager(self.client, self.config)

        # Create a temporary directory to write to
        self.tempdir = tempfile.mkdtemp()
        self.filename = os.path.join(self.tempdir, 'myfile')

        # Initialize some default arguments
        self.bucket = 'mybucket'
        self.key = 'mykey'
        self.etag = 'myetag'
        self.extra_args = {}
        self.subscribers = []

        # Create a stream to read from
        self.content = b'my content'
        self.stream = BytesIO(self.content)

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.tempdir)

    @property
    def manager(self):
        return self._manager

    @property
    def method(self):
        return self.manager.download

    def create_call_kwargs(self):
        return {
            'bucket': self.bucket,
            'key': self.key,
            'fileobj': self.filename,
        }

    def create_invalid_extra_args(self):
        return {'Foo': 'bar'}

    def create_stubbed_responses(self):
        # We want to make sure the beginning of the stream is always used
        # in case this gets called twice.
        self.stream.seek(0)
        return [
            {
                'method': 'head_object',
                'service_response': {
                    'ContentLength': len(self.content),
                    'ETag': self.etag,
                },
            },
            {
                'method': 'get_object',
                'service_response': {'Body': self.stream},
            },
        ]

    def create_expected_progress_callback_info(self):
        # Note that last read is from the empty sentinel indicating
        # that the stream is done.
        return [{'bytes_transferred': 10}]

    def add_head_object_response(self, expected_params=None):
        head_response = self.create_stubbed_responses()[0]
        if expected_params:
            head_response['expected_params'] = expected_params
        self.stubber.add_response(**head_response)

    def add_successful_get_object_responses(
        self, expected_params=None, expected_ranges=None, extras=None
    ):
        # Add all get_object responses needed to complete the download.
        # Should account for both ranged and nonranged downloads.
        for i, stubbed_response in enumerate(
            self.create_stubbed_responses()[1:]
        ):
            if expected_params:
                stubbed_response['expected_params'] = copy.deepcopy(
                    expected_params
                )
                if expected_ranges:
                    stubbed_response['expected_params']['Range'] = (
                        expected_ranges[i]
                    )
                if extras:
                    stubbed_response['service_response'].update(extras[i])
            self.stubber.add_response(**stubbed_response)

    def add_n_retryable_get_object_responses(self, n, num_reads=0):
        for _ in range(n):
            self.stubber.add_response(
                method='get_object',
                service_response={
                    'Body': StreamWithError(
                        copy.deepcopy(self.stream), SOCKET_ERROR, num_reads
                    )
                },
            )

    def test_download_temporary_file_does_not_exist(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        future = self.manager.download(**self.create_call_kwargs())
        future.result()
        # Make sure the file exists
        self.assertTrue(os.path.exists(self.filename))
        # Make sure the random temporary file does not exist
        possible_matches = glob.glob(f'{self.filename}*' + os.extsep)
        self.assertEqual(possible_matches, [])

    def test_download_for_fileobj(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        with open(self.filename, 'wb') as f:
            future = self.manager.download(
                self.bucket, self.key, f, self.extra_args
            )
            future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_download_for_seekable_filelike_obj(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        # Create a file-like object to test. In this case, it is a BytesIO
        # object.
        bytes_io = BytesIO()

        future = self.manager.download(
            self.bucket, self.key, bytes_io, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        bytes_io.seek(0)
        self.assertEqual(self.content, bytes_io.read())

    def test_download_for_nonseekable_filelike_obj(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        with open(self.filename, 'wb') as f:
            future = self.manager.download(
                self.bucket, self.key, NonSeekableWriter(f), self.extra_args
            )
            future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_download_cleanup_on_failure(self):
        self.add_head_object_response()

        # Throw an error on the download
        self.stubber.add_client_error('get_object')

        future = self.manager.download(**self.create_call_kwargs())

        with self.assertRaises(ClientError):
            future.result()
        # Make sure the actual file and the temporary do not exist
        # by globbing for the file and any of its extensions
        possible_matches = glob.glob(f'{self.filename}*')
        self.assertEqual(possible_matches, [])

    def test_download_with_nonexistent_directory(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        call_kwargs = self.create_call_kwargs()
        call_kwargs['fileobj'] = os.path.join(
            self.tempdir, 'missing-directory', 'myfile'
        )
        future = self.manager.download(**call_kwargs)
        with self.assertRaises(IOError):
            future.result()

    def test_retries_and_succeeds(self):
        self.add_head_object_response()
        # Insert a response that will trigger a retry.
        self.add_n_retryable_get_object_responses(1)
        # Add the normal responses to simulate the download proceeding
        # as normal after the retry.
        self.add_successful_get_object_responses()

        future = self.manager.download(**self.create_call_kwargs())
        future.result()

        # The retry should have been consumed and the process should have
        # continued using the successful responses.
        self.stubber.assert_no_pending_responses()
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_retry_failure(self):
        self.add_head_object_response()

        max_retries = 3
        self.config.num_download_attempts = max_retries
        self._manager = TransferManager(self.client, self.config)
        # Add responses that fill up the maximum number of retries.
        self.add_n_retryable_get_object_responses(max_retries)

        future = self.manager.download(**self.create_call_kwargs())

        # A retry exceeded error should have happened.
        with self.assertRaises(RetriesExceededError):
            future.result()

        # All of the retries should have been used up.
        self.stubber.assert_no_pending_responses()

    def test_retry_rewinds_callbacks(self):
        self.add_head_object_response()
        # Insert a response that will trigger a retry after one read of the
        # stream has been made.
        self.add_n_retryable_get_object_responses(1, num_reads=1)
        # Add the normal responses to simulate the download proceeding
        # as normal after the retry.
        self.add_successful_get_object_responses()

        recorder_subscriber = RecordingSubscriber()
        # Set the streaming to a size that is smaller than the data we
        # currently provide to it to simulate rewinds of callbacks.
        self.config.io_chunksize = 3
        future = self.manager.download(
            subscribers=[recorder_subscriber], **self.create_call_kwargs()
        )
        future.result()

        # Ensure that there is no more remaining responses and that contents
        # are correct.
        self.stubber.assert_no_pending_responses()
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

        # Assert that the number of bytes seen is equal to the length of
        # downloaded content.
        self.assertEqual(
            recorder_subscriber.calculate_bytes_seen(), len(self.content)
        )

        # Also ensure that the second progress invocation was negative three
        # because a retry happened on the second read of the stream and we
        # know that the chunk size for each read is 3.
        progress_byte_amts = [
            call['bytes_transferred']
            for call in recorder_subscriber.on_progress_calls
        ]
        self.assertEqual(-3, progress_byte_amts[1])

    def test_can_provide_file_size_and_etag(self):
        self.add_successful_get_object_responses()

        call_kwargs = self.create_call_kwargs()
        call_kwargs['subscribers'] = [
            FileSizeProvider(len(self.content)),
            ETagProvider(self.etag),
        ]

        future = self.manager.download(**call_kwargs)
        future.result()

        # The HeadObject should have not happened and should have been able
        # to successfully download the file.
        self.stubber.assert_no_pending_responses()
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_uses_provided_osutil(self):
        osutil = RecordingOSUtils()
        # Use the recording os utility for the transfer manager
        self._manager = TransferManager(self.client, self.config, osutil)

        self.add_head_object_response()
        self.add_successful_get_object_responses()

        future = self.manager.download(**self.create_call_kwargs())
        future.result()
        # The osutil should have had its open() method invoked when opening
        # a temporary file and its rename_file() method invoked when the
        # the temporary file was moved to its final location.
        self.assertEqual(len(osutil.open_records), 1)
        self.assertEqual(len(osutil.rename_records), 1)

    @skip_if_windows('Windows does not support UNIX special files')
    @skip_if_using_serial_implementation(
        'A separate thread is needed to read from the fifo'
    )
    def test_download_for_fifo_file(self):
        self.add_head_object_response()
        self.add_successful_get_object_responses()

        # Create the fifo file
        os.mkfifo(self.filename)

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )

        # The call to open a fifo will block until there is both a reader
        # and a writer, so we need to open it for reading after we've
        # started the transfer.
        with open(self.filename, 'rb') as fifo:
            future.result()
            self.assertEqual(fifo.read(), self.content)

    def test_raise_exception_on_s3_object_lambda_resource(self):
        s3_object_lambda_arn = (
            'arn:aws:s3-object-lambda:us-west-2:123456789012:'
            'accesspoint:my-accesspoint'
        )
        with self.assertRaisesRegex(ValueError, 'methods do not support'):
            self.manager.download(
                s3_object_lambda_arn, self.key, self.filename, self.extra_args
            )


class TestNonRangedDownload(BaseDownloadTest):
    # TODO: If you want to add tests outside of this test class and still
    # subclass from BaseDownloadTest you need to set ``__test__ = True``. If
    # you do not, your tests will not get picked up by the test runner! This
    # needs to be done until we find a better way to ignore running test cases
    # from the general test base class, which we do not want ran.
    __test__ = True

    def test_download(self):
        self.extra_args['RequestPayer'] = 'requester'
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
            'RequestPayer': 'requester',
        }
        self.add_head_object_response(expected_params)
        self.add_successful_get_object_responses(expected_params)
        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_download_with_checksum_enabled(self):
        self.extra_args['ChecksumMode'] = 'ENABLED'
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
            'ChecksumMode': 'ENABLED',
        }
        self.add_head_object_response(expected_params)
        self.add_successful_get_object_responses(expected_params)
        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_allowed_copy_params_are_valid(self):
        op_model = self.client.meta.service_model.operation_model('GetObject')
        for allowed_upload_arg in self._manager.ALLOWED_DOWNLOAD_ARGS:
            self.assertIn(allowed_upload_arg, op_model.input_shape.members)

    def test_download_empty_object(self):
        self.content = b''
        self.stream = BytesIO(self.content)
        self.add_head_object_response()
        self.add_successful_get_object_responses()
        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the empty file exists
        with open(self.filename, 'rb') as f:
            self.assertEqual(b'', f.read())

    def test_uses_bandwidth_limiter(self):
        self.content = b'a' * 1024 * 1024
        self.stream = BytesIO(self.content)
        self.config = TransferConfig(
            max_request_concurrency=1, max_bandwidth=len(self.content) / 2
        )
        self._manager = TransferManager(self.client, self.config)

        self.add_head_object_response()
        self.add_successful_get_object_responses()

        start = time.time()
        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()
        # This is just a smoke test to make sure that the limiter is
        # being used and not necessary its exactness. So we set the maximum
        # bandwidth to len(content)/2 per sec and make sure that it is
        # noticeably slower. Ideally it will take more than two seconds, but
        # given tracking at the beginning of transfers are not entirely
        # accurate setting at the initial start of a transfer, we give us
        # some flexibility by setting the expected time to half of the
        # theoretical time to take.
        self.assertGreaterEqual(time.time() - start, 1)

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())


class TestRangedDownload(BaseDownloadTest):
    # TODO: If you want to add tests outside of this test class and still
    # subclass from BaseDownloadTest you need to set ``__test__ = True``. If
    # you do not, your tests will not get picked up by the test runner! This
    # needs to be done until we find a better way to ignore running test cases
    # from the general test base class, which we do not want ran.
    __test__ = True

    def setUp(self):
        super().setUp()
        self.config = TransferConfig(
            max_request_concurrency=1,
            multipart_threshold=1,
            multipart_chunksize=4,
        )
        self._manager = TransferManager(self.client, self.config)

    def create_stubbed_responses(self):
        return [
            {
                'method': 'head_object',
                'service_response': {
                    'ContentLength': len(self.content),
                    'ETag': self.etag,
                },
            },
            {
                'method': 'get_object',
                'service_response': {'Body': BytesIO(self.content[0:4])},
            },
            {
                'method': 'get_object',
                'service_response': {'Body': BytesIO(self.content[4:8])},
            },
            {
                'method': 'get_object',
                'service_response': {'Body': BytesIO(self.content[8:])},
            },
        ]

    def create_expected_progress_callback_info(self):
        return [
            {'bytes_transferred': 4},
            {'bytes_transferred': 4},
            {'bytes_transferred': 2},
        ]

    def test_download(self):
        self.extra_args['RequestPayer'] = 'requester'
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
            'RequestPayer': 'requester',
        }
        expected_ranges = ['bytes=0-3', 'bytes=4-7', 'bytes=8-']
        stubbed_ranges = ['bytes 0-3/10', 'bytes 4-7/10', 'bytes 8-9/10']
        self.add_head_object_response(expected_params)
        self.add_successful_get_object_responses(
            {**expected_params, 'IfMatch': self.etag},
            expected_ranges,
            [{"ContentRange": r} for r in stubbed_ranges],
        )

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_download_with_checksum_enabled(self):
        self.extra_args['ChecksumMode'] = 'ENABLED'
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
            'ChecksumMode': 'ENABLED',
        }
        expected_ranges = ['bytes=0-3', 'bytes=4-7', 'bytes=8-']
        self.add_head_object_response(expected_params)
        self.add_successful_get_object_responses(
            {**expected_params, 'IfMatch': self.etag}, expected_ranges
        )

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_download_raises_if_content_range_mismatch(self):
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
        }
        expected_ranges = ['bytes=0-3', 'bytes=4-7', 'bytes=8-']
        # Note that the final retrieved range should be `bytes 8-9/10`.
        stubbed_ranges = ['bytes 0-3/10', 'bytes 4-7/10', 'bytes 7-8/10']
        self.add_head_object_response(expected_params)
        self.add_successful_get_object_responses(
            {**expected_params, 'IfMatch': self.etag},
            expected_ranges,
            [{"ContentRange": r} for r in stubbed_ranges],
        )

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('does not match requested start', str(e.exception))

    def test_download_raises_if_etag_validation_fails(self):
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
        }
        expected_ranges = ['bytes=0-3', 'bytes=4-7']
        self.add_head_object_response(expected_params)

        # Add successful GetObject responses for the first 2 requests.
        for i, stubbed_response in enumerate(
            self.create_stubbed_responses()[1:3]
        ):
            stubbed_response['expected_params'] = copy.deepcopy(
                {**expected_params, 'IfMatch': self.etag}
            )
            stubbed_response['expected_params']['Range'] = expected_ranges[i]
            self.stubber.add_response(**stubbed_response)

        # Simulate ETag validation failure by adding a
        # client error for the last GetObject request.
        self.stubber.add_client_error(
            method='get_object',
            service_error_code='PreconditionFailed',
            service_message=(
                'At least one of the pre-conditions you specified did not hold'
            ),
            http_status_code=412,
        )

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        with self.assertRaises(S3DownloadFailedError) as e:
            future.result()
        self.assertIn('did not match expected ETag', str(e.exception))

        # Ensure no data is written to disk.
        self.assertFalse(os.path.exists(self.filename))

    def test_download_without_etag(self):
        expected_params = {
            'Bucket': self.bucket,
            'Key': self.key,
        }
        expected_ranges = ['bytes=0-3', 'bytes=4-7', 'bytes=8-']

        # Stub HeadObject response with no ETag
        head_object_response = {
            'method': 'head_object',
            'service_response': {
                'ContentLength': len(self.content),
            },
            'expected_params': expected_params,
        }
        self.stubber.add_response(**head_object_response)

        # This asserts that IfMatch isn't in the GetObject requests.
        self.add_successful_get_object_responses(
            expected_params, expected_ranges
        )

        future = self.manager.download(
            self.bucket, self.key, self.filename, self.extra_args
        )
        future.result()

        # Ensure that the contents are correct
        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())


class TestDownloadResponseChecksumValidationWhenRequired(StubbedClientTest):
    """Exercises the HEAD-less download path enabled when a client is
    configured with ``response_checksum_validation="when_required"``.

    Note: unlike ``TestDownloadResponseChecksumValidationWhenRequired`` in the integ suite (which
    subclasses ``TestDownload`` to re-run every inherited test method under
    the alternate config), this class does not re-use the other functional
    download tests. It only inherits ``StubbedClientTest`` for stubber setup
    helpers and defines its own targeted tests below. The inherited
    ``TestDownload`` / ``TestRangedDownload`` functional tests hard-code
    HEAD-request expectations in their stubs, which do not apply when the
    HEAD-less branch is taken.
    """

    def setUp(self):
        super().setUp()
        self.reset_stubber_with_new_client(
            {'config': Config(response_checksum_validation="when_required")}
        )
        self.config = TransferConfig(max_request_concurrency=1)
        self.manager = TransferManager(self.client, self.config)
        self.tempdir = tempfile.mkdtemp()
        self.filename = os.path.join(self.tempdir, 'myfile')
        self.bucket = 'mybucket'
        self.key = 'mykey'
        self.etag = 'myetag'
        self.content = b'my content'

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.tempdir)

    def test_single_chunk_download_skips_head(self):
        chunk_size = self.config.multipart_chunksize
        self.stubber.add_response(
            method='get_object',
            service_response={
                'Body': BytesIO(self.content),
                'ContentRange': f'bytes 0-{len(self.content) - 1}/{len(self.content)}',
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
            },
        )

        future = self.manager.download(self.bucket, self.key, self.filename)
        future.result()

        with open(self.filename, 'rb') as f:
            self.assertEqual(self.content, f.read())

    def test_empty_object_download_skips_second_get(self):
        chunk_size = self.config.multipart_chunksize
        # S3 returns InvalidRange for a ranged GET on a 0-byte object;
        # the download path must surface an empty file without a retry GET.
        self.stubber.add_client_error(
            method='get_object',
            service_error_code='InvalidRange',
            service_message='The requested range is not satisfiable',
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
            },
        )

        future = self.manager.download(self.bucket, self.key, self.filename)
        future.result()

        with open(self.filename, 'rb') as f:
            self.assertEqual(b'', f.read())
        self.assertEqual(future.meta.size, 0)

    def test_multipart_download_schedules_remaining_chunks(self):
        # Object larger than a single chunk should trigger scheduling of
        # additional ranged GETs from _schedule_remaining_chunks, each
        # carrying the IfMatch header from the first-chunk response ETag.
        chunk_size = self.config.multipart_chunksize
        total_size = chunk_size * 2 + 7
        content = b'x' * total_size
        self.stubber.add_response(
            method='get_object',
            service_response={
                'Body': BytesIO(content[:chunk_size]),
                'ContentRange': f'bytes 0-{chunk_size - 1}/{total_size}',
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
            },
        )
        for i in (1, 2):
            start = i * chunk_size
            end = min(start + chunk_size, total_size) - 1
            range_header = (
                f'bytes={start}-' if i == 2 else f'bytes={start}-{end}'
            )
            self.stubber.add_response(
                method='get_object',
                service_response={'Body': BytesIO(content[start : end + 1])},
                expected_params={
                    'Bucket': self.bucket,
                    'Key': self.key,
                    'Range': range_header,
                    'IfMatch': self.etag,
                },
            )

        future = self.manager.download(self.bucket, self.key, self.filename)
        future.result()

        with open(self.filename, 'rb') as f:
            self.assertEqual(content, f.read())

    def test_first_get_uses_ifmatch_when_etag_provided(self):
        # If the caller pre-provides the ETag (e.g. via a subscriber from a
        # prior HEAD), the first GET must also carry IfMatch.
        chunk_size = self.config.multipart_chunksize
        self.stubber.add_response(
            method='get_object',
            service_response={
                'Body': BytesIO(self.content),
                'ContentRange': f'bytes 0-{len(self.content) - 1}/{len(self.content)}',
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
                'IfMatch': self.etag,
            },
        )

        future = self.manager.download(
            self.bucket,
            self.key,
            self.filename,
            subscribers=[ETagProvider(self.etag)],
        )
        future.result()

    def test_zero_length_response_writes_empty_file(self):
        # Some callers may return a successful 0-byte response (ContentLength
        # 0) instead of InvalidRange; the download must still produce the
        # output file by forcing the DeferredOpenFile open.
        chunk_size = self.config.multipart_chunksize
        self.stubber.add_response(
            method='get_object',
            service_response={
                'Body': BytesIO(b''),
                'ContentLength': 0,
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
            },
        )

        future = self.manager.download(self.bucket, self.key, self.filename)
        future.result()

        with open(self.filename, 'rb') as f:
            self.assertEqual(b'', f.read())
        self.assertEqual(future.meta.size, 0)

    def test_download_raises_if_content_range_mismatch(self):
        # The first-chunk response's ContentRange must match what we asked
        # for. A mismatched start surfaces S3ValidationError via future.result().
        chunk_size = self.config.multipart_chunksize
        self.stubber.add_response(
            method='get_object',
            service_response={
                'Body': BytesIO(self.content),
                'ContentRange': f'bytes 100-{len(self.content) - 1}/{len(self.content)}',
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'Range': f'bytes=0-{chunk_size - 1}',
            },
        )

        future = self.manager.download(self.bucket, self.key, self.filename)
        with self.assertRaises(S3ValidationError) as e:
            future.result()
        self.assertIn('does not match requested start', str(e.exception))


class GatedNonSeekableWriter:
    """A forward-only target whose writes can be blocked and released.

    Once ``block_after`` bytes have been written, subsequent writes
    block until ``release()`` is called, simulating a stalled consumer.
    """

    def __init__(self, block_after=None):
        self._gate = threading.Event()
        self._gate.set()
        self._block_after = block_after
        self._lock = threading.Lock()
        self.received = bytearray()

    @property
    def written_bytes(self):
        with self._lock:
            return len(self.received)

    def write(self, data):
        self._gate.wait()
        with self._lock:
            self.received += bytes(data)
            should_block = (
                self._block_after is not None
                and len(self.received) >= self._block_after
            )
        if should_block:
            self._gate.clear()
        return len(data)

    def release(self):
        self._block_after = None
        self._gate.set()


class GatedSeekableWriter:
    """A seekable target whose writes block until released."""

    def __init__(self):
        self._gate = threading.Event()
        self._buffer = BytesIO()
        self._lock = threading.Lock()
        self._written = 0

    def seekable(self):
        return True

    def seek(self, pos, whence=0):
        return self._buffer.seek(pos, whence)

    def tell(self):
        return self._buffer.tell()

    @property
    def written_bytes(self):
        with self._lock:
            return self._written

    def write(self, data):
        self._gate.wait()
        with self._lock:
            written = self._buffer.write(data)
            self._written += written
        return written

    def release(self):
        self._gate.set()

    def content(self):
        return self._buffer.getvalue()


class ProgressRecorder:
    """A subscriber that records how many bytes were read from S3."""

    def __init__(self):
        self._lock = threading.Lock()
        self._bytes_transferred = 0

    @property
    def received(self):
        with self._lock:
            return self._bytes_transferred

    def on_progress(self, future, bytes_transferred, **kwargs):
        with self._lock:
            self._bytes_transferred += bytes_transferred


class TestDownloadBackpressureAndReceipts(StubbedClientTest):
    def setUp(self):
        super().setUp()
        self.bucket = 'mybucket'
        self.key = 'mykey'
        self.etag = 'myetag'
        self.tempdir = tempfile.mkdtemp()

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.tempdir)

    def add_download_responses(self, content, chunksize):
        self.stubber.add_response(
            'head_object',
            {'ContentLength': len(content), 'ETag': self.etag},
        )
        for i in range(0, len(content), chunksize):
            self.stubber.add_response(
                'get_object', {'Body': BytesIO(content[i : i + chunksize])}
            )

    def wait_until(self, condition, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.01)
        return False

    def make_config(self, chunk, buffer_bytes, concurrency=4):
        return TransferConfig(
            multipart_threshold=chunk,
            multipart_chunksize=chunk,
            max_request_concurrency=concurrency,
            max_download_buffer_bytes=buffer_bytes,
        )

    def test_blocked_target_bounds_buffering_and_receipts_queryable(self):
        chunk = 1024 * 1024
        content = b'x' * (8 * chunk)
        buffer_limit = chunk
        concurrency = 4
        io_chunksize = 256 * 1024
        config = self.make_config(chunk, buffer_limit, concurrency)
        config.io_chunksize = io_chunksize
        manager = TransferManager(self.client, config)
        self.add_download_responses(content, chunk)
        progress = ProgressRecorder()
        writer = GatedNonSeekableWriter(block_after=chunk)
        future = manager.download(
            self.bucket, self.key, writer, subscribers=[progress]
        )
        try:
            # Wait until the consumer is stalled and the producers have
            # filled the download buffer.
            stalled = self.wait_until(
                lambda: (
                    writer.written_bytes >= chunk
                    and progress.received - writer.written_bytes
                    >= buffer_limit
                )
            )
            self.assertTrue(
                stalled, 'download did not stall on the blocked target'
            )
            # Data received but not yet consumed by the target must stay
            # bounded by the buffer limit plus what the producer threads
            # can hold in flight plus the single chunk the limiter lets
            # through to keep the pipeline from deadlocking.
            slack = (concurrency + 1) * io_chunksize
            self.assertLessEqual(
                progress.received - writer.written_bytes,
                buffer_limit + slack,
            )
            # Receipts must be queryable in the middle of the download,
            # not just once the whole object has been transferred.
            self.assertFalse(future.done())
            tracker = future.meta.write_receipt_tracker
            self.assertIsNotNone(tracker)
            receipt = tracker.receipt()
            self.assertGreater(receipt.committed, 0)
            self.assertLessEqual(receipt.committed, writer.written_bytes)
            self.assertTrue(tracker.is_consumed(0, receipt.committed))
            self.assertFalse(tracker.is_consumed(0, len(content)))
        finally:
            writer.release()
        future.result()
        self.assertEqual(bytes(writer.received), content)
        receipt = future.meta.write_receipt_tracker.receipt()
        self.assertEqual(receipt.committed, len(content))
        self.assertEqual(receipt.pending, 0)
        self.assertTrue(receipt.closed)

    def test_seekable_target_receipts_track_proven_writes(self):
        chunk = 1024 * 1024
        content = b'y' * (4 * chunk)
        config = self.make_config(chunk, chunk)
        manager = TransferManager(self.client, config)
        self.add_download_responses(content, chunk)
        progress = ProgressRecorder()
        writer = GatedSeekableWriter()
        future = manager.download(
            self.bucket, self.key, writer, subscribers=[progress]
        )
        try:
            # The target never accepts a write until released, so the
            # buffer fills up and nothing can be committed yet.
            stalled = self.wait_until(lambda: progress.received >= chunk)
            self.assertTrue(
                stalled, 'download did not stall on the blocked target'
            )
            self.assertEqual(writer.written_bytes, 0)
            tracker = future.meta.write_receipt_tracker
            self.assertIsNotNone(tracker)
            self.assertEqual(tracker.committed, 0)
            self.assertFalse(tracker.is_consumed(0, 1))
        finally:
            writer.release()
        future.result()
        self.assertEqual(writer.content(), content)
        tracker = future.meta.write_receipt_tracker
        self.assertEqual(tracker.committed, len(content))
        self.assertTrue(tracker.is_consumed(0, len(content)))
        self.assertTrue(tracker.closed)

    def test_cancel_provides_definite_resumable_position(self):
        chunk = 1024 * 1024
        content = b'z' * (8 * chunk)
        config = self.make_config(chunk, chunk)
        manager = TransferManager(self.client, config)
        self.add_download_responses(content, chunk)
        progress = ProgressRecorder()
        writer = GatedNonSeekableWriter(block_after=chunk)
        future = manager.download(
            self.bucket, self.key, writer, subscribers=[progress]
        )
        stalled = self.wait_until(
            lambda: (
                writer.written_bytes >= chunk
                and progress.received - writer.written_bytes >= chunk
            )
        )
        self.assertTrue(stalled, 'download did not stall on the target')
        future.cancel()
        # Let the blocked and queued writes drain so the transfer can
        # announce that it is done.
        writer.release()
        with self.assertRaises(CancelledError):
            future.result()
        # The committed prefix is the position a reopened download can
        # resume from, and it matches what the target provably consumed.
        tracker = future.meta.write_receipt_tracker
        committed = tracker.committed
        self.assertGreater(committed, 0)
        self.assertLess(committed, len(content))
        self.assertEqual(committed, writer.written_bytes)
        self.assertTrue(tracker.is_consumed(0, committed))
        self.assertFalse(
            tracker.is_consumed(committed, len(content) - committed)
        )

    def test_unblocked_throughput_not_reduced_by_backpressure(self):
        chunk = 1024 * 1024
        content = b'w' * (32 * chunk)

        def download_once(max_download_buffer_bytes):
            config = self.make_config(chunk, max_download_buffer_bytes)
            with TransferManager(self.client, config) as manager:
                self.add_download_responses(content, chunk)
                writer = NonSeekableWriter(BytesIO())
                start = time.monotonic()
                future = manager.download(self.bucket, self.key, writer)
                future.result()
                return time.monotonic() - start

        # Warm up shared resources so both paths are measured equally.
        download_once(48 * chunk)
        # 32 MiB never reaches the 48 MiB limit, so the backpressure
        # path must not materially slow the download down. The runs are
        # interleaved and the best times are compared so incidental
        # load does not skew the measurement: throughput with the
        # limiter stays within 80% of throughput without it.
        limited = []
        unlimited = []
        for _ in range(5):
            limited.append(download_once(48 * chunk))
            unlimited.append(download_once(None))
        self.assertLessEqual(min(limited), min(unlimited) / 0.8)
