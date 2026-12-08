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
import threading
import unittest

from s3transfer.copystate import (
    CopyCheckpointError,
    LocalObjectService,
    SourceSnapshot,
)


def snapshot(version_id='v1', etag='"abc"', size=10):
    return SourceSnapshot(
        bucket='src-bucket',
        key='src-key',
        version_id=version_id,
        etag=etag,
        size=size,
    )


class TestLocalObjectService(unittest.TestCase):
    def setUp(self):
        self.service = LocalObjectService()
        self.service.create_copy_record(
            transfer_id=0,
            source_snapshot=snapshot(),
            is_multipart=True,
            dest_bucket='dest-bucket',
            dest_key='dest-key',
            call_args=object(),
            part_size=5,
        )

    def test_record_part_accumulates_published_bytes(self):
        self.service.record_part(
            0, 'upload-1', {'ETag': '"e1"', 'PartNumber': 1}, 5
        )
        self.service.record_part(
            0, 'upload-1', {'ETag': '"e2"', 'PartNumber': 2}, 5
        )
        checkpoint = self.service.get_checkpoint(0)
        self.assertEqual(checkpoint.upload_id, 'upload-1')
        self.assertEqual(checkpoint.published_bytes, 10)
        self.assertEqual(
            [part['PartNumber'] for part in checkpoint.parts], [1, 2]
        )

    def test_record_part_is_idempotent_for_a_part_number(self):
        self.service.record_part(
            0, 'upload-1', {'ETag': '"e1"', 'PartNumber': 1}, 5
        )
        self.service.record_part(
            0, 'upload-1', {'ETag': '"e1"', 'PartNumber': 1}, 5
        )
        checkpoint = self.service.get_checkpoint(0)
        self.assertEqual(len(checkpoint.parts), 1)
        self.assertEqual(checkpoint.published_bytes, 5)

    def test_record_part_rejects_a_different_upload_id(self):
        self.service.record_part(
            0, 'upload-1', {'ETag': '"e1"', 'PartNumber': 1}, 5
        )
        with self.assertRaises(CopyCheckpointError):
            self.service.record_part(
                0,
                'upload-2',
                {'ETag': '"e2"', 'PartNumber': 2},
                5,
            )

    def test_replace_part_keeps_published_bytes_stable(self):
        self.service.record_part(
            0, 'upload-1', {'ETag': '"old"', 'PartNumber': 1}, 5
        )
        self.service.replace_part(
            0, 'upload-1', {'ETag': '"new"', 'PartNumber': 1}
        )
        checkpoint = self.service.get_checkpoint(0)
        self.assertEqual(checkpoint.parts[0]['ETag'], '"new"')
        self.assertEqual(checkpoint.published_bytes, 5)

    def test_served_source_version_must_match_the_snapshot(self):
        self.service.verify_served_source_version(0, 'v1')
        with self.assertRaises(CopyCheckpointError):
            self.service.verify_served_source_version(0, 'v2')

    def test_missing_served_version_is_not_rejected(self):
        # ETag preconditions still protect the batch when the service
        # does not report a source version id.
        self.service.verify_served_source_version(0, None)
        self.service.verify_served_source_version(0, '')

    def test_retained_record_survives_finalize_and_is_resumable(self):
        self.service.mark_retained(0)
        # The failure cleanup must not drop a retained record.
        self.service.finalize_transfer(0)
        record = self.service.find_retained_copy('dest-bucket', 'dest-key')
        self.assertIsNotNone(record)
        self.assertEqual(
            self.service.get_transfer_id(record), 0
        )

    def test_ordinary_record_is_discarded_on_finalize(self):
        self.service.finalize_transfer(0)
        self.assertIsNone(self.service.get_copy_record(0))
        self.assertIsNone(
            self.service.find_retained_copy('dest-bucket', 'dest-key')
        )

    def test_complete_removes_the_record(self):
        self.service.complete(
            0, etag='"dest"', version_id='d1', size=10
        )
        self.assertIsNone(self.service.get_copy_record(0))
        self.assertIsNone(
            self.service.find_retained_copy('dest-bucket', 'dest-key')
        )

    def test_retained_lookup_is_scoped_to_the_destination_key(self):
        self.service.mark_retained(0)
        self.assertIsNone(
            self.service.find_retained_copy('dest-bucket', 'other-key')
        )
        self.assertIsNotNone(
            self.service.find_retained_copy('dest-bucket', 'dest-key')
        )

    def test_a_retained_record_can_only_be_claimed_once(self):
        self.service.mark_retained(0)
        first = self.service.find_retained_copy(
            'dest-bucket', 'dest-key'
        )
        second = self.service.find_retained_copy(
            'dest-bucket', 'dest-key'
        )
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.service.release_resume_claim(0)
        self.assertIsNotNone(
            self.service.find_retained_copy('dest-bucket', 'dest-key')
        )

    def test_concurrent_part_records_never_lose_bytes(self):
        def worker(part_number):
            self.service.record_part(
                0,
                'upload-1',
                {'ETag': f'"e{part_number}"', 'PartNumber': part_number},
                1,
            )

        threads = [
            threading.Thread(target=worker, args=(number,))
            for number in range(1, 21)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        checkpoint = self.service.get_checkpoint(0)
        self.assertEqual(len(checkpoint.parts), 20)
        self.assertEqual(checkpoint.published_bytes, 20)

    def test_unknown_transfer_id_is_an_error(self):
        with self.assertRaises(CopyCheckpointError):
            self.service.get_checkpoint(99)


if __name__ == '__main__':
    unittest.main()
