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
from collections import namedtuple

from botocore.exceptions import ClientError

from s3transfer.compat import seekable
from s3transfer.constants import MB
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

# The maximum amount of downloaded data that may be buffered in memory
# while waiting to be written to the download target. Once this much
# data is outstanding, producers of download data are blocked until the
# target catches up.
MAX_DOWNLOAD_BUFFER_BYTES = 48 * MB


class WriteReceipt(
    namedtuple(
        'WriteReceipt',
        [
            'committed',
            'written',
            'pending',
            'short_writes',
            'failures',
            'closed',
        ],
    )
):
    """A point-in-time snapshot of what a download target has consumed.

    :ivar committed: The length of the contiguous prefix (starting at
        byte 0) that has been provably written to the target. This is
        the portion of the object a consumer can safely use and, after
        a cancellation, the position from which a download can be
        resumed.
    :ivar written: The total number of bytes provably written to the
        target. This can exceed ``committed`` when later ranges were
        written while earlier ranges are still outstanding.
    :ivar pending: The number of bytes queued for writing but not yet
        provably written to the target.
    :ivar short_writes: The number of times the target accepted fewer
        bytes than it was given in a single write call.
    :ivar failures: The number of writes that failed to be acknowledged
        by the target.
    :ivar closed: Whether the final close of the target has completed.
    """


def _add_interval(intervals, start, end):
    # Adds [start, end) to a sorted list of disjoint, coalesced
    # [start, end) intervals, merging any overlapping or adjacent
    # intervals. The list is mutated in place.
    if end <= start:
        return
    merged = []
    placed = False
    for interval in intervals:
        if interval[1] < start:
            merged.append(interval)
        elif end < interval[0]:
            if not placed:
                merged.append([start, end])
                placed = True
            merged.append(interval)
        else:
            start = min(start, interval[0])
            end = max(end, interval[1])
    if not placed:
        merged.append([start, end])
    intervals[:] = merged


def _remove_interval(intervals, start, end):
    # Removes [start, end) from a sorted list of disjoint, coalesced
    # intervals. The list is mutated in place.
    if end <= start:
        return
    remaining = []
    for interval in intervals:
        if interval[1] <= start or end <= interval[0]:
            remaining.append(interval)
            continue
        if interval[0] < start:
            remaining.append([interval[0], start])
        if end < interval[1]:
            remaining.append([end, interval[1]])
    intervals[:] = remaining


class WriteReceiptTracker:
    """Tracks which byte ranges of a download target are provably written.

    Download data can be received and written out of order (e.g. ranged
    downloads) and individual writes may be short or fail. This tracker
    only records what the target has provably consumed so that, at any
    moment of the transfer, a consumer can query the contiguous prefix
    of the object that is safe to commit instead of a position that may
    skip over unwritten holes.

    The tracker is safe to query while the transfer is still running as
    well as after it completes, fails, or is cancelled. After a
    cancellation, the committed prefix is the last position from which
    a reopened download can resume.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._written_intervals = []
        self._pending_intervals = []
        self._failed_intervals = []
        self._short_writes = 0
        self._failures = 0
        self._closed = False

    @property
    def committed(self):
        """The contiguous prefix length provably written to the target"""
        with self._lock:
            return self._get_committed()

    @property
    def closed(self):
        """Whether the final close of the target has completed"""
        with self._lock:
            return self._closed

    def is_consumed(self, offset, length):
        """Determine if a range is provably written to the target.

        Gives a definite answer even when consumption of the range is
        uncertain: True is only returned when every byte in
        ``[offset, offset + length)`` has been provably written. Any
        range that is pending, failed, or never seen returns False.

        :type offset: int
        :param offset: The starting byte of the range to check

        :type length: int
        :param length: The length of the range to check

        :returns: True if the entire range is provably consumed,
            otherwise False.
        """
        if length <= 0:
            return True
        end = offset + length
        with self._lock:
            for interval in self._written_intervals:
                if interval[0] > offset:
                    break
                if interval[1] >= end:
                    return True
            return False

    def receipt(self):
        """Get a snapshot of what the target has provably consumed

        :rtype: WriteReceipt
        :returns: A snapshot of the current state of the target. The
            snapshot is consistent and can be taken at any point of the
            transfer, including while it is still running.
        """
        with self._lock:
            return WriteReceipt(
                committed=self._get_committed(),
                written=self._total_interval_bytes(self._written_intervals),
                pending=self._total_interval_bytes(self._pending_intervals),
                short_writes=self._short_writes,
                failures=self._failures,
                closed=self._closed,
            )

    def note_pending(self, offset, length):
        """Record that a range has been queued to be written"""
        with self._lock:
            _add_interval(self._pending_intervals, offset, offset + length)

    def note_written(self, offset, length):
        """Record that a range has been provably written to the target"""
        with self._lock:
            _remove_interval(self._pending_intervals, offset, offset + length)
            _add_interval(self._written_intervals, offset, offset + length)

    def note_short_write(self):
        """Record that the target accepted fewer bytes than it was given"""
        with self._lock:
            self._short_writes += 1

    def note_failure(self, offset, length):
        """Record that a range failed to be acknowledged by the target"""
        with self._lock:
            _remove_interval(self._pending_intervals, offset, offset + length)
            _add_interval(self._failed_intervals, offset, offset + length)
            self._failures += 1

    def note_closed(self):
        """Record that the final close of the target has completed"""
        with self._lock:
            self._closed = True

    def _get_committed(self):
        if self._written_intervals and self._written_intervals[0][0] == 0:
            return self._written_intervals[0][1]
        return 0

    def _total_interval_bytes(self, intervals):
        return sum(end - start for start, end in intervals)


class DownloadBufferLimiter:
    """Limits how many downloaded bytes can be outstanding at a time.

    Downloaded data is considered outstanding from the moment it is
    accepted for buffering until the moment it has been written to the
    download target (or discarded as a duplicate). Once the limit is
    reached, producers of download data block until the target catches
    up, which keeps the memory footprint of a download bounded even if
    the target stalls.
    """

    def __init__(self, max_buffered_bytes):
        self._max_buffered_bytes = max_buffered_bytes
        self._buffered_bytes = 0
        self._bypass_outstanding = 0
        self._condition = threading.Condition()

    @property
    def max_buffered_bytes(self):
        """The maximum number of bytes that can be outstanding"""
        return self._max_buffered_bytes

    @property
    def buffered_bytes(self):
        """The number of bytes currently outstanding"""
        with self._condition:
            return self._buffered_bytes

    def acquire(self, byte_count, should_abort=None, may_bypass=None):
        """Acquire capacity to buffer the provided number of bytes.

        Blocks until the bytes can be buffered without exceeding the
        limit. A single acquisition larger than the limit is allowed
        once nothing else is buffered so that an individual chunk can
        never deadlock the transfer.

        :type byte_count: int
        :param byte_count: The number of bytes to buffer

        :type should_abort: callable
        :param should_abort: An optional callable that returns True if
            the acquisition should be abandoned (e.g. the transfer was
            cancelled while waiting for capacity).

        :type may_bypass: callable
        :param may_bypass: An optional callable that returns True when
            the pipeline is directly waiting on this data to make
            progress (e.g. it is the next contiguous chunk of a
            non-seekable download). Such data is handed off to be
            written immediately, so it is allowed to exceed the limit
            rather than deadlock the transfer. Only one such bypass may
            be outstanding at a time so the amount by which the limit
            is exceeded stays bounded by a single acquisition.

        :returns: True if the capacity was acquired, False if the
            acquisition was aborted.
        """
        with self._condition:
            while True:
                if (
                    self._buffered_bytes == 0
                    or self._buffered_bytes + byte_count
                    <= self._max_buffered_bytes
                ):
                    self._buffered_bytes += byte_count
                    return True
                if (
                    may_bypass is not None
                    and self._bypass_outstanding == 0
                    and may_bypass()
                ):
                    self._bypass_outstanding = byte_count
                    self._buffered_bytes += byte_count
                    return True
                if should_abort is not None and should_abort():
                    return False
                self._condition.wait(timeout=0.1)

    def release(self, byte_count):
        """Release previously acquired buffer capacity"""
        with self._condition:
            self._buffered_bytes = max(0, self._buffered_bytes - byte_count)
            if self._bypass_outstanding > 0:
                self._bypass_outstanding = max(
                    0, self._bypass_outstanding - byte_count
                )
            self._condition.notify_all()


def _write_all_to_fileobj(fileobj, data, write_tracker=None, offset=None):
    """Write data to a fileobj until all of it is acknowledged.

    Some file-like objects can acknowledge fewer bytes than they were
    given (a short write). When that happens the remaining data is
    written again so the target never silently loses bytes and a
    retried download never has to resend a prefix the target already
    consumed.

    :type fileobj: file-like object
    :param fileobj: The file-like object to write to

    :type data: bytes
    :param data: The data to write out

    :type write_tracker: WriteReceiptTracker
    :param write_tracker: An optional tracker to record what the target
        provably consumed, including any short writes.

    :type offset: int
    :param offset: The offset the data belongs to. Only used for
        tracking purposes; no seeking is performed.

    :returns: The number of bytes written
    """
    total = 0
    length = len(data)
    while True:
        chunk = data if total == 0 else data[total:]
        written = fileobj.write(chunk)
        if written is None or not isinstance(written, int):
            # The fileobj does not report how much it consumed. Assume
            # it accepted everything, which matches the behavior of
            # common file-like objects such as BytesIO and buffered
            # files.
            written = len(chunk)
        written = min(written, len(chunk))
        if written <= 0 and len(chunk) > 0:
            raise S3DownloadFailedError(
                'The download target failed to acknowledge any of the '
                f'{len(chunk)} bytes it was given to write.'
            )
        if write_tracker is not None:
            if 0 < written < len(chunk):
                write_tracker.note_short_write()
            if written > 0 and offset is not None:
                write_tracker.note_written(offset + total, written)
        total += written
        if total >= length:
            return total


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

    def __init__(
        self,
        osutil,
        transfer_coordinator,
        io_executor,
        max_buffered_bytes=MAX_DOWNLOAD_BUFFER_BYTES,
    ):
        self._osutil = osutil
        self._transfer_coordinator = transfer_coordinator
        self._io_executor = io_executor
        self._write_receipt_tracker = WriteReceiptTracker()
        if max_buffered_bytes is None:
            self._buffer_limiter = None
        else:
            self._buffer_limiter = DownloadBufferLimiter(max_buffered_bytes)

    @property
    def write_receipt_tracker(self):
        """The tracker recording what the target has provably consumed

        :rtype: WriteReceiptTracker
        :returns: The tracker associated to the download. It can be
            queried at any point of the transfer, including while the
            transfer is still running.
        """
        return self._write_receipt_tracker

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
        if not self._acquire_buffer_capacity(len(data)):
            # The transfer finished (e.g. was cancelled) while waiting
            # for buffer capacity, so the data is no longer needed.
            return
        self._submit_io_write_task(fileobj, data, offset)

    def _submit_io_write_task(self, fileobj, data, offset):
        """Submit an IO write whose buffer capacity is already acquired"""
        self._write_receipt_tracker.note_pending(offset, len(data))
        write_task = self.get_io_write_task(fileobj, data, offset)
        future = self._transfer_coordinator.submit(
            self._io_executor, write_task
        )
        future.add_done_callback(
            FunctionContainer(self._release_buffer_capacity, len(data))
        )

    def _acquire_buffer_capacity(self, byte_count):
        if self._buffer_limiter is None or byte_count <= 0:
            return True
        return self._buffer_limiter.acquire(
            byte_count, should_abort=self._transfer_coordinator.done
        )

    def _release_buffer_capacity(self, byte_count):
        if self._buffer_limiter is not None and byte_count > 0:
            self._buffer_limiter.release(byte_count)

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
                'write_tracker': self._write_receipt_tracker,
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
    def __init__(
        self,
        osutil,
        transfer_coordinator,
        io_executor,
        max_buffered_bytes=MAX_DOWNLOAD_BUFFER_BYTES,
    ):
        super().__init__(
            osutil, transfer_coordinator, io_executor, max_buffered_bytes
        )
        self._final_filename = None
        self._temp_filename = None
        self._temp_fileobj = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return isinstance(download_target, str)

    def get_fileobj_for_io_writes(self, transfer_future):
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
                'write_tracker': self._write_receipt_tracker,
            },
            is_final=True,
        )

    def _get_temp_fileobj(self):
        f = self._get_fileobj_from_filename(self._temp_filename)
        self._transfer_coordinator.add_failure_cleanup(
            self._osutil.remove_file, self._temp_filename
        )
        return f


class DownloadSeekableOutputManager(DownloadOutputManager):
    @classmethod
    def is_compatible(cls, download_target, osutil):
        return seekable(download_target)

    def get_fileobj_for_io_writes(self, transfer_future):
        # Return the fileobj provided to the future.
        return transfer_future.meta.call_args.fileobj

    def get_final_io_task(self):
        # This task will serve the purpose of signaling when all of the io
        # writes have finished so done callbacks can be called.
        return CompleteDownloadNOOPTask(
            transfer_coordinator=self._transfer_coordinator,
            main_kwargs={'write_tracker': self._write_receipt_tracker},
        )


class DownloadNonSeekableOutputManager(DownloadOutputManager):
    def __init__(
        self,
        osutil,
        transfer_coordinator,
        io_executor,
        defer_queue=None,
        max_buffered_bytes=MAX_DOWNLOAD_BUFFER_BYTES,
    ):
        super().__init__(
            osutil, transfer_coordinator, io_executor, max_buffered_bytes
        )
        if defer_queue is None:
            defer_queue = DeferQueue()
        self._defer_queue = defer_queue
        self._io_submit_lock = threading.Lock()

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return hasattr(download_target, 'write')

    def get_download_task_tag(self):
        return IN_MEMORY_DOWNLOAD_TAG

    def get_fileobj_for_io_writes(self, transfer_future):
        return transfer_future.meta.call_args.fileobj

    def get_final_io_task(self):
        return CompleteDownloadNOOPTask(
            transfer_coordinator=self._transfer_coordinator,
            main_kwargs={'write_tracker': self._write_receipt_tracker},
        )

    def queue_file_io_task(self, fileobj, data, offset):
        # Data at or below the offset the defer queue is waiting on is
        # either handed off to be written straight away or discarded as
        # a duplicate, so it always makes progress. The buffer limiter
        # lets such data bypass the limit because blocking it could
        # deadlock the transfer: the buffer may be full of later data
        # that can only be drained once this data arrives. Whether this
        # data is the one the queue is waiting on can change while
        # waiting, so it is evaluated by the limiter itself.
        if not self._acquire_buffer_capacity(len(data), offset):
            # The transfer finished (e.g. was cancelled) while
            # waiting for buffer capacity, so the data is no longer
            # needed.
            return
        with self._io_submit_lock:
            received = len(data)
            buffered_before = getattr(self._defer_queue, 'buffered_bytes', 0)
            writes = self._defer_queue.request_writes(offset, data)
            buffered = (
                getattr(self._defer_queue, 'buffered_bytes', 0)
                - buffered_before
            )
            submitted = 0
            for write in writes:
                logger.debug(
                    "Queueing IO offset %s for fileobj: %s",
                    write['offset'],
                    fileobj,
                )
                self._submit_io_write_task(
                    fileobj, write['data'], write['offset']
                )
                submitted += len(write['data'])
            dropped = received - buffered - submitted
            if dropped > 0:
                # The defer queue discarded data it had already seen
                # (e.g. a retried request resent it). Its buffer
                # capacity is handed back straight away.
                self._release_buffer_capacity(dropped)

    def _acquire_buffer_capacity(self, byte_count, offset=None):
        if self._buffer_limiter is None or byte_count <= 0:
            return True
        may_bypass = None
        if offset is not None:
            defer_queue = self._defer_queue

            def may_bypass():
                return offset <= getattr(defer_queue, 'next_offset', 0)

        return self._buffer_limiter.acquire(
            byte_count,
            should_abort=self._transfer_coordinator.done,
            may_bypass=may_bypass,
        )

    def get_io_write_task(self, fileobj, data, offset):
        return IOStreamingWriteTask(
            self._transfer_coordinator,
            main_kwargs={
                'fileobj': fileobj,
                'data': data,
                'offset': offset,
                'write_tracker': self._write_receipt_tracker,
            },
        )


class DownloadSpecialFilenameOutputManager(DownloadNonSeekableOutputManager):
    def __init__(
        self,
        osutil,
        transfer_coordinator,
        io_executor,
        defer_queue=None,
        max_buffered_bytes=MAX_DOWNLOAD_BUFFER_BYTES,
    ):
        super().__init__(
            osutil,
            transfer_coordinator,
            io_executor,
            defer_queue,
            max_buffered_bytes,
        )
        self._fileobj = None

    @classmethod
    def is_compatible(cls, download_target, osutil):
        return isinstance(download_target, str) and osutil.is_special_file(
            download_target
        )

    def get_fileobj_for_io_writes(self, transfer_future):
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
                'write_tracker': self._write_receipt_tracker,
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
        )(
            osutil,
            self._transfer_coordinator,
            io_executor,
            max_buffered_bytes=getattr(
                config,
                'max_download_buffer_bytes',
                MAX_DOWNLOAD_BUFFER_BYTES,
            ),
        )
        # Expose the tracker's view of what the target has provably
        # consumed so consumers can query it at any point of the
        # transfer, including while the transfer is still running.
        transfer_future.meta.provide_write_receipt_tracker(
            download_output_manager.write_receipt_tracker
        )

        # Skip the HEAD request only when the caller has explicitly opted out
        # of response checksum validation. Otherwise we need the HEAD to
        # obtain the full-object ETag/size for checksum validation.
        if client.meta.config.response_checksum_validation == "when_required":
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
            # If a size was not provided figure out the size for the
            # user.
            transfer_future.meta.provide_transfer_size(
                response['ContentLength']
            )
            # Provide an etag to ensure a stored object is not modified
            # during a multipart download.
            transfer_future.meta.provide_object_etag(response.get('ETag'))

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
            final_task = self._download_output_manager.get_final_io_task()
            self._transfer_coordinator.submit(self._io_executor, final_task)

    def set_task(self, task):
        self._task = task

    def _extract_metadata(self, response):
        content_range = response.get('ContentRange')
        if content_range:
            # Content-Range format: 'bytes 0-8388607/39542919'
            # Extract total size from the part after the slash
            size = int(content_range.split('/')[-1])
        else:
            size = response['ContentLength']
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
        """
        last_exception = None
        for i in range(max_attempts):
            try:
                current_index = start_index
                response = client.get_object(
                    Bucket=bucket, Key=key, **extra_args
                )
                # Store response so callback can extract metadata
                self._response = response

                self._validate_content_range(
                    extra_args.get('Range'),
                    response.get('ContentRange'),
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

    def _validate_content_range(self, requested_range, content_range):
        if not requested_range or not content_range:
            return
        # Unparsed `ContentRange` looks like `bytes 0-8388607/39542919`,
        # where `0-8388607` is the fetched range and `39542919` is
        # the total object size.
        response_range, total_size = content_range.split('/')
        # Parse requested range: `bytes=0-8388607` -> start=0, end=8388607
        req_range_part = requested_range[6:]  # Remove 'bytes='
        if '-' not in req_range_part:
            return
        req_start, req_end = req_range_part.split('-', 1)
        req_start = int(req_start)
        # req_end might be empty for open-ended ranges
        req_end = int(req_end) if req_end else int(total_size) - 1

        # Parse response range: `bytes 0-8388607` -> start=0, end=8388607
        resp_range_part = response_range[6:]  # Remove 'bytes '
        resp_start, resp_end = resp_range_part.split('-', 1)
        resp_start = int(resp_start)
        resp_end = int(resp_end)

        # Validate that response starts where we requested
        if resp_start != req_start:
            raise S3ValidationError(
                f"Response range start `{resp_start}` does not match "
                f"requested start `{req_start}`"
            )

        # Validate that response doesn't exceed what we requested
        if resp_end > req_end:
            raise S3ValidationError(
                f"Response range end `{resp_end}` exceeds "
                f"requested end `{req_end}`"
            )


class ImmediatelyWriteIOGetObjectTask(GetObjectTask):
    """GetObjectTask that immediately writes to the provided file object

    This is useful for downloads where it is known only one thread is
    downloading the object so there is no reason to go through the
    overhead of using an IO queue and executor.
    """

    def _handle_io(self, download_output_manager, fileobj, chunk, index):
        task = download_output_manager.get_io_write_task(fileobj, chunk, index)
        task()


class IOWriteTask(Task):
    def _main(self, fileobj, data, offset, write_tracker=None):
        """Pulls off an io queue to write contents to a file

        :param fileobj: The file handle to write content to
        :param data: The data to write
        :param offset: The offset to write the data to.
        :param write_tracker: An optional WriteReceiptTracker to record
            what the fileobj provably consumed.
        """
        try:
            fileobj.seek(offset)
            _write_all_to_fileobj(
                fileobj, data, write_tracker=write_tracker, offset=offset
            )
        except Exception:
            if write_tracker is not None:
                write_tracker.note_failure(offset, len(data))
            raise


class IOStreamingWriteTask(Task):
    """Task for writing data to a non-seekable stream."""

    def _main(self, fileobj, data, offset=None, write_tracker=None):
        """Write data to a fileobj.

        Data will be written directly to the fileobj without
        any prior seeking.

        :param fileobj: The fileobj to write content to
        :param data: The data to write
        :param offset: The offset the data belongs to. Only used for
            tracking purposes; no seeking is performed.
        :param write_tracker: An optional WriteReceiptTracker to record
            what the fileobj provably consumed.
        """
        try:
            _write_all_to_fileobj(
                fileobj, data, write_tracker=write_tracker, offset=offset
            )
        except Exception:
            if write_tracker is not None and offset is not None:
                write_tracker.note_failure(offset, len(data))
            raise


class IORenameFileTask(Task):
    """A task to rename a temporary file to its final filename

    :param fileobj: The file handle that content was written to.
    :param final_filename: The final name of the file to rename to
        upon completion of writing the contents.
    :param osutil: OS utility
    """

    def _main(self, fileobj, final_filename, osutil, write_tracker=None):
        fileobj.close()
        osutil.rename_file(fileobj.name, final_filename)
        if write_tracker is not None:
            write_tracker.note_closed()


class IOCloseTask(Task):
    """A task to close out a file once the download is complete.

    :param fileobj: The fileobj to close.
    """

    def _main(self, fileobj, write_tracker=None):
        fileobj.close()
        if write_tracker is not None:
            write_tracker.note_closed()


class CompleteDownloadNOOPTask(Task):
    """A NOOP task to serve as an indicator that the download is complete

    Note that the default for is_final is set to True because this should
    always be the last task.
    """

    def __init__(
        self,
        transfer_coordinator,
        main_kwargs=None,
        pending_main_kwargs=None,
        done_callbacks=None,
        is_final=True,
    ):
        super().__init__(
            transfer_coordinator=transfer_coordinator,
            main_kwargs=main_kwargs,
            pending_main_kwargs=pending_main_kwargs,
            done_callbacks=done_callbacks,
            is_final=is_final,
        )

    def _main(self, write_tracker=None):
        if write_tracker is not None:
            write_tracker.note_closed()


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
        self._buffered_bytes = 0

    @property
    def buffered_bytes(self):
        """The number of bytes currently buffered for deferred writes"""
        return self._buffered_bytes

    @property
    def next_offset(self):
        """The next offset the queue needs to make writes contiguous"""
        return self._next_offset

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
                self._buffered_bytes += len(data) - len(queued_data)
                self._pending_offsets[offset] = data
        else:
            heapq.heappush(self._writes, offset)
            self._pending_offsets[offset] = data
            self._buffered_bytes += len(data)
        while self._writes and self._writes[0] == self._next_offset:
            next_write_offset = heapq.heappop(self._writes)
            next_write = self._pending_offsets[next_write_offset]
            writes.append({'offset': next_write_offset, 'data': next_write})
            del self._pending_offsets[next_write_offset]
            self._buffered_bytes -= len(next_write)
            self._next_offset += len(next_write)
        return writes
