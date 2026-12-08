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
"""Local object service for copy version consistency.

The service keeps the in-process bookkeeping for in-flight
:class:`~s3transfer.manager.TransferManager` copies.  For every copy it
records the exact source version the batch was pinned to, the part
requests that actually succeeded together with the bytes they
published, and the exact destination version the batch wrote.

A record whose final request had an ambiguous outcome (for example a
lost completion response) is *retained* and indexed by destination key.
A later retry of the same copy finds that record, verifies the upload
against S3, and either claims the exact object the original batch
produced or finishes the retained multipart upload without re-uploading
parts that S3 already holds.  Anything that cannot be proven to belong
to the batch stays pending instead of advancing a checkpoint.
"""
import threading
from collections import namedtuple


class CopyCheckpointError(Exception):
    """Raised when a copy checkpoint is used inconsistently."""


#: The exact source version a copy batch was started against.
SourceSnapshot = namedtuple(
    'SourceSnapshot',
    ['bucket', 'key', 'version_id', 'etag', 'size'],
)

#: The multipart upload id, the parts that succeeded and the number of
#: bytes those published to S3.
MultipartCheckpoint = namedtuple(
    'MultipartCheckpoint',
    ['upload_id', 'parts', 'published_bytes'],
)

#: The exact destination version a batch wrote.
PublishedObject = namedtuple(
    'PublishedObject',
    ['etag', 'version_id', 'size'],
)


class _CopyRecord:
    def __init__(
        self,
        source_snapshot,
        is_multipart,
        dest_bucket,
        dest_key,
        call_args,
        part_size=None,
    ):
        self.source_snapshot = source_snapshot
        self.is_multipart = is_multipart
        self.dest_bucket = dest_bucket
        self.dest_key = dest_key
        self.call_args = call_args
        self.part_size = part_size
        self.multipart = None
        self.published_object = None
        # When True the record must survive the transfer's failure
        # cleanup because its outcome still needs to be verified.
        self.retain_on_failure = False
        # Guards against two retries verifying the same record at once.
        self.resume_claimed = False
        # Serializes updates from the concurrently running part tasks.
        self.lock = threading.Lock()


class LocalObjectService:
    """Records copy requests and the bytes they published.

    A single instance is shared by all transfers of a
    :class:`~s3transfer.manager.TransferManager`.  State is keyed by the
    transfer id so concurrent copies, including copies of different
    keys, never block or observe one another.  Retained records are
    additionally indexed by destination ``(bucket, key)`` so a retry can
    look up the batch it is finishing.
    """

    def __init__(self):
        self._records = {}
        self._retained_index = {}
        self._lock = threading.Lock()

    def create_copy_record(
        self,
        transfer_id,
        source_snapshot,
        is_multipart,
        dest_bucket,
        dest_key,
        call_args,
        part_size=None,
    ):
        """Open the checkpoint for a new copy batch."""
        with self._lock:
            if transfer_id in self._records:
                raise CopyCheckpointError(
                    f'Copy record for transfer {transfer_id} already exists.'
                )
            record = _CopyRecord(
                source_snapshot=source_snapshot,
                is_multipart=is_multipart,
                dest_bucket=dest_bucket,
                dest_key=dest_key,
                call_args=call_args,
                part_size=part_size,
            )
            self._records[transfer_id] = record
        return record

    def get_copy_record(self, transfer_id):
        """Return the record for a copy, or ``None`` if it is not tracked."""
        with self._lock:
            return self._records.get(transfer_id)

    def get_transfer_id(self, record):
        """Return the transfer id a record is stored under, or ``None``."""
        with self._lock:
            for transfer_id, candidate in self._records.items():
                if candidate is record:
                    return transfer_id
        return None

    def record_part(self, transfer_id, upload_id, part, bytes_transferred):
        """Record a successful ``UploadPartCopy`` request.

        The call is idempotent for a given part number: re-recording a
        part that is already on the checkpoint does not move the
        published byte count.
        """
        record = self._require_record(transfer_id)
        with record.lock:
            if record.multipart is None:
                record.multipart = MultipartCheckpoint(
                    upload_id=upload_id, parts=[], published_bytes=0
                )
            elif record.multipart.upload_id != upload_id:
                raise CopyCheckpointError(
                    'Part was uploaded against a different multipart upload '
                    f'({record.multipart.upload_id} != {upload_id}).'
                )
            part_number = part['PartNumber']
            if any(
                existing['PartNumber'] == part_number
                for existing in record.multipart.parts
            ):
                return record.multipart
            parts = sorted(
                record.multipart.parts + [dict(part)],
                key=lambda existing: existing['PartNumber'],
            )
            record.multipart = MultipartCheckpoint(
                upload_id=upload_id,
                parts=parts,
                published_bytes=(
                    record.multipart.published_bytes + bytes_transferred
                ),
            )
            return record.multipart

    def get_checkpoint(self, transfer_id):
        """Return an immutable snapshot of the multipart checkpoint."""
        record = self._require_record(transfer_id)
        with record.lock:
            return record.multipart

    def replace_part(self, transfer_id, upload_id, part):
        """Overwrite a recorded part with a fresh upload's metadata.

        Used when a retry re-uploads a part that S3 no longer holds: the
        ETag is refreshed while the published byte count is left
        untouched because the bytes were already accounted for.
        """
        record = self._require_record(transfer_id)
        with record.lock:
            if record.multipart is None:
                raise CopyCheckpointError(
                    'Cannot replace a part before any part was recorded.'
                )
            if record.multipart.upload_id != upload_id:
                raise CopyCheckpointError(
                    'Part was uploaded against a different multipart upload '
                    f'({record.multipart.upload_id} != {upload_id}).'
                )
            part_number = part['PartNumber']
            parts = [
                dict(part)
                if existing['PartNumber'] == part_number
                else existing
                for existing in record.multipart.parts
            ]
            record.multipart = MultipartCheckpoint(
                upload_id=upload_id,
                parts=sorted(parts, key=lambda item: item['PartNumber']),
                published_bytes=record.multipart.published_bytes,
            )

    def verify_served_source_version(self, transfer_id, served_version_id):
        """Check a response's source version against the pinned snapshot.

        S3 reports the version it actually served through
        ``CopySourceVersionId``.  When both the snapshot and the response
        carry a version id, they must match; otherwise a different
        generation slipped into the batch.  A missing value on either side
        is ignored because ETag-based preconditions still protect the
        batch.
        """
        if not served_version_id:
            return
        record = self._require_record(transfer_id)
        pinned = record.source_snapshot.version_id
        if pinned and served_version_id != pinned:
            raise CopyCheckpointError(
                'The copy read source version '
                f'{served_version_id} but the batch was pinned to '
                f'{pinned}; refusing to mix object generations.'
            )

    def mark_retained(self, transfer_id):
        """Keep a record after failure so a retry can verify its outcome.

        The retained index holds at most one open checkpoint per
        destination key: a later ambiguous batch against the same key
        replaces the previous entry, since a retry can only finish one
        open upload for a given key.
        """
        record = self._require_record(transfer_id)
        with record.lock:
            record.retain_on_failure = True
        with self._lock:
            self._retained_index[(record.dest_bucket, record.dest_key)] = (
                transfer_id
            )

    def find_retained_copy(self, dest_bucket, dest_key):
        """Return an unclaimed retained record for a destination key."""
        with self._lock:
            transfer_id = self._retained_index.get((dest_bucket, dest_key))
            if transfer_id is None:
                return None
            record = self._records.get(transfer_id)
            if record is None or record.resume_claimed:
                return None
            record.resume_claimed = True
            return record

    def release_resume_claim(self, transfer_id):
        """Allow future retries to claim a record that stayed pending."""
        record = self.get_copy_record(transfer_id)
        if record is not None:
            with record.lock:
                record.resume_claimed = False

    def discard_copy_record(self, transfer_id):
        """Drop a copy's checkpoint without advancing any verification."""
        with self._lock:
            record = self._records.pop(transfer_id, None)
            if record is not None:
                self._retained_index.pop(
                    (record.dest_bucket, record.dest_key), None
                )

    def finalize_transfer(self, transfer_id):
        """Done callback: discard ordinary records, keep retained ones."""
        record = self.get_copy_record(transfer_id)
        if record is None:
            return
        if record.retain_on_failure:
            return
        self.discard_copy_record(transfer_id)

    def complete(self, transfer_id, etag, version_id, size):
        """Acknowledge the exact product of a copy batch.

        Only the object recorded here is treated as the batch's signed
        delivery; the record is removed so a later retry cannot claim it
        again.
        """
        record = self._require_record(transfer_id)
        with record.lock:
            record.published_object = PublishedObject(
                etag=etag, version_id=version_id, size=size
            )
        self.discard_copy_record(transfer_id)

    def _require_record(self, transfer_id):
        with self._lock:
            record = self._records.get(transfer_id)
        if record is None:
            raise CopyCheckpointError(
                f'No copy record found for transfer {transfer_id}.'
            )
        return record
