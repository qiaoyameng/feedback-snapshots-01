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
import hashlib
import logging
import math
from urllib.parse import parse_qsl

from botocore.exceptions import (
    ClientError,
    ConnectionError as BotocoreConnectionError,
)

from s3transfer.copystate import (
    CopyCheckpointError,
    LocalObjectService,
    SourceSnapshot,
)
from s3transfer.exceptions import (
    S3CopyFailedError,
    S3CopyVerificationPendingError,
)
from s3transfer.tasks import (
    CompleteMultipartUploadTask,
    CreateMultipartUploadTask,
    SubmissionTask,
    Task,
)
from s3transfer.utils import (
    ChunksizeAdjuster,
    calculate_range_parameter,
    get_callbacks,
    get_filtered_dict,
)

logger = logging.getLogger(__name__)

#: Transport failures where a copy request may have been applied by S3
#: even though the client never received the response.  They must be
#: reconciled rather than blindly retried.
AMBIGUOUS_COPY_ERRORS = (BotocoreConnectionError, OSError)

#: S3 error codes that indicate the destination object or multipart
#: upload does not exist.
_NOT_FOUND_CODES = ('404', 'NoSuchKey', 'NotFound', 'NoSuchUpload')

#: Extra args that are also valid (and required, e.g. for SSE-C) on a
#: HeadObject call against the destination object.
DESTINATION_HEAD_ARGS = [
    'RequestPayer',
    'ExpectedBucketOwner',
    'SSECustomerKey',
    'SSECustomerAlgorithm',
    'SSECustomerKeyMD5',
]


class CopySubmissionTask(SubmissionTask):
    """Task for submitting tasks to execute a copy"""

    EXTRA_ARGS_TO_HEAD_ARGS_MAPPING = {
        'CopySourceIfMatch': 'IfMatch',
        'CopySourceIfModifiedSince': 'IfModifiedSince',
        'CopySourceIfNoneMatch': 'IfNoneMatch',
        'CopySourceIfUnmodifiedSince': 'IfUnmodifiedSince',
        'CopySourceSSECustomerKey': 'SSECustomerKey',
        'CopySourceSSECustomerAlgorithm': 'SSECustomerAlgorithm',
        'CopySourceSSECustomerKeyMD5': 'SSECustomerKeyMD5',
        'RequestPayer': 'RequestPayer',
        'ExpectedBucketOwner': 'ExpectedBucketOwner',
    }

    UPLOAD_PART_COPY_ARGS = [
        'CopySourceIfMatch',
        'CopySourceIfModifiedSince',
        'CopySourceIfNoneMatch',
        'CopySourceIfUnmodifiedSince',
        'CopySourceSSECustomerKey',
        'CopySourceSSECustomerAlgorithm',
        'CopySourceSSECustomerKeyMD5',
        'SSECustomerKey',
        'SSECustomerAlgorithm',
        'SSECustomerKeyMD5',
        'RequestPayer',
        'ExpectedBucketOwner',
    ]

    CREATE_MULTIPART_ARGS_BLACKLIST = [
        'CopySourceIfMatch',
        'CopySourceIfModifiedSince',
        'CopySourceIfNoneMatch',
        'CopySourceIfUnmodifiedSince',
        'CopySourceSSECustomerKey',
        'CopySourceSSECustomerAlgorithm',
        'CopySourceSSECustomerKeyMD5',
        'MetadataDirective',
        'TaggingDirective',
        'AnnotationDirective',
        'Tagging',
    ]

    # Metadata fields to preserve for multipart copies.
    PRESERVED_METADATA_FIELDS = [
        'CacheControl',
        'ContentDisposition',
        'ContentEncoding',
        'ContentLanguage',
        'ContentType',
        'Expires',
        'Metadata',
    ]

    COMPLETE_MULTIPART_ARGS = [
        'SSECustomerKey',
        'SSECustomerAlgorithm',
        'SSECustomerKeyMD5',
        'RequestPayer',
        'ExpectedBucketOwner',
    ]

    GET_OBJECT_TAGGING_ARGS = ['RequestPayer', 'ExpectedBucketOwner']
    PUT_OBJECT_TAGGING_ARGS = [
        'RequestPayer',
        'ExpectedBucketOwner',
        'ChecksumAlgorithm',
    ]
    LIST_OBJECT_ANNOTATIONS_ARGS = ['RequestPayer', 'ExpectedBucketOwner']
    GET_OBJECT_ANNOTATION_ARGS = ['RequestPayer', 'ExpectedBucketOwner']
    PUT_OBJECT_ANNOTATION_ARGS = [
        'RequestPayer',
        'ExpectedBucketOwner',
        'ChecksumAlgorithm',
    ]

    def _submit(
        self,
        client,
        config,
        osutil,
        request_executor,
        transfer_future,
        local_object_service=None,
    ):
        """
        :param client: The client associated with the transfer manager

        :type config: s3transfer.manager.TransferConfig
        :param config: The transfer config associated with the transfer
            manager

        :type osutil: s3transfer.utils.OSUtil
        :param osutil: The os utility associated to the transfer manager

        :type request_executor: s3transfer.futures.BoundedExecutor
        :param request_executor: The request executor associated with the
            transfer manager

        :type transfer_future: s3transfer.futures.TransferFuture
        :param transfer_future: The transfer future associated with the
            transfer request that tasks are being submitted for

        :type local_object_service: s3transfer.copystate.LocalObjectService
        :param local_object_service: Local bookkeeping shared across the
            transfer manager's copies. When not provided, a per-submission
            service is created.
        """
        preserved_metadata = {}
        call_args = transfer_future.meta.call_args
        source_version_id = None
        head_version_id = None
        if isinstance(call_args.copy_source, dict):
            source_version_id = call_args.copy_source.get('VersionId')
        if (
            transfer_future.meta.size is None
            or transfer_future.meta.etag is None
        ):
            # If a size was not provided figure out the size for the
            # user. Note that we will only use the client provided to
            # the TransferManager. If the object is outside of the region
            # of the client, they may have to provide the file size themselves
            # with a completely new client.
            head_object_request = (
                self._get_head_object_request_from_copy_source(
                    call_args.copy_source
                )
            )
            extra_args = call_args.extra_args

            # Map any values that may be used in the head object that is
            # used in the copy object
            for param, value in extra_args.items():
                if param in self.EXTRA_ARGS_TO_HEAD_ARGS_MAPPING:
                    head_object_request[
                        self.EXTRA_ARGS_TO_HEAD_ARGS_MAPPING[param]
                    ] = value

            response = call_args.source_client.head_object(
                **head_object_request
            )
            transfer_future.meta.provide_transfer_size(
                response['ContentLength']
            )
            # Provide an etag to ensure a stored object is not modified
            # during a multipart copy.
            transfer_future.meta.provide_object_etag(response.get('ETag'))
            head_version_id = response.get('VersionId')
            preserved_metadata = self._extract_preserved_metadata(response)

        # Pin every data request to the exact source generation observed
        # at HeadObject time via CopySourceIfMatch (applied below for the
        # single request and on every part for multipart copies) so an
        # equal-length replacement can never be mixed into a batch that
        # was started against the old contents.  The observed version id
        # is recorded for read-back verification but is not injected into
        # the copy source unless the caller supplied one explicitly.
        effective_copy_source = call_args.copy_source
        if isinstance(effective_copy_source, dict):
            source_bucket = effective_copy_source['Bucket']
            source_key = effective_copy_source['Key']
        else:
            source_bucket = None
            source_key = None
        source_snapshot = SourceSnapshot(
            bucket=source_bucket,
            key=source_key,
            version_id=source_version_id or head_version_id,
            etag=transfer_future.meta.etag,
            size=transfer_future.meta.size,
        )
        local_service = local_object_service or self._get_local_service(
            client
        )

        is_multipart = (
            transfer_future.meta.size >= config.multipart_threshold
        )
        part_size = None
        if is_multipart:
            part_size = ChunksizeAdjuster().adjust_chunksize(
                config.multipart_chunksize, transfer_future.meta.size
            )

        # A previous batch against the same destination may have lost its
        # completion response and left a checkpoint.  Finish that batch
        # exactly instead of starting a competing copy.
        retained = local_service.find_retained_copy(
            call_args.bucket, call_args.key
        )
        if retained is not None:
            retained_transfer_id = local_service.get_transfer_id(retained)
            if retained.source_snapshot != source_snapshot:
                # A different batch's work is still pending on this key.
                # Its checkpoint must not be advanced or adopted, so leave
                # it in place and run this batch independently.
                local_service.release_resume_claim(retained_transfer_id)
            else:
                try:
                    resumed = self._resume_retained_copy(
                        client=client,
                        effective_copy_source=effective_copy_source,
                        source_snapshot=source_snapshot,
                        local_service=local_service,
                        retained=retained,
                        part_size=part_size,
                    )
                except BaseException:
                    # The outcome remains unverified: let another retry
                    # claim the record while keeping its checkpoint.
                    local_service.release_resume_claim(
                        retained_transfer_id
                    )
                    raise
                if resumed:
                    # The retained batch was finished entirely from its
                    # checkpoint, so no regular final task will run;
                    # announce the transfer's success ourselves.
                    self._transfer_coordinator.set_result(None)
                    self._transfer_coordinator.announce_done()
                    return
                # The retained upload is gone and nothing was published
                # under its identity: its checkpoint can no longer be
                # verified, so drop it before running this batch fresh.
                local_service.discard_copy_record(retained_transfer_id)

        local_service.create_copy_record(
            transfer_future.meta.transfer_id,
            source_snapshot,
            is_multipart=is_multipart,
            dest_bucket=call_args.bucket,
            dest_key=call_args.key,
            call_args=call_args,
            part_size=part_size,
        )
        # Ordinary records are cleaned up when the transfer ends;
        # retained records survive so a retry can verify them.
        self._transfer_coordinator.add_done_callback(
            local_service.finalize_transfer,
            transfer_future.meta.transfer_id,
        )
        try:
            # If it is greater than threshold do a multipart copy,
            # otherwise do a regular copy object.
            if transfer_future.meta.size < config.multipart_threshold:
                self._submit_copy_request(
                    client,
                    config,
                    osutil,
                    request_executor,
                    transfer_future,
                    effective_copy_source,
                    source_snapshot,
                    local_service,
                )
            else:
                self._submit_multipart_request(
                    client,
                    config,
                    osutil,
                    request_executor,
                    transfer_future,
                    preserved_metadata,
                    source_version_id=source_version_id,
                    effective_copy_source=effective_copy_source,
                    source_snapshot=source_snapshot,
                    local_service=local_service,
                    part_size=part_size,
                )
        except BaseException:
            local_service.discard_copy_record(
                transfer_future.meta.transfer_id
            )
            raise

    def _resume_retained_copy(
        self,
        client,
        effective_copy_source,
        source_snapshot,
        local_service,
        retained,
        part_size,
    ):
        """Finish a retained batch from its checkpoint.

        Returns ``True`` when the retained batch was claimed or completed,
        and ``False`` when the retained work is gone and the caller should
        run a fresh copy instead.
        """
        record = retained
        if record.source_snapshot != source_snapshot:
            # Same destination, different source generation: this is a
            # new batch, not a retry of the retained one.
            return False

        call_args = record.call_args
        transfer_id = local_service.get_transfer_id(record)
        caller_source_version_id = (
            call_args.copy_source.get('VersionId')
            if isinstance(call_args.copy_source, dict)
            else None
        )

        if not record.is_multipart:
            return self._resume_single_copy(
                client=client,
                call_args=call_args,
                source_snapshot=source_snapshot,
                local_service=local_service,
                transfer_id=transfer_id,
            )

        checkpoint = record.multipart
        if checkpoint is None:
            # No part request was ever recorded, so nothing about this
            # upload can be verified from the checkpoint; start fresh.
            return False
        remote_parts = self._list_retained_parts(
            client, call_args, checkpoint.upload_id
        )
        if remote_parts is not None:
            self._upload_missing_parts(
                client=client,
                call_args=call_args,
                effective_copy_source=effective_copy_source,
                source_snapshot=source_snapshot,
                local_service=local_service,
                record=record,
                transfer_id=transfer_id,
                upload_id=checkpoint.upload_id,
                part_size=part_size or record.part_size,
                remote_parts=remote_parts,
            )
            complete_extra_args = self._extra_complete_multipart_args(
                call_args.extra_args
            )
            # Reusing the task gives us the ambiguous-response
            # reconciliation and tag/annotation handling for free, and
            # only parts S3 was missing were re-uploaded.
            complete_task = CopyCompleteMultipartUploadTask(
                transfer_coordinator=self._transfer_coordinator
            )
            complete_task._main(
                client=client,
                bucket=call_args.bucket,
                key=call_args.key,
                upload_id=checkpoint.upload_id,
                parts=record.multipart.parts,
                extra_args=complete_extra_args,
                call_args=call_args,
                source_version_id=caller_source_version_id,
                transfer_id=transfer_id,
                source_snapshot=source_snapshot,
                local_service=local_service,
            )
            return True

        # The upload id no longer exists: it either completed or was
        # aborted.  An exact destination match is claimed; a missing
        # object triggers a fresh copy; anything else stays pending.
        complete_extra_args = self._extra_complete_multipart_args(
            call_args.extra_args
        )
        current = CopyCompleteMultipartUploadTask._head_destination(
            client, call_args.bucket, call_args.key, complete_extra_args
        )
        expected_etag = (
            CopyCompleteMultipartUploadTask._compute_multipart_etag(
                checkpoint.parts
            )
        )
        if current is None:
            return False
        if (
            current.get('ETag') == expected_etag
            and current.get('ContentLength') == source_snapshot.size
        ):
            dest_etag = current['ETag']
            dest_version_id = current.get('VersionId')
            self._apply_destination_extras(
                client,
                call_args,
                caller_source_version_id,
                dest_version_id,
                dest_etag,
            )
            local_service.complete(
                transfer_id,
                etag=dest_etag,
                version_id=dest_version_id,
                size=source_snapshot.size,
            )
            return True

        local_service.mark_retained(transfer_id)
        raise S3CopyVerificationPendingError(
            f'Multipart upload {checkpoint.upload_id} for '
            f's3://{call_args.bucket}/{call_args.key} no longer exists and '
            'the current destination object is not the exact product of '
            'the retained copy. No checkpoint was advanced.'
        )

    def _resume_single_copy(
        self,
        client,
        call_args,
        source_snapshot,
        local_service,
        transfer_id,
    ):
        current = CopyObjectTask._head_destination(
            client, call_args.bucket, call_args.key, call_args.extra_args
        )
        if current is None:
            return False
        if (
            current.get('ETag') == source_snapshot.etag
            and current.get('ContentLength') == source_snapshot.size
        ):
            local_service.complete(
                transfer_id,
                etag=current['ETag'],
                version_id=current.get('VersionId'),
                size=source_snapshot.size,
            )
            return True
        local_service.mark_retained(transfer_id)
        raise S3CopyVerificationPendingError(
            f'The single-object copy to s3://{call_args.bucket}/'
            f'{call_args.key} may have completed with a lost response, but '
            'the current destination object cannot be proven to be its '
            'exact product. No checkpoint was advanced.'
        )

    def _list_retained_parts(self, client, call_args, upload_id):
        """Return the parts S3 holds for a retained upload, or ``None``."""
        parts = []
        marker = 0
        base_kwargs = get_filtered_dict(
            call_args.extra_args, self.COMPLETE_MULTIPART_ARGS
        )
        while True:
            try:
                response = client.list_parts(
                    Bucket=call_args.bucket,
                    Key=call_args.key,
                    UploadId=upload_id,
                    MaxParts=1000,
                    PartNumberMarker=marker,
                    **base_kwargs,
                )
            except ClientError as e:
                code = e.response.get('Error', {}).get('Code')
                if code in _NOT_FOUND_CODES:
                    return None
                raise
            parts.extend(response.get('Parts', []))
            if not response.get('IsTruncated'):
                return parts
            marker = response['PartNumberMarker']

    def _upload_missing_parts(
        self,
        client,
        call_args,
        effective_copy_source,
        source_snapshot,
        local_service,
        record,
        transfer_id,
        upload_id,
        part_size,
        remote_parts,
    ):
        # Only parts the service does not already hold are re-requested;
        # everything already signed stays untouched.
        remote_by_number = {
            part['PartNumber']: part['ETag'] for part in remote_parts
        }
        total_parts = len(record.multipart.parts)
        missing_numbers = [
            part['PartNumber']
            for part in record.multipart.parts
            if remote_by_number.get(part['PartNumber']) != part['ETag']
        ]
        for part_number in missing_numbers:
            extra_part_args = self._extra_upload_part_args(
                call_args.extra_args
            )
            extra_part_args['CopySourceRange'] = calculate_range_parameter(
                part_size,
                part_number - 1,
                total_parts,
                source_snapshot.size,
            )
            if source_snapshot.etag is not None:
                extra_part_args['CopySourceIfMatch'] = source_snapshot.etag
            response = client.upload_part_copy(
                CopySource=effective_copy_source,
                Bucket=call_args.bucket,
                Key=call_args.key,
                UploadId=upload_id,
                PartNumber=part_number,
                **extra_part_args,
            )
            try:
                local_service.verify_served_source_version(
                    transfer_id, response.get('CopySourceVersionId')
                )
            except CopyCheckpointError as e:
                raise S3CopyFailedError(str(e))
            etag = response['CopyPartResult']['ETag']
            part_metadata = {'ETag': etag, 'PartNumber': part_number}
            checksum_algorithm = call_args.extra_args.get(
                'ChecksumAlgorithm'
            )
            if checksum_algorithm:
                checksum_member = (
                    f'Checksum{checksum_algorithm.upper()}'
                )
                if checksum_member in response['CopyPartResult']:
                    part_metadata[checksum_member] = response[
                        'CopyPartResult'
                    ][checksum_member]
            # Refresh the ETag without moving the published byte count:
            # these bytes were already accounted for by the original
            # attempt, only the missing part had to be re-uploaded.
            local_service.replace_part(
                transfer_id, upload_id, part_metadata
            )

    def _apply_destination_extras(
        self, client, call_args, source_version_id, dest_version_id, dest_etag
    ):
        helper = CopyCompleteMultipartUploadTask(
            transfer_coordinator=self._transfer_coordinator
        )
        helper._apply_tags(
            client, call_args, source_version_id, dest_version_id
        )
        helper._apply_annotations(
            client,
            call_args,
            source_version_id,
            dest_version_id,
            dest_etag,
        )

    @staticmethod
    def _get_local_service(client):
        service = getattr(client, '_s3transfer_local_object_service', None)
        if service is None:
            service = LocalObjectService()
            try:
                client._s3transfer_local_object_service = service
            except AttributeError:
                # Some botocore wrappers do not allow arbitrary
                # attributes; fall back to a per-submission service.
                pass
        return service

    def _submit_copy_request(
        self,
        client,
        config,
        osutil,
        request_executor,
        transfer_future,
        effective_copy_source,
        source_snapshot,
        local_service,
    ):
        call_args = transfer_future.meta.call_args

        # Get the needed progress callbacks for the task
        progress_callbacks = get_callbacks(transfer_future, 'progress')

        # Pin the single request to the exact source generation that was
        # observed, mirroring the IfMatch protection multipart copies get
        # on every part.  A caller-supplied precondition is not overridden.
        extra_args = dict(call_args.extra_args)
        if source_snapshot.etag and 'CopySourceIfMatch' not in extra_args:
            extra_args['CopySourceIfMatch'] = source_snapshot.etag

        # Submit the request of a single copy.
        self._transfer_coordinator.submit(
            request_executor,
            CopyObjectTask(
                transfer_coordinator=self._transfer_coordinator,
                main_kwargs={
                    'client': client,
                    'copy_source': effective_copy_source,
                    'bucket': call_args.bucket,
                    'key': call_args.key,
                    'extra_args': extra_args,
                    'callbacks': progress_callbacks,
                    'size': transfer_future.meta.size,
                    'transfer_id': transfer_future.meta.transfer_id,
                    'source_snapshot': source_snapshot,
                    'local_service': local_service,
                },
                is_final=True,
            ),
        )

    def _submit_multipart_request(
        self,
        client,
        config,
        osutil,
        request_executor,
        transfer_future,
        preserved_metadata=None,
        source_version_id=None,
        effective_copy_source=None,
        source_snapshot=None,
        local_service=None,
        part_size=None,
    ):
        call_args = transfer_future.meta.call_args
        if effective_copy_source is None:
            effective_copy_source = call_args.copy_source
        merged_extra_args = self._apply_preserved_metadata(
            call_args.extra_args, preserved_metadata or {}
        )

        # Submit the request to create a multipart upload and make sure it
        # does not include any of the arguments used for copy part.
        create_multipart_extra_args = {}
        for param, val in merged_extra_args.items():
            if param not in self.CREATE_MULTIPART_ARGS_BLACKLIST:
                create_multipart_extra_args[param] = val

        create_multipart_future = self._transfer_coordinator.submit(
            request_executor,
            CopyCreateMultipartUploadTask(
                transfer_coordinator=self._transfer_coordinator,
                main_kwargs={
                    'client': client,
                    'bucket': call_args.bucket,
                    'key': call_args.key,
                    'extra_args': create_multipart_extra_args,
                    'transfer_id': transfer_future.meta.transfer_id,
                    'local_service': local_service,
                },
            ),
        )

        # Determine how many parts are needed based on filesize and
        # desired chunksize.
        if part_size is None:
            part_size = config.multipart_chunksize
            adjuster = ChunksizeAdjuster()
            part_size = adjuster.adjust_chunksize(
                part_size, transfer_future.meta.size
            )
        num_parts = int(
            math.ceil(transfer_future.meta.size / float(part_size))
        )

        # Submit requests to upload the parts of the file.
        part_futures = []
        progress_callbacks = get_callbacks(transfer_future, 'progress')

        for part_number in range(1, num_parts + 1):
            extra_part_args = self._extra_upload_part_args(
                call_args.extra_args
            )
            # The part number for upload part starts at 1 while the
            # range parameter starts at zero, so just subtract 1 off of
            # the part number
            extra_part_args['CopySourceRange'] = calculate_range_parameter(
                part_size,
                part_number - 1,
                num_parts,
                transfer_future.meta.size,
            )
            if transfer_future.meta.etag is not None:
                extra_part_args['CopySourceIfMatch'] = (
                    transfer_future.meta.etag
                )
            # Get the size of the part copy as well for the progress
            # callbacks.
            size = self._get_transfer_size(
                part_size,
                part_number - 1,
                num_parts,
                transfer_future.meta.size,
            )
            # Get the checksum algorithm of the multipart request.
            checksum_algorithm = call_args.extra_args.get("ChecksumAlgorithm")
            part_futures.append(
                self._transfer_coordinator.submit(
                    request_executor,
                    CopyPartTask(
                        transfer_coordinator=self._transfer_coordinator,
                        main_kwargs={
                            'client': client,
                            'copy_source': effective_copy_source,
                            'bucket': call_args.bucket,
                            'key': call_args.key,
                            'part_number': part_number,
                            'extra_args': extra_part_args,
                            'callbacks': progress_callbacks,
                            'size': size,
                            'checksum_algorithm': checksum_algorithm,
                            'transfer_id': (
                                transfer_future.meta.transfer_id
                            ),
                            'local_service': local_service,
                        },
                        pending_main_kwargs={
                            'upload_id': create_multipart_future
                        },
                    ),
                )
            )

        complete_multipart_extra_args = self._extra_complete_multipart_args(
            call_args.extra_args
        )

        # Submit the request to complete the multipart upload.
        self._transfer_coordinator.submit(
            request_executor,
            CopyCompleteMultipartUploadTask(
                transfer_coordinator=self._transfer_coordinator,
                main_kwargs={
                    'client': client,
                    'bucket': call_args.bucket,
                    'key': call_args.key,
                    'extra_args': complete_multipart_extra_args,
                    'call_args': call_args,
                    'source_version_id': source_version_id,
                    'transfer_id': transfer_future.meta.transfer_id,
                    'source_snapshot': source_snapshot,
                    'local_service': local_service,
                },
                pending_main_kwargs={
                    'upload_id': create_multipart_future,
                    'parts': part_futures,
                },
                is_final=True,
            ),
        )

    def _extract_preserved_metadata(self, head_object_response):
        preserved = {}
        for field in self.PRESERVED_METADATA_FIELDS:
            if field in head_object_response:
                preserved[field] = head_object_response[field]
        return preserved

    def _apply_preserved_metadata(self, extra_args, preserved_metadata):
        # MPU has no native MetadataDirective, handle metadata manually.  REPLACE
        # means we copy whatever the user provided, anything else means we drop
        # what the user supplied
        if extra_args.get('MetadataDirective') == 'REPLACE':
            return extra_args
        result = {
            k: v
            for k, v in extra_args.items()
            if k not in self.PRESERVED_METADATA_FIELDS
        }
        result.update(preserved_metadata)
        return result

    def _get_head_object_request_from_copy_source(self, copy_source):
        if isinstance(copy_source, dict):
            return copy.copy(copy_source)
        else:
            raise TypeError(
                'Expecting dictionary formatted: '
                '{"Bucket": bucket_name, "Key": key} '
                f'but got {copy_source} or type {type(copy_source)}.'
            )

    def _extra_upload_part_args(self, extra_args):
        # Only the args in COPY_PART_ARGS actually need to be passed
        # onto the upload_part_copy calls.
        return get_filtered_dict(extra_args, self.UPLOAD_PART_COPY_ARGS)

    def _extra_complete_multipart_args(self, extra_args):
        return get_filtered_dict(extra_args, self.COMPLETE_MULTIPART_ARGS)

    def _get_transfer_size(
        self, part_size, part_index, num_parts, total_transfer_size
    ):
        if part_index == num_parts - 1:
            # The last part may be different in size then the rest of the
            # parts.
            return total_transfer_size - (part_index * part_size)
        return part_size


class CopyCreateMultipartUploadTask(CreateMultipartUploadTask):
    """CreateMultipartUpload with a verification-aware abort cleanup.

    The upload is aborted on an ordinary failure so no orphaned parts are
    left behind.  When the copy's completion outcome is retained for
    verification instead, the upload is left untouched so a later check
    can still recognize or finish it.
    """

    def _main(
        self, client, bucket, key, extra_args, transfer_id, local_service
    ):
        response = client.create_multipart_upload(
            Bucket=bucket, Key=key, **extra_args
        )
        upload_id = response['UploadId']

        def abort_if_not_retained():
            record = local_service.get_copy_record(transfer_id)
            if record is not None and record.retain_on_failure:
                logger.debug(
                    'Keeping multipart upload %s for later verification.',
                    upload_id,
                )
                return
            client.abort_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id
            )

        self._transfer_coordinator.add_failure_cleanup(abort_if_not_retained)
        return upload_id


class CopyCompleteMultipartUploadTask(CompleteMultipartUploadTask):
    """CompleteMultipartUpload variant that also applies tags and annotations.

    After the destination object is finalized, copies/applies tags and
    annotations inline. Errors during apply propagate as task failures.

    A transport failure on the completion request is ambiguous: S3 may
    have published the object even though the response was lost.  Instead
    of re-uploading the parts, the checkpoint's part ETags are used to
    compute the exact multipart ETag the batch would have produced and
    the current destination object is read back.  Only an exact match is
    claimed as this batch's delivery; anything else leaves the checkpoint
    in place and raises :class:`S3CopyVerificationPendingError`.
    """

    def _main(
        self,
        client,
        bucket,
        key,
        upload_id,
        parts,
        extra_args,
        call_args,
        source_version_id,
        transfer_id,
        source_snapshot,
        local_service,
    ):
        try:
            response = client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={'Parts': parts},
                **extra_args,
            )
        except AMBIGUOUS_COPY_ERRORS as e:
            self._reconcile_ambiguous_completion(
                client=client,
                bucket=bucket,
                key=key,
                parts=parts,
                extra_args=extra_args,
                call_args=call_args,
                source_version_id=source_version_id,
                transfer_id=transfer_id,
                source_snapshot=source_snapshot,
                local_service=local_service,
                error=e,
            )
            return

        dest_etag = response.get('ETag')
        dest_version_id = response.get('VersionId')
        self._apply_tags(client, call_args, source_version_id, dest_version_id)
        self._apply_annotations(
            client, call_args, source_version_id, dest_version_id, dest_etag
        )
        # Only drop the checkpoint once the object and all of its
        # post-copy work have been acknowledged.
        local_service.complete(
            transfer_id,
            etag=dest_etag,
            version_id=dest_version_id,
            size=source_snapshot.size,
        )

    def _reconcile_ambiguous_completion(
        self,
        client,
        bucket,
        key,
        parts,
        extra_args,
        call_args,
        source_version_id,
        transfer_id,
        source_snapshot,
        local_service,
        error,
    ):
        checkpoint = local_service.get_checkpoint(transfer_id)
        expected_etag = self._compute_multipart_etag(parts)
        current = self._head_destination(client, bucket, key, extra_args)
        if (
            checkpoint is not None
            and checkpoint.published_bytes == source_snapshot.size
            and current is not None
            and current.get('ETag') == expected_etag
            and current.get('ContentLength') == source_snapshot.size
        ):
            # The exact object this batch would have published is already
            # at the destination; claim it instead of re-uploading.
            dest_etag = current['ETag']
            dest_version_id = current.get('VersionId')
            logger.info(
                'Recovered multipart copy s3://%s/%s with ETag %s after a '
                'lost completion response.',
                bucket,
                key,
                dest_etag,
            )
            self._apply_tags(
                client, call_args, source_version_id, dest_version_id
            )
            self._apply_annotations(
                client,
                call_args,
                source_version_id,
                dest_version_id,
                dest_etag,
            )
            local_service.complete(
                transfer_id,
                etag=dest_etag,
                version_id=dest_version_id,
                size=source_snapshot.size,
            )
            return

        # The current object is not provably this batch's product: keep
        # the checkpoint, do not complete (or re-upload) anything, and
        # leave the outcome pending for a later verification.
        local_service.mark_retained(transfer_id)
        raise S3CopyVerificationPendingError(
            f'Completion of multipart copy for s3://{bucket}/{key} '
            f'(upload id '
            f'{checkpoint.upload_id if checkpoint else "unknown"}) could '
            f'not be confirmed after a transport error: {error}. The '
            'destination does not contain the exact object written by '
            'this copy, so no checkpoint was advanced. Retry the copy to '
            'verify the outcome.'
        )

    @staticmethod
    def _compute_multipart_etag(parts):
        digest = hashlib.md5()
        for part in parts:
            # S3 part ETags are quoted hex MD5 digests; the multipart
            # ETag is the MD5 over the concatenated *binary* digests.
            digest.update(bytes.fromhex(part['ETag'].strip('"')))
        return f'"{digest.hexdigest()}-{len(parts)}"'

    @staticmethod
    def _head_destination(client, bucket, key, extra_args, version_id=None):
        kwargs = {
            'Bucket': bucket,
            'Key': key,
            **get_filtered_dict(extra_args, DESTINATION_HEAD_ARGS),
        }
        if version_id:
            kwargs['VersionId'] = version_id
        try:
            return client.head_object(**kwargs)
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code')
            if error_code in _NOT_FOUND_CODES:
                return None
            raise

    def _apply_tags(
        self, client, call_args, source_version_id, dest_version_id
    ):
        extra_args = call_args.extra_args
        directive = extra_args.get('TaggingDirective')
        if directive not in ('COPY', 'REPLACE'):
            return
        if directive == 'COPY':
            src_kwargs = {
                'Bucket': call_args.copy_source['Bucket'],
                'Key': call_args.copy_source['Key'],
                **get_filtered_dict(
                    extra_args, CopySubmissionTask.GET_OBJECT_TAGGING_ARGS
                ),
            }
            if source_version_id:
                src_kwargs['VersionId'] = source_version_id
            tag_set = call_args.source_client.get_object_tagging(
                **src_kwargs
            ).get('TagSet', [])
        else:  # REPLACE
            tag_set = [
                {'Key': k, 'Value': v}
                for k, v in parse_qsl(
                    extra_args.get('Tagging', ''),
                    keep_blank_values=True,
                )
            ]
        if not tag_set:
            return
        put_kwargs = {
            'Bucket': call_args.bucket,
            'Key': call_args.key,
            'Tagging': {'TagSet': tag_set},
            **get_filtered_dict(
                extra_args, CopySubmissionTask.PUT_OBJECT_TAGGING_ARGS
            ),
        }
        if dest_version_id:
            put_kwargs['VersionId'] = dest_version_id
        client.put_object_tagging(**put_kwargs)

    def _apply_annotations(
        self,
        client,
        call_args,
        source_version_id,
        dest_version_id,
        dest_etag,
    ):
        # We copy annotations only if COPY is explicitly set by the user.
        extra_args = call_args.extra_args
        if extra_args.get('AnnotationDirective') != 'COPY':
            return
        src_base = {
            'Bucket': call_args.copy_source['Bucket'],
            'Key': call_args.copy_source['Key'],
        }
        if source_version_id:
            src_base['VersionId'] = source_version_id
        list_kwargs = {
            **src_base,
            **get_filtered_dict(
                extra_args, CopySubmissionTask.LIST_OBJECT_ANNOTATIONS_ARGS
            ),
        }
        get_kwargs_base = {
            **src_base,
            **get_filtered_dict(
                extra_args, CopySubmissionTask.GET_OBJECT_ANNOTATION_ARGS
            ),
        }
        put_passthrough = get_filtered_dict(
            extra_args, CopySubmissionTask.PUT_OBJECT_ANNOTATION_ARGS
        )
        list_response = call_args.source_client.list_object_annotations(
            **list_kwargs
        )
        succeeded = []
        failed = {}
        for annotation in list_response.get('Annotations', []):
            name = annotation['AnnotationName']
            payload_response = call_args.source_client.get_object_annotation(
                **get_kwargs_base,
                AnnotationName=name,
            )
            put_kwargs = {
                'Bucket': call_args.bucket,
                'Key': call_args.key,
                'AnnotationName': name,
                'AnnotationPayload': payload_response[
                    'AnnotationPayload'
                ].read(),
                **put_passthrough,
            }
            if dest_version_id:
                put_kwargs['VersionId'] = dest_version_id
            if dest_etag:
                put_kwargs['ObjectIfMatch'] = dest_etag
            try:
                client.put_object_annotation(**put_kwargs)
                succeeded.append(name)
            except Exception as e:
                failed[name] = e
        if failed:
            raise S3CopyFailedError(
                f'Failed to copy annotations to '
                f's3://{call_args.bucket}/{call_args.key}. '
                f'Succeeded: {succeeded}. '
                f'Failed: {list(failed.keys())}. '
                f'Errors: {failed}'
            )


class CopyObjectTask(Task):
    """Task to do a nonmultipart copy"""

    def _main(
        self,
        client,
        copy_source,
        bucket,
        key,
        extra_args,
        callbacks,
        size,
        transfer_id=None,
        source_snapshot=None,
        local_service=None,
    ):
        """
        :param client: The client to use when calling PutObject
        :param copy_source: The CopySource parameter to use
        :param bucket: The name of the bucket to copy to
        :param key: The name of the key to copy to
        :param extra_args: A dictionary of any extra arguments that may be
            used in the upload.
        :param callbacks: List of callbacks to call after copy
        :param size: The size of the transfer. This value is passed into
            the callbacks

        """
        try:
            response = client.copy_object(
                CopySource=copy_source, Bucket=bucket, Key=key, **extra_args
            )
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code')
            if error_code == 'PreconditionFailed' and isinstance(
                copy_source, dict
            ):
                raise S3CopyFailedError(
                    f'Contents of stored object "{copy_source["Key"]}" '
                    f'in bucket "{copy_source["Bucket"]}" did not match '
                    'expected ETag.'
                )
            raise
        except AMBIGUOUS_COPY_ERRORS as e:
            self._reconcile_ambiguous_copy(
                client=client,
                bucket=bucket,
                key=key,
                extra_args=extra_args,
                size=size,
                transfer_id=transfer_id,
                source_snapshot=source_snapshot,
                local_service=local_service,
                error=e,
            )
            for callback in callbacks:
                callback(bytes_transferred=size)
            return

        if local_service is not None:
            try:
                local_service.verify_served_source_version(
                    transfer_id, response.get('CopySourceVersionId')
                )
            except CopyCheckpointError as e:
                raise S3CopyFailedError(str(e))
            result = response.get('CopyObjectResult', {})
            local_service.complete(
                transfer_id,
                etag=result.get('ETag'),
                version_id=response.get('VersionId'),
                size=size,
            )
        for callback in callbacks:
            callback(bytes_transferred=size)

    def _reconcile_ambiguous_copy(
        self,
        client,
        bucket,
        key,
        extra_args,
        size,
        transfer_id,
        source_snapshot,
        local_service,
        error,
    ):
        current = self._head_destination(client, bucket, key, extra_args)
        if (
            local_service is not None
            and source_snapshot is not None
            and current is not None
            and current.get('ETag') == source_snapshot.etag
            and current.get('ContentLength') == size
        ):
            # The copy almost certainly applied and produced an object
            # identical to the pinned source generation; claim it.
            local_service.complete(
                transfer_id,
                etag=current['ETag'],
                version_id=current.get('VersionId'),
                size=size,
            )
            return

        if local_service is not None:
            local_service.mark_retained(transfer_id)
        raise S3CopyVerificationPendingError(
            f'The copy to s3://{bucket}/{key} could not be confirmed after '
            f'a transport error: {error}. The current destination object '
            'is not provably the exact product of this copy, so no '
            'checkpoint was advanced. Retry the copy to verify the outcome.'
        )

    @staticmethod
    def _head_destination(client, bucket, key, extra_args):
        kwargs = {
            'Bucket': bucket,
            'Key': key,
            **get_filtered_dict(extra_args, DESTINATION_HEAD_ARGS),
        }
        try:
            return client.head_object(**kwargs)
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code')
            if error_code in _NOT_FOUND_CODES:
                return None
            raise


class CopyPartTask(Task):
    """Task to upload a part in a multipart copy"""

    def _main(
        self,
        client,
        copy_source,
        bucket,
        key,
        upload_id,
        part_number,
        extra_args,
        callbacks,
        size,
        checksum_algorithm=None,
        transfer_id=None,
        local_service=None,
    ):
        """
        :param client: The client to use when calling PutObject
        :param copy_source: The CopySource parameter to use
        :param bucket: The name of the bucket to upload to
        :param key: The name of the key to upload to
        :param upload_id: The id of the upload
        :param part_number: The number representing the part of the multipart
            upload
        :param extra_args: A dictionary of any extra arguments that may be
            used in the upload.
        :param callbacks: List of callbacks to call after copy part
        :param size: The size of the transfer. This value is passed into
            the callbacks
        :param checksum_algorithm: The algorithm that was used to create the multipart
            upload

        :rtype: dict
        :returns: A dictionary representing a part::

            {'Etag': etag_value, 'PartNumber': part_number}

            This value can be appended to a list to be used to complete
            the multipart upload. If a checksum is in the response,
            it will also be included.
        """
        try:
            response = client.upload_part_copy(
                CopySource=copy_source,
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_number,
                **extra_args,
            )
        except ClientError as e:
            error_code = e.response.get('Error', {}).get('Code')
            src_key = copy_source['Key']
            src_bucket = copy_source['Bucket']
            if error_code == "PreconditionFailed":
                raise S3CopyFailedError(
                    f'Contents of stored object "{src_key}" '
                    f'in bucket "{src_bucket}" did not match '
                    'expected ETag.'
                )
            else:
                raise
        for callback in callbacks:
            callback(bytes_transferred=size)
        etag = response['CopyPartResult']['ETag']
        part_metadata = {'ETag': etag, 'PartNumber': part_number}
        if checksum_algorithm:
            checksum_member = f'Checksum{checksum_algorithm.upper()}'
            if checksum_member in response['CopyPartResult']:
                part_metadata[checksum_member] = response['CopyPartResult'][
                    checksum_member
                ]
        if local_service is not None:
            try:
                local_service.verify_served_source_version(
                    transfer_id, response.get('CopySourceVersionId')
                )
            except CopyCheckpointError as e:
                raise S3CopyFailedError(str(e))
            local_service.record_part(
                transfer_id, upload_id, part_metadata, size
            )
        return part_metadata
