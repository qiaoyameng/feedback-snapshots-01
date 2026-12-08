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
"""End-to-end upload regressions driven through the real TransferManager.

These tests deliberately avoid the botocore ``Stubber`` for the wire
interaction: ``Stubber`` short-circuits at ``before-call`` and therefore never
exercises botocore's retry loop or its ``reset_stream()`` rewind.  Instead a
server double is installed on ``before-send`` so every request, retries
included, flows through the real signing/serialization/retry machinery and the
request body is physically opened and read back exactly as a real HTTP send
would.

Three independently observable byte quantities are kept apart so a regression
in one cannot be masked by another:

* ``source_fetch_bytes`` - bytes pulled out of the *user's source* (an OS file
  handle).  Rewinding a seekable source re-reads the same source bytes; a
  forward-only device must never be asked for them twice.
* ``request_reread_bytes`` - bytes drained from a *request body* on any attempt
  after the first attempt for a given request identity.  This is a request
  body re-read of an already dispatched piece, not a fresh source fetch.
* ``net_progress`` - the sum of application facing ``on_progress`` callbacks.
  Rewinds cancel themselves out, so this equals the object size exactly.
"""
import hashlib
import io
import os
import shutil
import tempfile
import threading
import tracemalloc
import unittest
import xml.etree.ElementTree as ET
from unittest import mock
from urllib.parse import parse_qs, urlparse

import botocore.session
from botocore.awsrequest import AWSResponse
from botocore.client import Config
from botocore.exceptions import ClientError
from botocore.httpchecksum import AwsChunkedWrapper

from s3transfer.manager import TransferConfig, TransferManager
from s3transfer.subscribers import BaseSubscriber
from s3transfer.upload import ChunksizeAdjuster
from s3transfer.utils import OSUtils
from tests import (
    NonSeekableReader,
    skip_if_using_serial_implementation,
)

MB = 1024 * 1024
S3_XML_NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
MEMORY_BUDGET = 48 * MB
INTERNAL_ERROR = (
    b"<Error><Code>InternalError</Code>"
    b"<Message>scripted failure</Message></Error>"
)


class _RawResponse:
    """Minimal raw HTTP stream consumed by botocore's response parser."""

    def __init__(self, data=b""):
        self._data = data

    def stream(self, **kwargs):
        return iter([self._data])

    def read(self, amount=-1):
        return self._data


def _http_response(status_code, body=b"", headers=None):
    return AWSResponse(None, status_code, headers or {}, _RawResponse(body))


def _unwrap_body(body):
    """Return the s3transfer body behind a botocore chunked wrapper.

    The server double reads object bytes through the unwrapped
    ``ReadFileChunk`` while botocore still owns and drives the outer
    ``AwsChunkedWrapper`` (including its ``seek(0)`` rewind on retry).
    """
    if isinstance(body, AwsChunkedWrapper):
        return body._raw
    return body


class ReadLedger:
    """Accounts for the three distinct byte notions in the module docstring."""

    def __init__(self):
        self.source_fetch_bytes = 0
        self.request_wire_bytes = 0
        self.request_reread_bytes = 0

    def record_source_fetch(self, amount):
        self.source_fetch_bytes += amount

    def record_drain(self, attempt, amount):
        self.request_wire_bytes += amount
        if attempt > 1:
            # A later attempt re-sends a piece already dispatched once.
            self.request_reread_bytes += amount


class _CountingFile:
    """File handle wrapper counting bytes leaving the physical source."""

    def __init__(self, fileobj, ledger):
        self._fileobj = fileobj
        self._ledger = ledger

    def read(self, amount=-1):
        data = self._fileobj.read(amount)
        self._ledger.record_source_fetch(len(data))
        return data

    def seek(self, where, whence=0):
        return self._fileobj.seek(where, whence)

    def tell(self):
        return self._fileobj.tell()

    def close(self):
        return self._fileobj.close()

    def fileno(self):
        return self._fileobj.fileno()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class CountingOSUtils(OSUtils):
    """OS utility whose opened handles feed a shared :class:`ReadLedger`."""

    def __init__(self, ledger):
        super().__init__()
        self._ledger = ledger

    def open(self, filename, mode):
        return _CountingFile(super().open(filename, mode), self._ledger)


class OneWayDevice(io.RawIOBase):
    """A non-seekable, cannot-reread device stream.

    ``read`` honors the caller's requested size (assembling it from smaller
    physical device blocks), which is the contract a real device adapter must
    provide for multipart threshold detection to work.  Every consumed byte is
    gone for good: seeking raises and there is no buffer to replay.
    """

    def __init__(self, total_size, device_block=3):
        super().__init__()
        self._remaining = total_size
        self._device_block = device_block
        self._position = 0
        self.device_block_reads = 0
        self.bytes_produced = 0
        self.close_count = 0

    def readable(self):
        return True

    def seekable(self):
        return False

    def writable(self):
        return False

    def write(self, data):
        raise io.UnsupportedOperation("write")

    def seek(self, *args, **kwargs):
        raise io.UnsupportedOperation("device stream cannot seek")

    def read(self, amount=-1):
        if self._remaining <= 0:
            return b""
        if amount is None or amount < 0:
            amount = self._remaining
        chunks = []
        needed = amount
        while needed > 0 and self._remaining > 0:
            take = min(needed, self._device_block, self._remaining)
            chunks.append(
                bytes((self._position + i) % 256 for i in range(take))
            )
            self._position += take
            self._remaining -= take
            self.bytes_produced += take
            self.device_block_reads += 1
            needed -= take
        return b"".join(chunks)

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def close(self):
        self.close_count += 1
        super().close()


class NetProgressSubscriber(BaseSubscriber):
    """Records only the application facing (net) progress events."""

    def __init__(self):
        self.net_progress = 0
        self.calls = []

    def on_progress(self, future, bytes_transferred, **kwargs):
        self.net_progress += bytes_transferred
        self.calls.append(bytes_transferred)


class S3ServerDouble:
    """Deterministic S3 endpoint driven entirely from ``before-send``.

    Real part bytes are stored keyed by ``(upload_id, part_number)`` so an
    upload can be reassembled and compared byte-for-byte against its source.
    Failures, partial reads and generation scoped ETags are scripted via
    hooks.  Every body read (full or partial) is funneled through the ledger.
    """

    def __init__(self, ledger, hooks=None, hash_parts=False):
        self.ledger = ledger
        self.hooks = hooks or {}
        # When True, part bytes are hashed and discarded instead of retained so
        # a very large object can be verified end-to-end without buffering it.
        self.hash_parts = hash_parts
        self._upload_seq = 0
        self._attempts = {}
        self.upload_ids = []
        self.aborted_upload_ids = []
        self.completed = []  # (upload_id, [(part_number, etag), ...])
        self.stored_parts = {}  # upload_id -> {part_number: bytes}
        self.part_sizes = {}  # upload_id -> {part_number: int}
        self.part_digests = {}  # upload_id -> {part_number: sha256 hex}
        self._handlers = {
            "CreateMultipartUpload": self._on_create,
            "UploadPart": self._on_upload_part,
            "CompleteMultipartUpload": self._on_complete,
            "AbortMultipartUpload": self._on_abort,
            "PutObject": self._on_put_object,
        }

    def register(self, client):
        events = client.meta.events
        for operation, handler in self._handlers.items():
            events.register(
                f"before-send.s3.{operation}",
                self._make_handler(handler),
            )

    def _make_handler(self, handler):
        def _handler(request, **kwargs):
            return handler(request)

        return _handler

    def _query(self, request):
        return parse_qs(urlparse(request.url).query)

    def _next_attempt(self, identity):
        attempt = self._attempts.get(identity, 0) + 1
        self._attempts[identity] = attempt
        return attempt

    def attempts_for(self, identity):
        return self._attempts.get(identity, 0)

    def _make_consume(self, identity, attempt, body):
        def consume(amount=None):
            rfc = _unwrap_body(body)
            if amount is None:
                amount = len(rfc)
            data = rfc.read(amount)
            self.ledger.record_drain(attempt, len(data))
            return data

        return consume

    def _on_create(self, request):
        self._upload_seq += 1
        upload_id = f"upload-{self._upload_seq}"
        self.upload_ids.append(upload_id)
        self.stored_parts[upload_id] = {}
        self.part_sizes[upload_id] = {}
        self.part_digests[upload_id] = {}
        xml = (
            "<InitiateMultipartUploadResult>"
            f"<Bucket>b</Bucket><Key>k</Key>"
            f"<UploadId>{upload_id}</UploadId>"
            "</InitiateMultipartUploadResult>"
        ).encode()
        return _http_response(200, xml)

    def _on_upload_part(self, request):
        query = self._query(request)
        upload_id = query["uploadId"][0]
        part_number = int(query["partNumber"][0])
        identity = (upload_id, part_number)
        attempt = self._next_attempt(identity)
        consume = self._make_consume(identity, attempt, request.body)

        hook = self.hooks.get("upload_part")
        if hook is not None:
            decision = hook(upload_id, part_number, attempt, consume, request)
            if decision is not None:
                return decision

        if self.hash_parts:
            # Stream the part to the digest in bounded blocks so concurrent
            # parts never force the whole object into memory.
            part_size = self._hash_part(
                upload_id, part_number, attempt, request.body
            )
        else:
            data = consume()
            self.stored_parts[upload_id][part_number] = data
            part_size = len(data)
        self.part_sizes[upload_id][part_number] = part_size
        # The ETag embeds the generation so a stale same-number receipt from an
        # older upload generation can never be mistaken for a fresh receipt.
        etag = f'"etag-{upload_id}-part{part_number}-attempt{attempt}"'
        return _http_response(200, b"", {"ETag": etag})

    def _hash_part(self, upload_id, part_number, attempt, body):
        rfc = _unwrap_body(body)
        digest = hashlib.sha256()
        total = 0
        while True:
            block = rfc.read(MB)
            if not block:
                break
            self.ledger.record_drain(attempt, len(block))
            digest.update(block)
            total += len(block)
        self.part_digests[upload_id][part_number] = digest.hexdigest()
        # Only the size is returned; the bytes themselves are not retained.
        return total

    def total_stored_size(self, upload_id):
        return sum(self.part_sizes.get(upload_id, {}).values())

    def _on_put_object(self, request):
        identity = ("put", self._upload_seq)
        attempt = self._next_attempt(identity)
        consume = self._make_consume(identity, attempt, request.body)

        hook = self.hooks.get("put_object")
        if hook is not None:
            decision = hook(attempt, consume, request)
            if decision is not None:
                return decision

        consume()
        return _http_response(200, b"", {"ETag": '"put-etag"'})

    def _on_complete(self, request):
        upload_id = self._query(request)["uploadId"][0]
        body = request.body
        xml = body.read() if hasattr(body, "read") else body
        root = ET.fromstring(xml)
        parts = []
        for node in root.findall(".//s:Part", S3_XML_NS):
            number = int(node.find("s:PartNumber", S3_XML_NS).text)
            etag = node.find("s:ETag", S3_XML_NS).text
            parts.append((number, etag))
        self.completed.append((upload_id, parts))
        return _http_response(
            200,
            b"<CompleteMultipartUploadResult></CompleteMultipartUploadResult>",
        )

    def _on_abort(self, request):
        upload_id = self._query(request)["uploadId"][0]
        self.aborted_upload_ids.append(upload_id)
        return _http_response(204, b"")

    def reassemble(self, upload_id):
        parts = self.stored_parts[upload_id]
        return b"".join(parts[number] for number in sorted(parts))


class _BaseRealUploadTest:
    """Builds a client wired to a real-retry ``before-send`` server."""

    def setUp(self):
        self._managers = []
        self.tempdir = tempfile.mkdtemp()
        # Match the functional suite: allow tiny chunks instead of 5 MiB.
        self._adjuster_patch = mock.patch(
            "s3transfer.upload.ChunksizeAdjuster",
            lambda: ChunksizeAdjuster(min_size=1),
        )
        self._adjuster_patch.start()

    def tearDown(self):
        for manager in self._managers:
            manager.shutdown()
        self._adjuster_patch.stop()
        shutil.rmtree(self.tempdir)

    def make_client(self, retries=None):
        kwargs = {}
        if retries is not None:
            kwargs["config"] = Config(retries=retries)
        session = botocore.session.get_session()
        return session.create_client(
            "s3",
            "us-west-2",
            aws_access_key_id="foo",
            aws_secret_access_key="bar",
            **kwargs,
        )

    def make_manager(self, client, config=None, osutil=None):
        manager = TransferManager(client, config or TransferConfig(), osutil)
        self._managers.append(manager)
        return manager

    def write_file(self, name, data):
        path = os.path.join(self.tempdir, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def make_sparse_file(self, name, size):
        path = os.path.join(self.tempdir, name)
        with open(path, "wb") as handle:
            handle.truncate(size)
            # A recognizable tail so reassembly proves the final bytes move.
            handle.seek(size - 4)
            handle.write(b"END!")
        return path


class TestMultipartThresholdAndTail(_BaseRealUploadTest, unittest.TestCase):
    def _upload(self, total, threshold, chunk):
        ledger = ReadLedger()
        client = self.make_client()
        server = S3ServerDouble(ledger)
        server.register(client)
        device = OneWayDevice(total)
        config = TransferConfig(
            max_request_concurrency=1,
            multipart_threshold=threshold,
            multipart_chunksize=chunk,
        )
        manager = self.make_manager(client, config)
        manager.upload(device, "bucket", "key").result()
        return device, server, ledger

    def test_below_threshold_uses_single_put(self):
        device, server, ledger = self._upload(total=9, threshold=10, chunk=4)
        self.assertEqual(server.upload_ids, [])
        self.assertEqual(server.completed, [])
        self.assertEqual(device.bytes_produced, 9)
        self.assertEqual(ledger.request_reread_bytes, 0)

    def test_at_threshold_switches_to_multipart(self):
        device, server, _ledger = self._upload(total=10, threshold=10, chunk=4)
        self.assertEqual(len(server.upload_ids), 1)
        upload_id = server.upload_ids[0]
        self.assertEqual(
            {n: len(p) for n, p in server.stored_parts[upload_id].items()},
            {1: 4, 2: 4, 3: 2},
        )
        self.assertEqual(
            server.reassemble(upload_id),
            bytes(i % 256 for i in range(10)),
        )

    def test_above_threshold_keeps_short_final_part(self):
        device, server, _ledger = self._upload(total=11, threshold=10, chunk=4)
        upload_id = server.upload_ids[0]
        sizes = sorted(len(p) for p in server.stored_parts[upload_id].values())
        self.assertEqual(sizes, [3, 4, 4])
        self.assertEqual(
            server.reassemble(upload_id),
            bytes(i % 256 for i in range(11)),
        )
        self.assertEqual(device.bytes_produced, 11)
        # The 3-byte device blocks (a short-tail batch) are individually read:
        # more underlying device reads than multipart parts, with no re-fetch.
        self.assertGreater(device.device_block_reads, len(sizes))


class TestSeekedHandle(_BaseRealUploadTest, unittest.TestCase):
    def test_upload_starts_at_current_handle_cursor(self):
        content = bytes(range(50))
        path = self.write_file("seeked", content)
        offset = 7
        ledger = ReadLedger()
        client = self.make_client()
        server = S3ServerDouble(ledger)
        server.register(client)
        with open(path, "rb") as handle:
            handle.seek(offset)
            manager = self.make_manager(
                client,
                TransferConfig(
                    max_request_concurrency=1,
                    multipart_threshold=16,
                    multipart_chunksize=16,
                ),
            )
            manager.upload(handle, "bucket", "key").result()
        upload_id = server.upload_ids[0]
        self.assertEqual(server.reassemble(upload_id), content[offset:])
        # Every logical byte crossed the wire exactly once.
        self.assertEqual(ledger.request_wire_bytes, len(content) - offset)
        self.assertEqual(ledger.request_reread_bytes, 0)


class TestMidStreamRetryRewind(_BaseRealUploadTest, unittest.TestCase):
    """A server that reads partway into a part then fails must rewind it."""

    def test_part_is_rewound_and_reassembled_without_double_progress(self):
        chunk = 4
        content = bytes((i * 13) % 256 for i in range(12))
        path = self.write_file("retry", content)
        ledger = ReadLedger()
        client = self.make_client(
            retries={"mode": "standard", "max_attempts": 3}
        )
        server = S3ServerDouble(ledger)
        failed = set()

        def fail_part_one_once(
            upload_id, part_number, attempt, consume, request
        ):
            if part_number != 1 or part_number in failed:
                return None
            # First attempt: read across the part boundary, then fail.
            consume(len(_unwrap_body(request.body)) // 2)
            failed.add(part_number)
            return _http_response(500, INTERNAL_ERROR)

        server.hooks["upload_part"] = fail_part_one_once
        server.register(client)
        subscriber = NetProgressSubscriber()
        manager = self.make_manager(
            client,
            TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=chunk,
                multipart_chunksize=chunk,
            ),
            CountingOSUtils(ledger),
        )
        manager.upload(
            path, "bucket", "key", subscribers=[subscriber]
        ).result()

        upload_id = server.upload_ids[0]
        # The full part was stored on the retry and the object reassembles.
        self.assertEqual(server.reassemble(upload_id), content)
        # Part 1 had two server attempts; only the full retry is a re-read.
        self.assertEqual(server.attempts_for((upload_id, 1)), 2)
        self.assertEqual(ledger.request_reread_bytes, chunk)
        # The seekable source served part 1 twice: a half read (2 bytes) on the
        # failed attempt followed by the full 4 bytes on the rewind, while each
        # other part was sourced once. The only extra source bytes beyond a
        # clean single pass are the re-read half.
        self.assertEqual(
            ledger.source_fetch_bytes, len(content) + chunk // 2
        )
        # Application progress counts each logical byte once, never the rewind.
        self.assertEqual(subscriber.net_progress, len(content))


class TestNonSeekableRetryDoesNotRefetchDevice(
    _BaseRealUploadTest, unittest.TestCase
):
    def test_buffered_part_retries_without_touching_device_again(self):
        total = 10
        chunk = 4
        device = OneWayDevice(total, device_block=3)
        ledger = ReadLedger()
        client = self.make_client(
            retries={"mode": "standard", "max_attempts": 3}
        )
        server = S3ServerDouble(ledger)
        failed = set()

        def fail_part_two_once(
            upload_id, part_number, attempt, consume, request
        ):
            if part_number != 2 or part_number in failed:
                return None
            consume(len(_unwrap_body(request.body)) // 2)
            failed.add(part_number)
            return _http_response(500, INTERNAL_ERROR)

        server.hooks["upload_part"] = fail_part_two_once
        server.register(client)
        manager = self.make_manager(
            client,
            TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=total,
                multipart_chunksize=chunk,
            ),
        )
        manager.upload(device, "bucket", "key").result()

        upload_id = server.upload_ids[0]
        self.assertEqual(
            server.reassemble(upload_id),
            bytes(i % 256 for i in range(total)),
        )
        # The retry re-read the in-memory request body, never the device.
        self.assertEqual(device.bytes_produced, total)
        self.assertEqual(ledger.request_reread_bytes, chunk)
        self.assertEqual(ledger.source_fetch_bytes, 0)
        # The retry happened while the device was still open: the manager does
        # not own the user's stream, so it has not been closed at completion.
        self.assertFalse(device.closed)
        self.assertEqual(device.close_count, 0)
        # And the device was drained through its small physical blocks rather
        # than one giant read, while still emitting every byte a single time.
        self.assertGreater(device.device_block_reads, total // 4)
        device.close()
        self.assertTrue(device.closed)


class TestRetriesExhaustedAbortsAndNewGenerationCompletes(
    _BaseRealUploadTest, unittest.TestCase
):
    def test_abort_then_fresh_upload_uses_its_own_receipts(self):
        first = self.write_file("first", bytes(range(10)))
        second = self.write_file(
            "second", bytes((i + 99) % 256 for i in range(10))
        )
        ledger = ReadLedger()
        client = self.make_client(
            retries={"mode": "standard", "max_attempts": 2}
        )
        server = S3ServerDouble(ledger)

        def always_fail_first_part(
            upload_id, part_number, attempt, consume, request
        ):
            if upload_id != "upload-1" or part_number != 1:
                return None
            consume()
            return _http_response(
                500, b"<Error><Code>SlowDown</Code></Error>"
            )

        server.hooks["upload_part"] = always_fail_first_part
        server.register(client)
        config = TransferConfig(
            max_request_concurrency=1,
            multipart_threshold=4,
            multipart_chunksize=4,
        )
        manager = self.make_manager(client, config)

        with self.assertRaises(ClientError):
            manager.upload(first, "bucket", "key").result()

        # A brand new upload generation completes and references only its own
        # same-numbered receipts, never a stale receipt from generation one.
        manager.upload(second, "bucket", "key").result()

        self.assertEqual(server.upload_ids, ["upload-1", "upload-2"])
        self.assertEqual(server.aborted_upload_ids, ["upload-1"])
        completed_two = [
            parts for uid, parts in server.completed if uid == "upload-2"
        ][0]
        self.assertTrue(
            all("upload-2" in etag for _number, etag in completed_two)
        )
        self.assertFalse(
            any("upload-1" in etag for _number, etag in completed_two)
        )
        self.assertEqual(
            server.reassemble("upload-2"),
            bytes((i + 99) % 256 for i in range(10)),
        )


class TestRetriedPartSelectsLatestReceipt(
    _BaseRealUploadTest, unittest.TestCase
):
    def test_completion_uses_successful_receipt_for_part_number(self):
        chunk = 4
        content = bytes(range(8))
        path = self.write_file("receipts", content)
        ledger = ReadLedger()
        client = self.make_client(
            retries={"mode": "standard", "max_attempts": 3}
        )
        server = S3ServerDouble(ledger)
        failed = set()

        def stale_then_fresh(
            upload_id, part_number, attempt, consume, request
        ):
            if part_number != 1 or part_number in failed:
                return None
            consume()
            failed.add(part_number)
            return _http_response(500, INTERNAL_ERROR)

        server.hooks["upload_part"] = stale_then_fresh
        server.register(client)
        manager = self.make_manager(
            client,
            TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=chunk,
                multipart_chunksize=chunk,
            ),
        )
        manager.upload(path, "bucket", "key").result()
        upload_id = server.upload_ids[0]
        completed = dict(server.completed[0][1])
        # Exactly one receipt per part number, and it is the successful one.
        self.assertEqual(sorted(completed), [1, 2])
        self.assertIn("attempt2", completed[1])
        self.assertEqual(server.reassemble(upload_id), content)


class TestMissingPhysicalArtifact(_BaseRealUploadTest, unittest.TestCase):
    def test_missing_file_fails_before_any_request_completes(self):
        path = os.path.join(self.tempdir, "does-not-exist")
        client = self.make_client()
        server = S3ServerDouble(ReadLedger())
        server.register(client)
        manager = self.make_manager(client)
        with self.assertRaises(FileNotFoundError):
            manager.upload(path, "bucket", "key").result()
        self.assertEqual(server.upload_ids, [])
        self.assertEqual(server.completed, [])
        self.assertEqual(server.aborted_upload_ids, [])


class TestLargeBodyReadOnceWithConcurrentGeneration(
    _BaseRealUploadTest, unittest.TestCase
):
    @skip_if_using_serial_implementation(
        "Parking a retry while another generation uploads needs threads"
    )
    def test_160mib_body_read_once_under_memory_budget(self):
        large_size = 160 * MB
        chunk_size = 8 * MB
        expected_parts = large_size // chunk_size
        small_size = 16
        small_chunk = 8
        large_path = self.make_sparse_file("large", large_size)
        small_data = bytes(range(small_size))
        small_path = self.write_file("small", small_data)

        large_ledger = ReadLedger()
        small_ledger = ReadLedger()
        large_client = self.make_client()
        small_client = self.make_client()
        # The large server only hashes parts (never retains them) so the full
        # 160 MiB object can be verified without buffering it in the test.
        large_server = S3ServerDouble(large_ledger, hash_parts=True)
        small_server = S3ServerDouble(small_ledger)

        parked = threading.Event()
        release = threading.Event()
        large_progress = threading.Event()
        small_attempt = {"count": 0}

        def park_small_part_retry(
            upload_id, part_number, part_attempt, consume, request
        ):
            if part_number != 1:
                return None
            small_attempt["count"] += 1
            if part_attempt == 1:
                # Fully dispatch the first piece, then fail the response.
                consume()
                return _http_response(500, INTERNAL_ERROR)
            # The fallback parks while holding the dispatched piece and makes
            # no further progress until released. Returning None afterwards
            # lets the normal flow read and store the rewound part.
            parked.set()
            release.wait(10)
            return None

        def mark_large_progress(
            upload_id, part_number, part_attempt, consume, request
        ):
            if part_number >= 3:
                large_progress.set()
            return None

        small_server.hooks["upload_part"] = park_small_part_retry
        large_server.hooks["upload_part"] = mark_large_progress
        small_server.register(small_client)
        large_server.register(large_client)

        small_manager = self.make_manager(
            small_client,
            TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=small_chunk,
                multipart_chunksize=small_chunk,
            ),
            CountingOSUtils(small_ledger),
        )
        large_manager = self.make_manager(
            large_client,
            TransferConfig(
                max_request_concurrency=4,
                multipart_chunksize=chunk_size,
            ),
            CountingOSUtils(large_ledger),
        )

        tracemalloc.start(10)
        baseline_current, baseline_peak = tracemalloc.get_traced_memory()
        try:
            # First park the small object's fallback retry ...
            small_future = small_manager.upload(
                small_path, "bucket", "small"
            )
            self.assertTrue(parked.wait(10), "fallback retry never parked")

            # ... then drive the full 160 MiB object through in one pass while
            # that fallback is parked holding an already sent piece.
            large_future = large_manager.upload(
                large_path, "bucket", "large"
            )
            self.assertTrue(
                large_progress.wait(10),
                "large object never requested new parts while retry parked",
            )

            # Release the parked fallback; both generations now finish.
            release.set()
            large_future.result()
            small_future.result()
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        large_id = large_server.upload_ids[0]
        # The entire 160 MiB body left its source exactly once, in 20 parts.
        self.assertEqual(large_ledger.source_fetch_bytes, large_size)
        self.assertEqual(large_ledger.request_reread_bytes, 0)
        self.assertEqual(
            len(large_server.part_sizes[large_id]), expected_parts
        )
        self.assertEqual(
            large_server.total_stored_size(large_id), large_size
        )
        # End-to-end content check: independently re-read the sparse file by
        # region and confirm every stored part digest matches, proving the full
        # object moved correctly without the test ever buffering it.
        with open(large_path, "rb") as handle:
            for number in range(1, expected_parts + 1):
                expected = hashlib.sha256(
                    handle.read(chunk_size)
                ).hexdigest()
                self.assertEqual(
                    large_server.part_digests[large_id][number],
                    expected,
                    f"part {number} content mismatch",
                )

        # The small object completed and reassembles correctly. Its seekable
        # source was physically re-read on the rewind (24 source bytes for a
        # 16 byte object), which is distinct from the 8 byte request re-read.
        small_id = small_server.upload_ids[0]
        self.assertEqual(
            small_server.reassemble(small_id), small_data
        )
        self.assertEqual(small_ledger.request_reread_bytes, small_chunk)
        self.assertGreater(
            small_ledger.source_fetch_bytes, small_size
        )
        # Fixtures + server doubles + acceptance stay inside the 48 MiB budget.
        self.assertLess(peak - baseline_peak, MEMORY_BUDGET)
        self.assertLess(current - baseline_current, MEMORY_BUDGET)


class TestNormalObjectsStillComplete(_BaseRealUploadTest, unittest.TestCase):
    def test_small_put_and_large_multipart_both_round_trip(self):
        small = self.write_file("small", b"small")
        big = self.write_file("big", bytes((i * 3) % 256 for i in range(20)))

        ledger = ReadLedger()
        client = self.make_client()
        server = S3ServerDouble(ledger)
        server.register(client)
        subscriber = NetProgressSubscriber()
        manager = self.make_manager(
            client,
            TransferConfig(
                max_request_concurrency=1,
                multipart_threshold=8,
                multipart_chunksize=8,
            ),
            CountingOSUtils(ledger),
        )

        manager.upload(small, "bucket", "small").result()
        manager.upload(
            big, "bucket", "big", subscribers=[subscriber]
        ).result()

        # Only the big object is multipart; the small one is a single Put.
        self.assertEqual(server.upload_ids, ["upload-1"])
        upload_id = server.upload_ids[0]
        self.assertEqual(
            server.reassemble(upload_id),
            bytes((i * 3) % 256 for i in range(20)),
        )
        self.assertEqual(ledger.request_reread_bytes, 0)
        # Net progress reflects only the multipart object's logical bytes.
        self.assertEqual(subscriber.net_progress, 20)

    def test_non_seekable_reader_is_accepted(self):
        content = b"plain non seekable bytes"
        ledger = ReadLedger()
        client = self.make_client()
        server = S3ServerDouble(ledger)
        server.register(client)
        manager = self.make_manager(client)
        manager.upload(
            NonSeekableReader(content), "bucket", "key"
        ).result()
        self.assertEqual(ledger.request_reread_bytes, 0)
        self.assertEqual(ledger.request_wire_bytes, len(content))


if __name__ == "__main__":
    unittest.main()
