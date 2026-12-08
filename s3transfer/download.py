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
import heapq
import logging
import threading

from botocore.exceptions import ClientError

from s3transfer.compat import seekable
from s3transfer.exceptions import (
    RetriesExceededError,
    S3DownloadFailedError,
    S3ValidationError,
)
from s3transfer.futures import IN_MEMORY_DOWNLOAD_TAG
from s3transfer.tasks import SubmissionTask, Task
from s3transfer.utils import (
    S3_RETRYABLE_DOWNLOAD_ERRORS,
    CountCallbackInvoker,
    DeferredOpenFile,
    FunctionContainer,
    StreamReaderProgress,
    calculate_num_parts,
    calculate_range_parameter,
    get_callbacks,
    invoke_progress_callbacks,
)

logger = logging.getLogger(__name__)


def _normalize_etag(etag):
    if etag is None:
        return None
    return etag.strip().strip('"')


def _etags_match(expected, actual):
    return _normalize_etag(expected) == _normalize_etag(actual)


def _parse_content_range(content_range, requested_range=None):
    """Parse an S3 ``Content-Range`` header into (start, end, total)."""
    context = (
        f" for requested range `{requested_range}`"
        if requested_range is not None
        else ""
    )
    try:
        # Unparsed `ContentRange` looks like `bytes 0-8388607/39542919`.
        units, range_and_total = content_range.split(' ', 1)
        if units != 'bytes':
            raise ValueError('unsupported range units')
        range_part, total_part = range_and_total.split('/', 1)
        start_part, end_part = range_part.split('-', 1)
        return (
            int(start_part),
            int(end_part),
            int(total_part),
        )
    except (AttributeError, TypeError, ValueError) as e:
        raise S3ValidationError(
            f"Unable to parse Content-Range `{content_range}`{context}: {e}"
        ) from e


def _parse_requested_range(requested_range, total_size):
    """Parse a ``Range`` header into an inclusive (start, end) tuple."""
    if not requested_range.startswith('bytes='):
        raise S3ValidationError(
            f"Unable to parse requested range `{requested_range}`"
        )
    range_part = requested_range[len('bytes=') :]
    if '-' not in range_part:
        raise S3ValidationError(
            f"Unable to parse requested range `{requested_range}`"
        )
    start_part, end_part = range_part.split('-', 1)
    try:
        start = int(start_part)
        end = int(end_part) if end_part else total_size - 1
    except ValueError as e:
        raise S3ValidationError(
            f"Unable to parse requested range `{requested_range}`: {e}"
        ) from e
    return start, end


def _get_response_total_size(response, requested_range=None):
    """Get the object's total size from a GetObject response.

    A ranged response must carry a ``Content-Range`` header to prove the
    total object size. A zero length response is the one exception: some
    S3-compatible implementations report an empty object with only
    ``ContentLength=0``.
    """
    content_range = response.get('ContentRange')
    if content_range is not None:
        _, _, total_size = _parse_content_range(content_range, requested_range)
        return total_size

    content_length = response.get('ContentLength')
    if content_length == 0:
        return 0
    if requested_range is not None:
        raise S3ValidationError(
            f"Response for requested range `{requested_range}` is missing "
            'Content-Range; the total object size cannot be verified.'
        )
    if content_length is None:
        raise S3ValidationError(
            'Response is missing both Content-Range and ContentLength; '
            'the object size cannot be verified.'
        )
    return content_length


def _response_metadata(response):
    """Return response metadata without retaining the streaming body."""
    return {key: value for key, value in response.items() if key != 'Body'}


class DownloadResult(dict):
    """The verified outcome of a download.

    Behaves like a mapping and also exposes the same fields as attributes so
    callers can inspect exactly what was signed off without re-reading logs:

    * ``size``: the total object size the download used.
    * ``etag``: the source version (ETag) the download was pinned to.
    * ``response``: the response headers that established the source.
    * ``bytes_written``: the number of bytes that landed in the target.
    """

    def __init__(
        self, size=None, etag=None, response=None, bytes_written=None
    ):
        super().__init__(
            size=size,
            etag=etag,
            response=response,
            bytes_written=bytes_written,
        )

    @property
    def size(self):
        return self['size']

    @property
    def etag(self):
        return self['etag']

    @property
    def response(self):
        return self['response']

    @property
    def bytes_written(self):
        return self['bytes_written']


def _build_download_result(transfer_future, bytes_written=None):
    meta = transfer_future.meta
    if bytes_written is None:
        bytes_written = meta.bytes_written
    if bytes_written is not None:
        meta.provide_bytes_written(bytes_written)
    return DownloadResult(
        size=meta.size,
        etag=meta.etag,
        response=meta.download_response,
        bytes_written=bytes_written,
    )


class DownloadResponseTracker:
    """Binds every ranged response of one download to the same source.

    All tasks for a download share this tracker. The first response that
    reports a total size or ETag establishes the reference values; every
    later response must agree with them. This catches a source object that
    changed between ranges even when the caller did not supply an ETag, and
    it reports the range whose response failed to match.
    """

    def __init__(self, size=None, etag=None):
        self._lock = threading.Lock()
        self._size = size
        self._etag = etag

    @property
    def size(self):
        with self._lock:
            return self._size

    @property
    def etag(self):
        with self._lock:
            return self._etag

    def check_response(self, response, requested_range):
        content_range = response.get('ContentRange')
        if content_range is not None:
            _, _, total_size = _parse_content_range(
                content_range, requested_range
            )
        else:
            total_size = response.get('ContentLength')
            if total_size and requested_range:
                total_size = None
        etag = response.get('ETag')
        with self._lock:
            if (
                total_size is not None
                and self._size is not None
                and total_size != self._size
            ):
                raise S3ValidationError(
                    f'Response total size `{total_size}` for range '
                    f'`{requested_range}` does not match the size '
                    f'`{self._size}` established by an earlier response.'
                )
            if total_size is not None and self._size is None:
                self._size = total_size
            if (
                etag is not None
                and self._etag is not None
                and not _etags_match(self._etag, etag)
            ):
                raise S3DownloadFailedError(
                    f'Response ETag `{etag}` for range `{requested_range}` '
                    f'does not match the source ETag `{self._etag}` '
                    'established by an earlier response.'
                )
            if etag is not None and self._etag is None:
                self._etag = etag
            return self._size, self._etag


class DownloadOutputManager:
    """Base manager class for handling various types of files for downloads

    This class is typically used for the DownloadSubmissionTask class to help
    determine the following:

        * Provides the fileobj to write to downloads to
        * Get a task to complete once everything downloaded has been written

    The answers/implementations differ for the various types of file outputs
    that may be accepted. All implementations must subclass and override
    public methods from this class.
    """

    def __init__(self, osutil, transfer_coordinator, io_executor):
        self._osutil = osutil
        self._transfer_coordinator = transfer_coordinator
        self._io_executor = io_executor
        self._bytes_written = 0
        self._highest_offset_written = 0

    def record_write(self, offset, length):
        self._track_write(offset, length)

    def _track_write(self, offset, length):
        end = offset + length
        if end > self._highest_offset_written:
            self._highest_offset_written = end
        self._bytes_written += length

    @classmethod
    def is_compatible(cls, download_target, osutil):
        """Determines if the target for the download is compatible with manager

        :param download_target: The target for which the upload will write
            data to.

        :param osutil: The os utility to be used for the transfer

        :returns: True if the manager can handle the type of target specified
            otherwise returns False.
        """
        raise NotImplementedError('must implement is_compatible()')

    def get_download_task_tag(self):
        """Get the tag (if any) to associate all GetObjectTasks

        :rtype: s3transfer.futures.TaskTag
        :returns: The tag to associate all GetObjectTasks with
        """
        return None

    def get_fileobj_for_io_writes(self, transfer_future):
        """Get file-like object to use for io writes in the io executor

        :type transfer_future: s3transfer.futures.TransferFuture
        :param transfer_future: The future associated with upload request

        returns: A file-like object to write to
        """
        raise NotImplementedError('must implement get_fileobj_for_io_writes()')

    def queue_file_io_task(self, fileobj, data, offset):
        """Queue IO write for submission to the IO executor.

        This method accepts an IO executor and information about the
        downloaded data, and handles submitting this to the IO executor.

        This method may defer submission to the IO executor if necessary.

        """
        self._track_write(offset, len(data))
        self._transfer_coordinator.submit(
            self._io_executor, self.get_io_write_task(fileobj, data, offset)
        )

    def get_io_write_task(self, fileobj, data, offset):
        """Get an IO write task for the requested set of data

        This task can be ran immediately or be submitted to the IO executor
        for it to run.

        :type fileobj: file-like object
        :param fileobj: The file-like object to write to

        :type data: bytes
        :param data: The data to write out

        :type offset: integer
        :param offset: The offset to write the data to in the file-like object

        :returns: An IO task to be used to write data to a file-like object
        """
        return IOWriteTask(
            self._transfer_coordinator,
            main_kwargs={
                'fileobj': fileobj,
                'data': data,
                'offset': offset,
            },
        )

    def get_final_io_task(self):
        """Get the final io task to complete the download

        This is needed because based on the architecture of the TransferManager
        the final tasks will be sent to the IO executor, but the executor
        needs a final task for it to signal that the transfer is done and
        all done callbacks can be run.

        :rtype: s3transfer.tasks.Task
        :returns: A final task to completed in the io executor
        """
        raise NotImplementedError('must implement get_final_io_task()')

    def _get_fileobj_from_filename(self, filename):
        f = DeferredOpenFile(
            filename, mode='wb', open_function=self._osutil.open
        )
        # Make sure the file gets closed and we remove the temporary file
        # if anything goes wrong during the process.
        self._transfer_coordinator.add_failure_cleanup(f.close)
        return f


class DownloadFilenameOutputManager(DownloadOutputManager):
    def __init__(self, osutil, transfer_coordinator, io_executor):
        super().__init__(osutil, transfer_coordinator, io_executor)
        self._final_filename = None
        self._temp_filename = None
        self._temp_fileobj = None
        self._transfer_future = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return isinstance(download_target, str)

    def get_fileobj_for_io_writes(self, transfer_future):
        self._transfer_future = transfer_future
        fileobj = transfer_future.meta.call_args.fileobj
        self._final_filename = fileobj
        self._temp_filename = self._osutil.get_temp_filename(fileobj)
        self._temp_fileobj = self._get_temp_fileobj()
        return self._temp_fileobj

    def get_final_io_task(self):
        # A task to rename the file from the temporary file to its final
        # location is needed. This should be the last task needed to complete
        # the download.
        return IORenameFileTask(
            transfer_coordinator=self._transfer_coordinator,
            main_kwargs={
                'fileobj': self._temp_fileobj,
                'final_filename': self._final_filename,
                'osutil': self._osutil,
                'expected_size': self._get_expected_size(),
                'transfer_future': self._transfer_future,
            },
            is_final=True,
        )

    def _get_expected_size(self):
        if self._transfer_future is None:
            return None
        return self._transfer_future.meta.size

    def _get_temp_fileobj(self):
        f = self._get_fileobj_from_filename(self._temp_filename)
        self._transfer_coordinator.add_failure_cleanup(
            self._osutil.remove_file, self._temp_filename
        )
        return f


class DownloadSeekableOutputManager(DownloadOutputManager):
    def __init__(self, osutil, transfer_coordinator, io_executor):
        super().__init__(osutil, transfer_coordinator, io_executor)
        self._transfer_future = None
        self._fileobj = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return seekable(download_target)

    def get_fileobj_for_io_writes(self, transfer_future):
        # Return the fileobj provided to the future.
        self._transfer_future = transfer_future
        self._fileobj = transfer_future.meta.call_args.fileobj
        return self._fileobj

    def get_final_io_task(self):
        # This task will serve the purpose of signaling when all of the io
        # writes have finished so done callbacks can be called.
        return CompleteDownloadNOOPTask(
            transfer_coordinator=self._transfer_coordinator,
            transfer_future=self._transfer_future,
            bytes_written_getter=lambda: self._highest_offset_written,
        )


class DownloadNonSeekableOutputManager(DownloadOutputManager):
    def __init__(
        self, osutil, transfer_coordinator, io_executor, defer_queue=None
    ):
        super().__init__(osutil, transfer_coordinator, io_executor)
        if defer_queue is None:
            defer_queue = DeferQueue()
        self._defer_queue = defer_queue
        self._io_submit_lock = threading.Lock()
        self._transfer_future = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return hasattr(download_target, 'write')

    def get_download_task_tag(self):
        return IN_MEMORY_DOWNLOAD_TAG

    def get_fileobj_for_io_writes(self, transfer_future):
        self._transfer_future = transfer_future
        return transfer_future.meta.call_args.fileobj

    def get_final_io_task(self):
        return CompleteDownloadNOOPTask(
            transfer_coordinator=self._transfer_coordinator,
            transfer_future=self._transfer_future,
            bytes_written_getter=lambda: self._highest_offset_written,
        )

    def queue_file_io_task(self, fileobj, data, offset):
        with self._io_submit_lock:
            writes = self._defer_queue.request_writes(offset, data)
            for write in writes:
                data = write['data']
                logger.debug(
                    "Queueing IO offset %s for fileobj: %s",
                    write['offset'],
                    fileobj,
                )
                super().queue_file_io_task(fileobj, data, write['offset'])

    def get_io_write_task(self, fileobj, data, offset):
        return IOStreamingWriteTask(
            self._transfer_coordinator,
            main_kwargs={
                'fileobj': fileobj,
                'data': data,
            },
        )


class DownloadSpecialFilenameOutputManager(DownloadNonSeekableOutputManager):
    def __init__(
        self, osutil, transfer_coordinator, io_executor, defer_queue=None
    ):
        super().__init__(
            osutil, transfer_coordinator, io_executor, defer_queue
        )
        self._fileobj = None
        self._transfer_future = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return isinstance(download_target, str) and osutil.is_special_file(
            download_target
        )

    def get_fileobj_for_io_writes(self, transfer_future):
        self._transfer_future = transfer_future
        filename = transfer_future.meta.call_args.fileobj
        self._fileobj = self._get_fileobj_from_filename(filename)
        return self._fileobj

    def get_final_io_task(self):
        # Make sure the file gets closed once the transfer is done.
        return IOCloseTask(
            transfer_coordinator=self._transfer_coordinator,
            is_final=True,
            main_kwargs={
                'fileobj': self._fileobj,
                'transfer_future': self._transfer_future,
                'bytes_written': lambda: self._highest_offset_written,
            },
        )


class DownloadSubmissionTask(SubmissionTask):
    """Task for submitting tasks to execute a download"""

    def _get_download_output_manager_cls(self, transfer_future, osutil):
        """Retrieves a class for managing output for a download

        :type transfer_future: s3transfer.futures.TransferFuture
        :param transfer_future: The transfer future for the request

        :type osutil: s3transfer.utils.OSUtils
        :param osutil: The os utility associated to the transfer

        :rtype: class of DownloadOutputManager
        :returns: The appropriate class to use for managing a specific type of
            input for downloads.
        """
        download_manager_resolver_chain = [
            DownloadSpecialFilenameOutputManager,
            DownloadFilenameOutputManager,
            DownloadSeekableOutputManager,
            DownloadNonSeekableOutputManager,
        ]

        fileobj = transfer_future.meta.call_args.fileobj
        for download_manager_cls in download_manager_resolver_chain:
            if download_manager_cls.is_compatible(fileobj, osutil):
                return download_manager_cls
        raise RuntimeError(
            f'Output {fileobj} of type: {type(fileobj)} is not supported.'
        )

    def _submit(
        self,
        client,
        config,
        osutil,
        request_executor,
        io_executor,
        transfer_future,
        bandwidth_limiter=None,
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

        :type io_executor: s3transfer.futures.BoundedExecutor
        :param io_executor: The io executor associated with the
            transfer manager

        :type transfer_future: s3transfer.futures.TransferFuture
        :param transfer_future: The transfer future associated with the
            transfer request that tasks are being submitted for

        :type bandwidth_limiter: s3transfer.bandwidth.BandwidthLimiter
        :param bandwidth_limiter: The bandwidth limiter to use when
            downloading streams
        """
        download_output_manager = self._get_download_output_manager_cls(
            transfer_future, osutil
        )(osutil, self._transfer_coordinator, io_executor)

        # Skip the HEAD request only when the caller has explicitly opted out
        # of response checksum validation. Otherwise we need the HEAD to
        # obtain the full-object ETag/size for checksum validation.
        if client.meta.config.response_checksum_validation == "when_required":
            # If the caller supplied a size hint, honor it for the threshold
            # decision but still verify it against the first response. When
            # the hint is larger than one chunk the remaining chunks are
            # scheduled directly, exactly like the HEAD path, instead of
            # waiting to infer the total size from the first response.
            if (
                isinstance(transfer_future.meta.size, int)
                and transfer_future.meta.size > config.multipart_chunksize
            ):
                self._submit_ranged_download_request(
                    client,
                    config,
                    osutil,
                    request_executor,
                    io_executor,
                    download_output_manager,
                    transfer_future,
                    bandwidth_limiter,
                )
                return
            self._submit_first_chunk_request(
                client,
                config,
                osutil,
                request_executor,
                io_executor,
                download_output_manager,
                transfer_future,
                bandwidth_limiter,
            )
            return

        if (
            transfer_future.meta.size is None
            or transfer_future.meta.etag is None
        ):
            response = client.head_object(
                Bucket=transfer_future.meta.call_args.bucket,
                Key=transfer_future.meta.call_args.key,
                **transfer_future.meta.call_args.extra_args,
            )
            if transfer_future.meta.size is None:
                # If a size was not provided figure out the size for the
                # user.
                transfer_future.meta.provide_transfer_size(
                    response['ContentLength']
                )
            if transfer_future.meta.etag is None:
                # Provide an etag to ensure a stored object is not modified
                # during a multipart download.
                transfer_future.meta.provide_object_etag(response.get('ETag'))
            transfer_future.meta.provide_download_response(
                _response_metadata(response)
            )

        # If it is greater than threshold do a ranged download, otherwise
        # do a regular GetObject download.
        if transfer_future.meta.size < config.multipart_threshold:
            self._submit_download_request(
                client,
                config,
                osutil,
                request_executor,
                io_executor,
                download_output_manager,
                transfer_future,
                bandwidth_limiter,
            )
        else:
            self._submit_ranged_download_request(
                client,
                config,
                osutil,
                request_executor,
                io_executor,
                download_output_manager,
                transfer_future,
                bandwidth_limiter,
            )

    def _submit_download_request(
        self,
        client,
        config,
        osutil,
        request_executor,
        io_executor,
        download_output_manager,
        transfer_future,
        bandwidth_limiter,
    ):
        call_args = transfer_future.meta.call_args

        # Get a handle to the file that will be used for writing downloaded
        # contents
        fileobj = download_output_manager.get_fileobj_for_io_writes(
            transfer_future
        )

        # Get the needed callbacks for the task
        progress_callbacks = get_callbacks(transfer_future, 'progress')

        # Get any associated tags for the get object task.
        get_object_tag = download_output_manager.get_download_task_tag()

        # Get the final io task to run once the download is complete.
        final_task = download_output_manager.get_final_io_task()

        # Submit the task to download the object.
        self._transfer_coordinator.submit(
            request_executor,
            ImmediatelyWriteIOGetObjectTask(
                transfer_coordinator=self._transfer_coordinator,
                main_kwargs={
                    'client': client,
                    'bucket': call_args.bucket,
                    'key': call_args.key,
                    'fileobj': fileobj,
                    'extra_args': call_args.extra_args,
                    'callbacks': progress_callbacks,
                    'max_attempts': config.num_download_attempts,
                    'download_output_manager': download_output_manager,
                    'io_chunksize': config.io_chunksize,
                    'bandwidth_limiter': bandwidth_limiter,
                    'expected_size': transfer_future.meta.size,
                    'expected_etag': transfer_future.meta.etag,
                    'download_response_tracker': DownloadResponseTracker(
                        size=transfer_future.meta.size,
                        etag=transfer_future.meta.etag,
                    ),
                },
                done_callbacks=[final_task],
            ),
            tag=get_object_tag,
        )

    def _submit_ranged_download_request(
        self,
        client,
        config,
        osutil,
        request_executor,
        io_executor,
        download_output_manager,
        transfer_future,
        bandwidth_limiter,
    ):
        call_args = transfer_future.meta.call_args

        # Get the needed progress callbacks for the task
        progress_callbacks = get_callbacks(transfer_future, 'progress')

        # Get a handle to the file that will be used for writing downloaded
        # contents
        fileobj = download_output_manager.get_fileobj_for_io_writes(
            transfer_future
        )

        # Determine the number of parts
        part_size = config.multipart_chunksize
        num_parts = calculate_num_parts(transfer_future.meta.size, part_size)

        # Get any associated tags for the get object task.
        get_object_tag = download_output_manager.get_download_task_tag()

        # Callback invoker to submit the final io task once all downloads
        # are complete.
        finalize_download_invoker = CountCallbackInvoker(
            self._get_final_io_task_submission_callback(
                download_output_manager, io_executor
            )
        )
        response_tracker = DownloadResponseTracker(
            size=transfer_future.meta.size,
            etag=transfer_future.meta.etag,
        )
        for i in range(num_parts):
            # Calculate the range parameter
            range_parameter = calculate_range_parameter(
                part_size, i, num_parts
            )

            # Inject extra parameters to be passed in as extra args
            extra_args = {
                'Range': range_parameter,
            }
            if transfer_future.meta.etag is not None:
                extra_args['IfMatch'] = transfer_future.meta.etag
            extra_args.update(call_args.extra_args)
            finalize_download_invoker.increment()
            # Submit the ranged downloads
            self._transfer_coordinator.submit(
                request_executor,
                GetObjectTask(
                    transfer_coordinator=self._transfer_coordinator,
                    main_kwargs={
                        'client': client,
                        'bucket': call_args.bucket,
                        'key': call_args.key,
                        'fileobj': fileobj,
                        'extra_args': extra_args,
                        'callbacks': progress_callbacks,
                        'max_attempts': config.num_download_attempts,
                        'start_index': i * part_size,
                        'download_output_manager': download_output_manager,
                        'io_chunksize': config.io_chunksize,
                        'bandwidth_limiter': bandwidth_limiter,
                        'expected_size': transfer_future.meta.size,
                        'expected_etag': transfer_future.meta.etag,
                        'requested_range': range_parameter,
                        'download_response_tracker': response_tracker,
                    },
                    done_callbacks=[finalize_download_invoker.decrement],
                ),
                tag=get_object_tag,
            )
        finalize_download_invoker.finalize()

    def _get_final_io_task_submission_callback(
        self, download_manager, io_executor
    ):
        final_task = download_manager.get_final_io_task()
        return FunctionContainer(
            self._transfer_coordinator.submit, io_executor, final_task
        )

    def _calculate_range_param(self, part_size, part_index, num_parts):
        # Used to calculate the Range parameter
        start_range = part_index * part_size
        if part_index == num_parts - 1:
            end_range = ''
        else:
            end_range = start_range + part_size - 1
        range_param = f'bytes={start_range}-{end_range}'
        return range_param

    def _submit_first_chunk_request(
        self,
        client,
        config,
        osutil,
        request_executor,
        io_executor,
        download_output_manager,
        transfer_future,
        bandwidth_limiter,
    ):
        call_args = transfer_future.meta.call_args

        # Get a handle to the file that will be used for writing downloaded
        # contents
        fileobj = download_output_manager.get_fileobj_for_io_writes(
            transfer_future
        )

        # Get the needed callbacks for the task
        progress_callbacks = get_callbacks(transfer_future, 'progress')

        # Get any associated tags for the get object task.
        get_object_tag = download_output_manager.get_download_task_tag()

        # Request first chunk to get object metadata from response headers
        chunk_size = config.multipart_chunksize
        extra_args = dict(call_args.extra_args)
        extra_args['Range'] = f'bytes=0-{chunk_size - 1}'

        if transfer_future.meta.etag is not None:
            extra_args['IfMatch'] = transfer_future.meta.etag

        # Callback will determine if additional chunks are needed based on
        # the Content-Range header in the response
        on_done_callback = GetObjectFirstChunkOnDoneCallback(
            transfer_future,
            download_output_manager,
            io_executor,
            self._transfer_coordinator,
            client,
            config,
            request_executor,
            bandwidth_limiter,
            fileobj,
            progress_callbacks,
            get_object_tag,
        )

        task = GetObjectTask(
            transfer_coordinator=self._transfer_coordinator,
            main_kwargs={
                'client': client,
                'bucket': call_args.bucket,
                'key': call_args.key,
                'fileobj': fileobj,
                'extra_args': extra_args,
                'callbacks': progress_callbacks,
                'max_attempts': config.num_download_attempts,
                'start_index': 0,
                'download_output_manager': download_output_manager,
                'io_chunksize': config.io_chunksize,
                'bandwidth_limiter': bandwidth_limiter,
                'expected_size': transfer_future.meta.size,
                'expected_etag': transfer_future.meta.etag,
                'requested_range': extra_args['Range'],
                'download_response_tracker': DownloadResponseTracker(
                    size=transfer_future.meta.size,
                    etag=transfer_future.meta.etag,
                ),
            },
            done_callbacks=[on_done_callback],
        )
        on_done_callback.set_task(task)

        self._transfer_coordinator.submit(
            request_executor,
            task,
            tag=get_object_tag,
        )


class GetObjectFirstChunkOnDoneCallback:
    def __init__(
        self,
        transfer_future,
        download_output_manager,
        io_executor,
        transfer_coordinator,
        client,
        config,
        request_executor,
        bandwidth_limiter,
        fileobj,
        progress_callbacks,
        get_object_tag,
    ):
        self._transfer_future = transfer_future
        self._download_output_manager = download_output_manager
        self._io_executor = io_executor
        self._transfer_coordinator = transfer_coordinator
        self._client = client
        self._config = config
        self._request_executor = request_executor
        self._bandwidth_limiter = bandwidth_limiter
        self._fileobj = fileobj
        self._progress_callbacks = progress_callbacks
        self._get_object_tag = get_object_tag
        self._task = None

    def __call__(self):
        if self._task is None:
            raise RuntimeError(
                "set_task() must be called before the task is submitted"
            )

        response = self._task.get_response()
        if response is None:
            # The first GET failed or was cancelled before storing a response.
            # Submit the final task so the download future still completes.
            final_task = self._download_output_manager.get_final_io_task()
            self._transfer_coordinator.submit(self._io_executor, final_task)
            return

        # If transfer is already done (cancelled/failed), don't schedule more work
        # but still submit the final task
        if self._transfer_coordinator.done():
            final_task = self._download_output_manager.get_final_io_task()
            self._transfer_coordinator.submit(self._io_executor, final_task)
            return

        size, etag = self._extract_metadata(response)
        self._transfer_future.meta.provide_transfer_size(size)
        self._transfer_future.meta.provide_object_etag(etag)
        self._transfer_future.meta.provide_download_response(response)

        if size == 0:
            # Queue an empty write through the io executor so the
            # DeferredOpenFile is opened and closed on the same thread that
            # IORenameFileTask runs on. Windows rejects renaming a file
            # whose handle is still open on another thread.
            self._download_output_manager.queue_file_io_task(
                self._fileobj, b'', 0
            )

        chunk_size = self._config.multipart_chunksize
        if size > chunk_size:
            self._schedule_remaining_chunks(size, etag)
        else:
            self._record_bytes_written(size)
            final_task = self._download_output_manager.get_final_io_task()
            self._transfer_coordinator.submit(self._io_executor, final_task)

    def _record_bytes_written(self, size):
        self._transfer_future.meta.provide_bytes_written(size)

    def set_task(self, task):
        self._task = task

    def _extract_metadata(self, response):
        requested_range = self._task.get_requested_range()
        if not isinstance(requested_range, str):
            requested_range = None
        size = _get_response_total_size(response, requested_range)
        provided_size = self._transfer_future.meta.size
        if isinstance(provided_size, int) and size != provided_size:
            raise S3ValidationError(
                f'Response total size `{size}` for range '
                f'`{requested_range}` does not match the size '
                f'`{provided_size}` previously provided by the caller.'
            )
        content_range = response.get('ContentRange')
        if content_range is not None:
            start, end, _ = _parse_content_range(
                content_range, requested_range
            )
            # The first chunk must start at offset zero; otherwise the bytes
            # written at offset zero would come from the wrong source range.
            if start != 0:
                raise S3ValidationError(
                    f'First response range start `{start}` does not match '
                    f'requested start `0` for range `{requested_range}`.'
                )
            if end >= size:
                raise S3ValidationError(
                    f'First response range end `{end}` exceeds the '
                    f'object size `{size}` for range `{requested_range}`.'
                )
        provided_etag = self._transfer_future.meta.etag
        if not isinstance(provided_etag, str):
            provided_etag = None
        expected_etag = provided_etag or response.get('ETag')
        if (
            expected_etag is not None
            and response.get('ETag') is not None
            and not _etags_match(expected_etag, response.get('ETag'))
        ):
            raise S3DownloadFailedError(
                f'Contents of stored object did not match the expected '
                f'ETag `{expected_etag}` for range `{requested_range}`.'
            )
        etag = response.get('ETag')
        return size, etag

    def _schedule_remaining_chunks(self, size, etag):
        call_args = self._transfer_future.meta.call_args
        part_size = self._config.multipart_chunksize
        num_parts = calculate_num_parts(size, part_size)

        # Callback invoker to submit the final io task once all downloads
        # are complete.
        final_task = self._download_output_manager.get_final_io_task()
        finalize_download_invoker = CountCallbackInvoker(
            FunctionContainer(
                self._transfer_coordinator.submit,
                self._io_executor,
                final_task,
            )
        )

        # Start from 1 since chunk 0 was already requested
        for i in range(1, num_parts):
            range_parameter = calculate_range_parameter(
                part_size, i, num_parts
            )
            extra_args = {
                'Range': range_parameter,
            }
            # Use IfMatch to ensure object hasn't changed during download
            if etag is not None:
                extra_args['IfMatch'] = etag
            extra_args.update(call_args.extra_args)
            finalize_download_invoker.increment()

            self._transfer_coordinator.submit(
                self._request_executor,
                GetObjectTask(
                    transfer_coordinator=self._transfer_coordinator,
                    main_kwargs={
                        'client': self._client,
                        'bucket': call_args.bucket,
                        'key': call_args.key,
                        'fileobj': self._fileobj,
                        'extra_args': extra_args,
                        'callbacks': self._progress_callbacks,
                        'max_attempts': self._config.num_download_attempts,
                        'start_index': i * part_size,
                        'download_output_manager': self._download_output_manager,
                        'io_chunksize': self._config.io_chunksize,
                        'bandwidth_limiter': self._bandwidth_limiter,
                        'expected_size': size,
                        'expected_etag': etag,
                        'requested_range': range_parameter,
                    },
                    done_callbacks=[finalize_download_invoker.decrement],
                ),
                tag=self._get_object_tag,
            )
        finalize_download_invoker.finalize()


class GetObjectTask(Task):
    def _main(
        self,
        client,
        bucket,
        key,
        fileobj,
        extra_args,
        callbacks,
        max_attempts,
        download_output_manager,
        io_chunksize,
        start_index=0,
        bandwidth_limiter=None,
        expected_size=None,
        expected_etag=None,
        requested_range=None,
        download_response_tracker=None,
    ):
        """Downloads an object and places content into io queue

        :param client: The client to use when calling GetObject
        :param bucket: The bucket to download from
        :param key: The key to download from
        :param fileobj: The file handle to write content to
        :param exta_args: Any extra arguments to include in GetObject request
        :param callbacks: List of progress callbacks to invoke on download
        :param max_attempts: The number of retries to do when downloading
        :param download_output_manager: The download output manager associated
            with the current download.
        :param io_chunksize: The size of each io chunk to read from the
            download stream and queue in the io queue.
        :param start_index: The location in the file to start writing the
            content of the key to.
        :param bandwidth_limiter: The bandwidth limiter to use when throttling
            the downloading of data in streams.
        :param expected_size: The total object size previously verified for
            this download. Responses that report a different total size are
            rejected as a changed source.
        :param expected_etag: The ETag previously verified for this download.
            Every ranged response for the same download must report the same
            ETag.
        :param requested_range: The ``Range`` header sent for this request,
            used to bind the response headers to the requested bytes.

        Every response is verified against the range that was requested
        before any of its body is written. Ranged responses must prove the
        total object size with a ``Content-Range`` header, must report the
        expected ETag, and must contain exactly the number of bytes the
        requested range implies. If the body ends early or the declared size
        does not match, the download fails rather than silently producing a
        truncated object.
        """
        last_exception = None
        for i in range(max_attempts):
            try:
                current_index = start_index
                response = client.get_object(
                    Bucket=bucket, Key=key, **extra_args
                )
                # Store response so callback can extract metadata
                self._response = _response_metadata(response)

                if requested_range is None:
                    requested_range = extra_args.get('Range')
                self._validate_response(
                    response,
                    requested_range=requested_range,
                    expected_size=expected_size,
                    expected_etag=expected_etag,
                )
                if download_response_tracker is not None:
                    expected_size, expected_etag = (
                        download_response_tracker.check_response(
                            response, requested_range
                        )
                    )
                verify_length = bool(
                    requested_range or expected_size is not None
                )
                streaming_body = StreamReaderProgress(
                    response['Body'], callbacks
                )
                if bandwidth_limiter:
                    streaming_body = (
                        bandwidth_limiter.get_bandwith_limited_stream(
                            streaming_body, self._transfer_coordinator
                        )
                    )

                chunks = DownloadChunkIterator(streaming_body, io_chunksize)
                for chunk in chunks:
                    # If the transfer is done because of a cancellation
                    # or error somewhere else, stop trying to submit more
                    # data to be written and break out of the download.
                    if not self._transfer_coordinator.done():
                        self._handle_io(
                            download_output_manager,
                            fileobj,
                            chunk,
                            current_index,
                        )
                        current_index += len(chunk)
                    else:
                        return
                if verify_length:
                    self._validate_bytes_received(
                        current_index - start_index,
                        response,
                        requested_range=requested_range,
                        expected_size=expected_size,
                    )
                return
            except ClientError as e:
                error_code = e.response.get('Error', {}).get('Code')
                if error_code == "PreconditionFailed":
                    raise S3DownloadFailedError(
                        f'Contents of stored object "{key}" in bucket '
                        f'"{bucket}" did not match expected ETag.'
                    )
                elif error_code == "InvalidRange":
                    self._response = {
                        'ContentLength': 0,
                        'ContentRange': None,
                        'ETag': None,
                    }
                    return
                else:
                    raise
            except S3_RETRYABLE_DOWNLOAD_ERRORS as e:
                logger.debug(
                    "Retrying exception caught (%s), "
                    "retrying request, (attempt %s / %s)",
                    e,
                    i,
                    max_attempts,
                    exc_info=True,
                )
                last_exception = e
                # Also invoke the progress callbacks to indicate that we
                # are trying to download the stream again and all progress
                # for this GetObject has been lost.
                invoke_progress_callbacks(
                    callbacks, start_index - current_index
                )
                continue
        raise RetriesExceededError(last_exception)

    def _handle_io(self, download_output_manager, fileobj, chunk, index):
        download_output_manager.queue_file_io_task(fileobj, chunk, index)

    def get_response(self):
        return getattr(self, '_response', None)

    def get_requested_range(self):
        return self._main_kwargs.get('requested_range')

    def _validate_response(
        self,
        response,
        requested_range=None,
        expected_size=None,
        expected_etag=None,
    ):
        content_range = response.get('ContentRange')
        content_length = response.get('ContentLength')
        if content_range is None:
            # Any ranged request must prove which bytes it returned. The
            # sole exception is an explicitly empty response, which some
            # S3-compatible implementations return for a zero-byte object.
            if requested_range and content_length != 0:
                raise S3ValidationError(
                    f'Response for requested range `{requested_range}` is '
                    'missing Content-Range; the returned bytes cannot be '
                    'verified against the request.'
                )
        else:
            resp_start, resp_end, total_size = _parse_content_range(
                content_range, requested_range
            )
            self._validate_content_range(requested_range, content_range)
            if expected_size is not None and total_size != expected_size:
                raise S3ValidationError(
                    f'Response total size `{total_size}` for range '
                    f'`{requested_range}` does not match the previously '
                    f'verified size `{expected_size}`.'
                )
            if (
                resp_start > resp_end
                or resp_end >= total_size
                or total_size <= 0
            ):
                raise S3ValidationError(
                    f'Response Content-Range `{content_range}` contains an '
                    'invalid byte range.'
                )
            if (
                content_length is not None
                and content_length != resp_end - resp_start + 1
            ):
                raise S3ValidationError(
                    f'Response ContentLength `{content_length}` does not '
                    f'match the range length '
                    f'`{resp_end - resp_start + 1}` declared by '
                    f'`{content_range}`.'
                )

        if (
            expected_etag is not None
            and response.get('ETag') is not None
            and not _etags_match(expected_etag, response.get('ETag'))
        ):
            raise S3DownloadFailedError(
                f'Response ETag `{response.get("ETag")}` for range '
                f'`{requested_range}` did not match the expected ETag '
                f'`{expected_etag}` for the same download.'
            )

    def _validate_bytes_received(
        self,
        bytes_received,
        response,
        requested_range=None,
        expected_size=None,
    ):
        content_range = response.get('ContentRange')
        if content_range is not None:
            resp_start, resp_end, _ = _parse_content_range(
                content_range, requested_range
            )
            expected_bytes = resp_end - resp_start + 1
        elif expected_size is not None and not requested_range:
            expected_bytes = expected_size
        else:
            # Without a Content-Range there is no evidence for how many
            # bytes this range should contain, so only the full response
            # length can be checked.
            expected_bytes = response.get('ContentLength')
        if expected_bytes is None:
            return
        if bytes_received != expected_bytes:
            raise S3ValidationError(
                f'Downloaded `{bytes_received}` bytes for range '
                f'`{requested_range}` but the response declared '
                f'`{expected_bytes}` bytes.'
            )

    def _validate_content_range(self, requested_range, content_range):
        if not requested_range or not content_range:
            return
        # Unparsed `ContentRange` looks like `bytes 0-8388607/39542919`,
        # where `0-8388607` is the fetched range and `39542919` is
        # the total object size.
        _, _, total_size = _parse_content_range(content_range, requested_range)
        req_start, req_end = _parse_requested_range(
            requested_range, total_size
        )
        resp_start, resp_end, _ = _parse_content_range(
            content_range, requested_range
        )

        # Validate that response starts where we requested
        if resp_start != req_start:
            raise S3ValidationError(
                f"Response range start `{resp_start}` does not match "
                f"requested start `{req_start}` for requested range "
                f"`{requested_range}` (response range `{content_range}`)."
            )

        # The response must cover exactly the requested bytes. Ranges are
        # shortened only when the request runs past the end of the object,
        # so any other difference would leave a gap or overwrite the wrong
        # offsets in the output.
        expected_end = min(req_end, total_size - 1)
        if resp_end != expected_end:
            raise S3ValidationError(
                f"Response range end `{resp_end}` does not match "
                f"requested end `{expected_end}` for requested range "
                f"`{requested_range}` (response range `{content_range}`)."
            )


class ImmediatelyWriteIOGetObjectTask(GetObjectTask):
    """GetObjectTask that immediately writes to the provided file object

    This is useful for downloads where it is known only one thread is
    downloading the object so there is no reason to go through the
    overhead of using an IO queue and executor.
    """

    def _handle_io(self, download_output_manager, fileobj, chunk, index):
        download_output_manager.record_write(index, len(chunk))
        task = download_output_manager.get_io_write_task(fileobj, chunk, index)
        task()


class IOWriteTask(Task):
    def _main(self, fileobj, data, offset):
        """Pulls off an io queue to write contents to a file

        :param fileobj: The file handle to write content to
        :param data: The data to write
        :param offset: The offset to write the data to.
        """
        fileobj.seek(offset)
        fileobj.write(data)


class IOStreamingWriteTask(Task):
    """Task for writing data to a non-seekable stream."""

    def _main(self, fileobj, data):
        """Write data to a fileobj.

        Data will be written directly to the fileobj without
        any prior seeking.

        :param fileobj: The fileobj to write content to
        :param data: The data to write

        """
        fileobj.write(data)


class IORenameFileTask(Task):
    """A task to rename a temporary file to its final filename

    :param fileobj: The file handle that content was written to.
    :param final_filename: The final name of the file to rename to
        upon completion of writing the contents.
    :param osutil: OS utility
    :param expected_size: The size the finished file must have. If set and
        the temporary file has a different size, the download fails before
        the file is published to its final filename.
    """

    def _main(
        self,
        fileobj,
        final_filename,
        osutil,
        expected_size=None,
        transfer_future=None,
    ):
        fileobj.close()
        actual_size = osutil.get_file_size(fileobj.name)
        if expected_size is not None and actual_size != expected_size:
            raise S3ValidationError(
                f'Downloaded object size `{actual_size}` does not match '
                f'expected size `{expected_size}` for '
                f'`{final_filename}`.'
            )
        osutil.rename_file(fileobj.name, final_filename)
        if transfer_future is not None:
            return _build_download_result(
                transfer_future, bytes_written=actual_size
            )


class IOCloseTask(Task):
    """A task to close out a file once the download is complete.

    :param fileobj: The fileobj to close.
    """

    def _main(
        self,
        fileobj,
        transfer_future=None,
        bytes_written=None,
        expected_size=None,
    ):
        fileobj.close()
        if transfer_future is not None:
            if callable(bytes_written):
                bytes_written = bytes_written()
            if (
                expected_size is not None
                and bytes_written is not None
                and bytes_written != expected_size
            ):
                raise S3ValidationError(
                    f'Downloaded `{bytes_written}` bytes but the download '
                    f'established a size of `{expected_size}` bytes.'
                )
            return _build_download_result(
                transfer_future, bytes_written=bytes_written
            )


class CompleteDownloadNOOPTask(Task):
    """A task to signal a download is complete and report its result.

    Note that the default for is_final is set to True because this should
    always be the last task. When a transfer future is provided the task
    also verifies that the bytes produced match the size established for the
    download and returns the signed-off result.
    """

    def __init__(
        self,
        transfer_coordinator,
        main_kwargs=None,
        pending_main_kwargs=None,
        done_callbacks=None,
        is_final=True,
        transfer_future=None,
        bytes_written=None,
        bytes_written_getter=None,
        expected_size=None,
    ):
        if main_kwargs is None:
            main_kwargs = {}
        main_kwargs.setdefault('transfer_future', transfer_future)
        main_kwargs.setdefault(
            'bytes_written',
            bytes_written_getter if bytes_written_getter else bytes_written,
        )
        main_kwargs.setdefault('expected_size', expected_size)
        super().__init__(
            transfer_coordinator=transfer_coordinator,
            main_kwargs=main_kwargs,
            pending_main_kwargs=pending_main_kwargs,
            done_callbacks=done_callbacks,
            is_final=is_final,
        )

    def _main(
        self, transfer_future=None, bytes_written=None, expected_size=None
    ):
        if callable(bytes_written):
            bytes_written = bytes_written()
        if (
            transfer_future is not None
            and expected_size is not None
            and bytes_written is not None
            and bytes_written != expected_size
        ):
            raise S3ValidationError(
                f'Downloaded `{bytes_written}` bytes but the download '
                f'established a size of `{expected_size}` bytes.'
            )
        if transfer_future is not None:
            return _build_download_result(
                transfer_future, bytes_written=bytes_written
            )


class DownloadChunkIterator:
    def __init__(self, body, chunksize):
        """Iterator to chunk out a downloaded S3 stream

        :param body: A readable file-like object
        :param chunksize: The amount to read each time
        """
        self._body = body
        self._chunksize = chunksize
        self._num_reads = 0

    def __iter__(self):
        return self

    def __next__(self):
        chunk = self._body.read(self._chunksize)
        self._num_reads += 1
        if chunk:
            return chunk
        elif self._num_reads == 1:
            # Even though the response may have not had any
            # content, we still want to account for an empty object's
            # existence so return the empty chunk for that initial
            # read.
            return chunk
        raise StopIteration()

    next = __next__


class DeferQueue:
    """IO queue that defers write requests until they are queued sequentially.

    This class is used to track IO data for a *single* fileobj.

    You can send data to this queue, and it will defer any IO write requests
    until it has the next contiguous block available (starting at 0).

    """

    def __init__(self):
        self._writes = []
        self._pending_offsets = {}
        self._next_offset = 0

    def request_writes(self, offset, data):
        """Request any available writes given new incoming data.

        You call this method by providing new data along with the
        offset associated with the data.  If that new data unlocks
        any contiguous writes that can now be submitted, this
        method will return all applicable writes.

        This is done with 1 method call so you don't have to
        make two method calls (put(), get()) which acquires a lock
        each method call.

        """
        if offset + len(data) <= self._next_offset:
            # This is a request for a write that we've already
            # seen.  This can happen in the event of a retry
            # where if we retry at at offset N/2, we'll requeue
            # offsets 0-N/2 again.
            return []
        writes = []
        if offset < self._next_offset:
            # This is a special case where the write request contains
            # both seen AND unseen data. This can happen in the case
            # that we queue part of a chunk due to an incomplete read,
            # then pop the incomplete data for writing, then we receive the retry
            # for the incomplete read which contains both the previously-seen
            # partial chunk followed by the rest of the chunk (unseen).
            #
            # In this case, we discard the bytes of the data we've already
            # queued before, and only queue the unseen bytes.
            seen_bytes = self._next_offset - offset
            data = data[seen_bytes:]
            offset = self._next_offset
        if offset in self._pending_offsets:
            queued_data = self._pending_offsets[offset]
            if len(data) <= len(queued_data):
                # We already have a write request queued with the same offset
                # with at least as much data that is present in this
                # request. In this case we should ignore this request
                # and prefer what's already queued.
                return []
            else:
                # We have a write request queued with the same offset,
                # but this request contains more data. This can happen
                # in the case of a retried request due to an incomplete
                # read, followed by a retry containing the full response
                # body. In this case, we should overwrite the queued
                # request with this one since it contains more data.
                self._pending_offsets[offset] = data
        else:
            heapq.heappush(self._writes, offset)
            self._pending_offsets[offset] = data
        while self._writes and self._writes[0] == self._next_offset:
            next_write_offset = heapq.heappop(self._writes)
            next_write = self._pending_offsets[next_write_offset]
            writes.append({'offset': next_write_offset, 'data': next_write})
            del self._pending_offsets[next_write_offset]
            self._next_offset += len(next_write)
        return writes
