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
import hashlib
from unittest import mock

from botocore.exceptions import ReadTimeoutError

from s3transfer.copies import CopyCompleteMultipartUploadTask
from s3transfer.copystate import LocalObjectService
from s3transfer.exceptions import (
    S3CopyFailedError,
    S3CopyVerificationPendingError,
)
from s3transfer.manager import TransferConfig, TransferManager
from s3transfer.utils import MIN_UPLOAD_CHUNKSIZE
from tests import StubbedClientTest


def md5_hex(text):
    return hashlib.md5(text.encode()).hexdigest()


def multipart_etag(part_etags):
    digest = hashlib.md5()
    for etag in part_etags:
        digest.update(bytes.fromhex(etag))
    return f'"{digest.hexdigest()}-{len(part_etags)}"'


def transport_error():
    return ReadTimeoutError(endpoint_url='https://example.invalid')


class VersionConsistencyTestBase(StubbedClientTest):
    def setUp(self):
        super().setUp()
        self.bucket = 'mybucket'
        self.key = 'mykey'
        self.etag = 'myetag'
        self.multipart_id = 'my-upload-id'
        self.copy_source = {'Bucket': 'mysourcebucket', 'Key': 'mysourcekey'}
        self.half_chunksize = int(MIN_UPLOAD_CHUNKSIZE / 2)
        self.content = b'0' * (
            2 * MIN_UPLOAD_CHUNKSIZE + self.half_chunksize
        )
        self.part_etags = [md5_hex(f'part-{i}') for i in range(1, 4)]
        self.expected_dest_etag = multipart_etag(self.part_etags)
        self.local_object_service = LocalObjectService()

    def make_manager(self, multipart=False):
        if multipart:
            config = TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=1,
                multipart_chunksize=4,
            )
        else:
            config = TransferConfig(
                max_request_concurrency=1,
                multipart_chunksize=MIN_UPLOAD_CHUNKSIZE,
                multipart_threshold=MIN_UPLOAD_CHUNKSIZE * 4,
            )
        return TransferManager(
            self.client,
            config,
            local_object_service=self.local_object_service,
        )

    def copy_kwargs(self, key=None):
        return {
            'copy_source': self.copy_source,
            'bucket': self.bucket,
            'key': key or self.key,
        }

    def add_source_head(self, etag=None, version_id=None, if_match=None):
        expected_params = {
            'Bucket': 'mysourcebucket',
            'Key': 'mysourcekey',
        }
        if if_match:
            expected_params['IfMatch'] = if_match
        response = {
            'ContentLength': len(self.content),
            'ETag': etag or self.etag,
        }
        if version_id:
            response['VersionId'] = version_id
        self.stubber.add_response(
            'head_object',
            service_response=response,
            expected_params=expected_params,
        )

    def add_create_mpu(self):
        self.stubber.add_response(
            'create_multipart_upload',
            service_response={'UploadId': self.multipart_id},
            expected_params={'Bucket': self.bucket, 'Key': self.key},
        )

    def add_part_copies(self):
        ranges = [
            'bytes=0-5242879',
            'bytes=5242880-10485759',
            'bytes=10485760-13107199',
        ]
        for index, (etag, range_value) in enumerate(
            zip(self.part_etags, ranges), 1
        ):
            self.stubber.add_response(
                'upload_part_copy',
                service_response={'CopyPartResult': {'ETag': etag}},
                expected_params={
                    'Bucket': self.bucket,
                    'Key': self.key,
                    'CopySource': self.copy_source,
                    'UploadId': self.multipart_id,
                    'PartNumber': index,
                    'CopySourceRange': range_value,
                    'CopySourceIfMatch': self.etag,
                },
            )

    def add_destination_head(self, etag, content_length, version_id=None):
        response = {'ETag': etag, 'ContentLength': content_length}
        if version_id:
            response['VersionId'] = version_id
        self.stubber.add_response(
            'head_object',
            service_response=response,
            expected_params={'Bucket': self.bucket, 'Key': self.key},
        )


class TestSingleCopyGenerationPinning(VersionConsistencyTestBase):
    def test_single_copy_pins_observed_etag_with_if_match(self):
        manager = self.make_manager()
        self.add_source_head(etag='"source-etag"')
        self.stubber.add_response(
            'copy_object',
            service_response={},
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'CopySource': self.copy_source,
                'CopySourceIfMatch': '"source-etag"',
            },
        )
        manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()

    def test_single_copy_keeps_a_caller_supplied_if_match(self):
        manager = self.make_manager()
        self.add_source_head(
            etag='"source-etag"', if_match='"caller-pinned"'
        )
        self.stubber.add_response(
            'copy_object',
            service_response={},
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'CopySource': self.copy_source,
                'CopySourceIfMatch': '"caller-pinned"',
            },
        )
        kwargs = self.copy_kwargs()
        kwargs['extra_args'] = {'CopySourceIfMatch': '"caller-pinned"'}
        manager.copy(**kwargs).result()
        self.stubber.assert_no_pending_responses()

    def test_single_copy_without_an_etag_does_not_invent_a_precondition(self):
        manager = self.make_manager()
        self.stubber.add_response(
            'head_object',
            service_response={'ContentLength': len(self.content)},
            expected_params={
                'Bucket': 'mysourcebucket',
                'Key': 'mysourcekey',
            },
        )
        self.stubber.add_response(
            'copy_object',
            service_response={},
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'CopySource': self.copy_source,
            },
        )
        manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()

    def test_single_copy_equal_length_replacement_is_rejected(self):
        manager = self.make_manager()
        self.add_source_head(etag='"old-generation"')
        self.stubber.add_client_error(
            'copy_object',
            service_error_code='PreconditionFailed',
            http_status_code=412,
        )
        with self.assertRaises(S3CopyFailedError):
            manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()


class TestMultipartCompletionRecovery(VersionConsistencyTestBase):
    def _run_to_ambiguous_completion(self, destination_etag):
        manager = self.make_manager(multipart=True)
        self.add_source_head()
        self.add_create_mpu()
        self.add_part_copies()
        # Keep the patch active for the whole test: the transfer tasks
        # run on background threads after copy() returns the future.
        patcher = mock.patch.object(
            self.client,
            'complete_multipart_upload',
            side_effect=transport_error(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.add_destination_head(
            destination_etag, len(self.content)
        )
        future = manager.copy(**self.copy_kwargs())
        return manager, future, patcher

    def test_lost_completion_with_exact_object_is_claimed(self):
        manager, future, _ = self._run_to_ambiguous_completion(
            self.expected_dest_etag
        )
        future.result()
        self.stubber.assert_no_pending_responses()
        self.assertIsNone(
            self.local_object_service.find_retained_copy(
                self.bucket, self.key
            )
        )

    def test_lost_completion_with_another_batch_version_stays_pending(self):
        manager, future, _ = self._run_to_ambiguous_completion(
            '"another-batch"'
        )
        with self.assertRaises(S3CopyVerificationPendingError):
            future.result()
        retained = self.local_object_service.find_retained_copy(
            self.bucket, self.key
        )
        self.assertIsNotNone(retained)
        self.local_object_service.release_resume_claim(
            self.local_object_service.get_transfer_id(retained)
        )

    def test_retry_completes_retained_upload_without_reuploading_parts(self):
        manager, first, patcher = self._run_to_ambiguous_completion(
            '"another-batch"'
        )
        with self.assertRaises(S3CopyVerificationPendingError):
            first.result()
        patcher.stop()

        # Retry: S3 still holds every part, so only ListParts and
        # CompleteMultipartUpload run. No part stubs are queued, hence any
        # re-upload fails the test.
        self.add_source_head()
        self.stubber.add_response(
            'list_parts',
            service_response={
                'Parts': [
                    {'PartNumber': index, 'ETag': etag}
                    for index, etag in enumerate(self.part_etags, 1)
                ],
                'IsTruncated': False,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'UploadId': self.multipart_id,
                'MaxParts': 1000,
                'PartNumberMarker': 0,
            },
        )
        self.stubber.add_response(
            'complete_multipart_upload',
            service_response={
                'ETag': self.expected_dest_etag,
                'VersionId': 'dest-v1',
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'UploadId': self.multipart_id,
                'MultipartUpload': {
                    'Parts': [
                        {'ETag': etag, 'PartNumber': index}
                        for index, etag in enumerate(self.part_etags, 1)
                    ]
                },
            },
        )
        retry_manager = self.make_manager(multipart=True)
        retry_manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()
        self.assertIsNone(
            self.local_object_service.find_retained_copy(
                self.bucket, self.key
            )
        )

    def test_retry_reuploads_only_the_missing_part(self):
        manager, first, patcher = self._run_to_ambiguous_completion(
            '"another-batch"'
        )
        with self.assertRaises(S3CopyVerificationPendingError):
            first.result()
        patcher.stop()

        self.add_source_head()
        # S3 is missing part 2.
        self.stubber.add_response(
            'list_parts',
            service_response={
                'Parts': [
                    {'PartNumber': 1, 'ETag': self.part_etags[0]},
                    {'PartNumber': 3, 'ETag': self.part_etags[2]},
                ],
                'IsTruncated': False,
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'UploadId': self.multipart_id,
                'MaxParts': 1000,
                'PartNumberMarker': 0,
            },
        )
        fresh_etag = md5_hex('refreshed-part-2')
        self.stubber.add_response(
            'upload_part_copy',
            service_response={'CopyPartResult': {'ETag': fresh_etag}},
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'CopySource': self.copy_source,
                'UploadId': self.multipart_id,
                'PartNumber': 2,
                'CopySourceRange': 'bytes=5242880-10485759',
                'CopySourceIfMatch': self.etag,
            },
        )
        completed_parts = [
            {'ETag': self.part_etags[0], 'PartNumber': 1},
            {'ETag': fresh_etag, 'PartNumber': 2},
            {'ETag': self.part_etags[2], 'PartNumber': 3},
        ]
        self.stubber.add_response(
            'complete_multipart_upload',
            service_response={
                'ETag': multipart_etag(
                    [self.part_etags[0], fresh_etag, self.part_etags[2]]
                )
            },
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'UploadId': self.multipart_id,
                'MultipartUpload': {'Parts': completed_parts},
            },
        )
        retry_manager = self.make_manager(multipart=True)
        retry_manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()

    def test_a_pending_key_does_not_block_another_keys_short_copy(self):
        manager, stuck, _ = self._run_to_ambiguous_completion(
            '"another-batch"'
        )
        with self.assertRaises(S3CopyVerificationPendingError):
            stuck.result()

        # A separate manager sharing the same local service still
        # delivers a small object to a different destination key.  Its
        # transfer id counter is offset because ids are only unique within
        # a single manager's lifecycle.
        other_manager = self.make_manager(multipart=False)
        other_manager._id_counter = 50
        other_kwargs = self.copy_kwargs(key='unrelated-key')
        self.stubber.add_response(
            'head_object',
            service_response={
                'ContentLength': len(self.content),
                'ETag': self.etag,
            },
            expected_params={
                'Bucket': 'mysourcebucket',
                'Key': 'mysourcekey',
            },
        )
        self.stubber.add_response(
            'copy_object',
            service_response={},
            expected_params={
                'Bucket': self.bucket,
                'Key': 'unrelated-key',
                'CopySource': self.copy_source,
                'CopySourceIfMatch': self.etag,
            },
        )
        other_manager.copy(**other_kwargs).result()
        self.stubber.assert_no_pending_responses()
        retained = self.local_object_service.find_retained_copy(
            self.bucket, self.key
        )
        self.assertIsNotNone(retained)
        self.local_object_service.release_resume_claim(
            self.local_object_service.get_transfer_id(retained)
        )


class TestSingleCopyRecovery(VersionConsistencyTestBase):
    def test_lost_single_copy_matching_destination_is_claimed(self):
        manager = self.make_manager()
        self.add_source_head(etag='"source-etag"')
        with mock.patch.object(
            self.client, 'copy_object', side_effect=transport_error()
        ):
            self.add_destination_head('"source-etag"', len(self.content))
            manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()

    def test_lost_single_copy_with_newer_destination_stays_pending(self):
        manager = self.make_manager()
        self.add_source_head(etag='"source-etag"')
        with mock.patch.object(
            self.client, 'copy_object', side_effect=transport_error()
        ):
            self.add_destination_head(
                '"different-object"', len(self.content)
            )
            with self.assertRaises(S3CopyVerificationPendingError):
                manager.copy(**self.copy_kwargs()).result()
        retained = self.local_object_service.find_retained_copy(
            self.bucket, self.key
        )
        self.assertIsNotNone(retained)
        self.local_object_service.release_resume_claim(
            self.local_object_service.get_transfer_id(retained)
        )


class TestServedSourceVersionCheck(VersionConsistencyTestBase):
    def test_part_serving_an_unpinned_version_fails_the_batch(self):
        manager = self.make_manager(multipart=True)
        self.add_source_head(version_id='pinned-version')
        self.add_create_mpu()
        self.stubber.add_response(
            'upload_part_copy',
            service_response={
                'CopyPartResult': {'ETag': self.part_etags[0]},
                'CopySourceVersionId': 'some-other-version',
            },
        )
        # Cleanup must abort the multipart upload on this failure.
        self.stubber.add_response(
            'abort_multipart_upload',
            service_response={},
            expected_params={
                'Bucket': self.bucket,
                'Key': self.key,
                'UploadId': self.multipart_id,
            },
        )
        with self.assertRaises(S3CopyFailedError):
            manager.copy(**self.copy_kwargs()).result()
        self.stubber.assert_no_pending_responses()

    def test_expected_etag_matches_s3_multipart_etag_formula(self):
        self.assertEqual(
            CopyCompleteMultipartUploadTask._compute_multipart_etag(
                [
                    {'ETag': etag, 'PartNumber': index}
                    for index, etag in enumerate(self.part_etags, 1)
                ]
            ),
            self.expected_dest_etag,
        )
