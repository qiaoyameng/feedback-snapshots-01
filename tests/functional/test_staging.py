# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import glob
import hashlib
import os
from io import BytesIO
from unittest import mock

from s3transfer.compat import SOCKET_ERROR
from s3transfer.manager import TransferConfig, TransferManager
from s3transfer.staging import (
    KIND_UPLOAD,
    LEDGER_DIRNAME,
    StagingFileMissingError,
    StagingLedger,
    StagingReaper,
    compute_file_digest,
    ledger_for_path,
)
from tests import FileCreator, StreamWithError, StubbedClientTest


class StagingFunctionalTest(StubbedClientTest):
    def setUp(self):
        super().setUp()
        self.files = FileCreator()
        self.config = TransferConfig(max_request_concurrency=1)
        self.manager = TransferManager(self.client, self.config)
        self.bucket = 'bucket'
        self.key = 'key'

    def tearDown(self):
        self.manager.shutdown()
        super().tearDown()
        self.files.remove_all()


class TestDownloadStaging(StagingFunctionalTest):
    def _stage_download(self, filename, content, etag='etag'):
        stream = BytesIO(content)
        self.stubber.add_response(
            'head_object',
            {'ContentLength': len(content), 'ETag': etag},
            {'Bucket': self.bucket, 'Key': self.key},
        )
        self.stubber.add_response(
            'get_object',
            {'Body': stream},
            {'Bucket': self.bucket, 'Key': self.key},
        )
        return self.manager.download(
            bucket=self.bucket, key=self.key, fileobj=filename
        )

    def test_successful_download_archives_and_clears_ledger(self):
        content = b'complete-download' * 50
        filename = self.files.full_path('downloaded.bin')
        future = self._stage_download(filename, content)
        future.result()
        self.stubber.assert_no_pending_responses()

        # Final bytes are observable and match a freshly computed credential.
        self.assertTrue(os.path.exists(filename))
        self.assertEqual(
            compute_file_digest(filename),
            hashlib.sha256(content).hexdigest(),
        )

        # The hidden ledger directory is empty of records once archived.
        entries = list(
            StagingLedger(os.path.dirname(filename)).iter_entries()
        )
        self.assertEqual(entries, [])
        # No stray temp files remain beside the destination.
        self.assertEqual(
            glob.glob(os.path.join(os.path.dirname(filename), '*.tmp')),
            [],
        )

    def test_failed_download_leaves_reclaimable_orphan(self):
        filename = self.files.full_path('failed.bin')
        # A retryable streaming error on every attempt fails the download.
        failing_stream = StreamWithError(
            BytesIO(b'partial'), SOCKET_ERROR
        )
        self.stubber.add_response(
            'head_object',
            {'ContentLength': 7, 'ETag': 'etag'},
            {'Bucket': self.bucket, 'Key': self.key},
        )
        self.stubber.add_response(
            'get_object',
            {'Body': failing_stream},
            {'Bucket': self.bucket, 'Key': self.key},
        )
        future = self.manager.download(
            bucket=self.bucket, key=self.key, fileobj=filename
        )
        with self.assertRaises(Exception):
            future.result()

        # The failure cleanup removed the partial temp file, leaving a
        # metadata-only (or already discarded) record that never blocks.
        ledger = StagingLedger(os.path.dirname(filename))
        for entry in ledger.iter_entries():
            decision = StagingReaper(ledger).plan()[0]
            self.assertEqual(decision['disposition'], 'reap')

    def test_in_progress_download_kept_file_is_openable(self):
        content = b'in-progress-bytes'
        filename = self.files.full_path('inprogress.bin')
        # Intercept the rename after the credential is captured but before
        # the final rename, representing a workstation still holding the file.
        from s3transfer import utils as utils_module

        real_rename = utils_module.rename_file
        seen = {}

        def capturing_rename(src, dst):
            seen['src'] = src
            seen['digest'] = compute_file_digest(src)
            return real_rename(src, dst)

        with mock.patch(
            's3transfer.utils.rename_file', side_effect=capturing_rename
        ):
            future = self._stage_download(filename, content)
            future.result()
        self.stubber.assert_no_pending_responses()
        self.assertIn('digest', seen)
        self.assertTrue(os.path.exists(filename))

    def test_download_succeeds_when_ledger_unavailable(self):
        content = b'no-ledger-still-downloads'
        filename = self.files.full_path('noledger.bin')

        def raise_oserror(*args, **kwargs):
            raise OSError('ledger directory not writable')

        with mock.patch(
            's3transfer.download.ledger_for_path',
            side_effect=raise_oserror,
        ):
            future = self._stage_download(filename, content)
            future.result()
        self.stubber.assert_no_pending_responses()
        # The bytes still landed at the final destination.
        self.assertTrue(os.path.exists(filename))
        with open(filename, 'rb') as f:
            self.assertEqual(f.read(), content)


class TestUploadStaging(StagingFunctionalTest):
    def test_successful_upload_records_then_drops_source_claim(self):
        source = self.files.create_file(
            'source.csv', b'caller,data\n', mode='wb'
        )
        self.stubber.add_response('put_object', {})
        future = self.manager.upload(
            fileobj=source, bucket=self.bucket, key=self.key
        )
        future.result()
        self.stubber.assert_no_pending_responses()

        # The caller's original file is untouched and no in-flight record
        # remains after success.
        self.assertTrue(os.path.exists(source))
        ledger = ledger_for_path(source)
        self.assertEqual(list(ledger.iter_entries()), [])

    def test_retry_after_cleaner_deletes_source_fails_fast(self):
        source = self.files.create_file(
            'raced.csv', b'will-be-deleted', mode='wb'
        )
        # No PutObject stub is added: the precondition must fail before any
        # request is sent, so a consumed call would fail this test.
        # A cleaner deletes the caller's source right when the transfer is
        # about to (re)open it.  The stat precondition must surface a precise
        # missing-file error before any bytes are sent.
        from s3transfer import upload as upload_module

        real_check = upload_module.check_source_available

        def check_then_missing(filename, size=None):
            os.remove(source)
            return real_check(filename, size)

        with mock.patch(
            's3transfer.upload.check_source_available',
            side_effect=check_then_missing,
        ):
            future = self.manager.upload(
                fileobj=source, bucket=self.bucket, key=self.key
            )
            with self.assertRaises(StagingFileMissingError):
                future.result()
        self.stubber.assert_no_pending_responses()

    def test_failed_upload_records_attempt_and_releases_owner(self):
        source = self.files.create_file(
            'retry.csv', b'retry-bytes', mode='wb'
        )
        # A non-retryable client error fails the single PutObject attempt.
        self.stubber.add_client_error(
            'put_object', service_error_code='AccessDenied'
        )
        future = self.manager.upload(
            fileobj=source, bucket=self.bucket, key=self.key
        )
        with self.assertRaises(Exception):
            future.result()

        # The caller's original survives; the ledger keeps the attempt
        # history but no longer claims an active owner.
        self.assertTrue(os.path.exists(source))
        entries = list(ledger_for_path(source).iter_entries())
        self.assertEqual(len(entries), 1)
        self.assertGreaterEqual(entries[0]['attempts'], 1)
        self.assertIsNone(entries[0]['owner'])

    def test_caller_source_is_never_deleted_by_reaper(self):
        source = self.files.create_file(
            'owned.csv', b'never-touch-me', mode='wb'
        )
        ledger = ledger_for_path(source)
        ledger.register_staged(
            os.path.basename(source),
            KIND_UPLOAD,
            source_name=os.path.abspath(source),
            owner='upload-x',
            owner_pid=os.getpid(),
            size=os.path.getsize(source),
        )
        StagingReaper(ledger).reap(orphan_min_age_seconds=0)
        self.assertTrue(os.path.exists(source))

    def test_upload_succeeds_when_ledger_unavailable(self):
        source = self.files.create_file(
            'noledger.csv', b'still-uploads', mode='wb'
        )
        self.stubber.add_response('put_object', {})

        def raise_oserror(*args, **kwargs):
            raise OSError('ledger directory not writable')

        with mock.patch(
            's3transfer.upload.ledger_for_path', side_effect=raise_oserror
        ):
            future = self.manager.upload(
                fileobj=source, bucket=self.bucket, key=self.key
            )
            future.result()
        self.stubber.assert_no_pending_responses()
        # The caller's source is untouched and no ledger directory was made.
        self.assertTrue(os.path.exists(source))
        self.assertFalse(
            os.path.isdir(os.path.join(
                os.path.dirname(source), LEDGER_DIRNAME
            ))
        )
