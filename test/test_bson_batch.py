# Copyright 2025-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the BSON batch auditing tools in :mod:`bson.batch`."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from io import BytesIO

sys.path[0:0] = [""]

from bson import decode_all, encode
from bson.batch import (
    MAX_WINDOW_BYTES,
    BSONBatch,
    BSONBatchArchive,
    BSONBatchRecord,
    ConfirmedRecord,
    audit_batches,
    open_bson_file,
    scan_bson_stream,
)
from bson.errors import InvalidBSON, InvalidBSONDocument, TruncatedBSONStream
from bson.raw_bson import DEFAULT_RAW_BSON_OPTIONS, RawBSONDocument
from test import UnitTest

_DOCS = [
    {"_id": 0, "kind": "normal", "payload": "a"},
    {"_id": 1, "kind": "normal", "payload": "bb"},
    {"_id": 2, "kind": "rejected", "payload": "ccc"},
    {"_id": 3, "kind": "normal", "payload": "dddd"},
]


def _stream(docs=None):
    return b"".join(encode(doc) for doc in (docs or _DOCS))


def _corrupt_element(data: bytes) -> bytes:
    """Return a complete, correctly framed document with an invalid element."""
    corrupted = bytearray(data)
    corrupted[4] = 0x77  # Unknown BSON element type byte.
    return bytes(corrupted)


class TestBSONBatchRecord(UnitTest):
    def test_frame_offsets_and_sizes(self):
        stream = _stream()
        batch = BSONBatch(stream)
        records = batch.frame()
        self.assertEqual([record.index for record in records], [0, 1, 2, 3])
        offset = 0
        for record, doc in zip(records, _DOCS, strict=True):
            self.assertEqual(record.offset, offset)
            self.assertEqual(record.size, len(encode(doc)))
            self.assertEqual(record.raw, encode(doc))
            offset += record.size
        self.assertEqual(offset, len(stream))

    def test_empty_stream(self):
        self.assertEqual(list(scan_bson_stream(b"")), [])
        self.assertEqual(len(BSONBatch(b"")), 0)

    def test_buffer_types(self):
        stream = _stream()
        for payload in (stream, bytearray(stream), memoryview(stream)):
            with self.subTest(payload=type(payload).__name__):
                records = BSONBatch(payload).frame()
                self.assertEqual([record.decode() for record in records], _DOCS)

    def test_lazy_decode_and_field_access(self):
        records = BSONBatch(_stream()).frame()
        record = records[2]
        self.assertEqual(record["kind"], "rejected")
        self.assertEqual(record.get("payload"), "ccc")
        self.assertEqual(record.get("missing", "fallback"), "fallback")
        self.assertIsNone(record.get("missing"))
        self.assertIn("kind", record)
        self.assertNotIn("missing", record)
        with self.assertRaises(KeyError):
            record["missing"]
        self.assertEqual(record.decode(), _DOCS[2])
        # The decoded document is cached and reused.
        self.assertIs(record.decode(), record.decode())

    def test_raw_bson_codec_options(self):
        batch = BSONBatch(_stream(), DEFAULT_RAW_BSON_OPTIONS)
        record = batch.frame()[1]
        self.assertIsInstance(record.decode(), RawBSONDocument)
        self.assertEqual(record["payload"], "bb")

    def test_repr(self):
        record = BSONBatch(_stream()).frame()[0]
        self.assertEqual(repr(record), f"BSONBatchRecord(index=0, offset=0, size={record.size})")


class TestBSONBatchErrors(UnitTest):
    def test_truncated_tail_keeps_complete_records(self):
        stream = _stream()
        for cut in (1, 4, len(encode(_DOCS[-1])) - 1):
            truncated = stream[:-cut]
            with self.subTest(cut=cut):
                batch = BSONBatch(truncated)
                with self.assertRaises(TruncatedBSONStream) as ctx:
                    batch.frame()
                self.assertIsInstance(ctx.exception, InvalidBSON)
                complete = ctx.exception.records
                self.assertEqual(len(complete), len(_DOCS) - 1)
                self.assertEqual([record.index for record in complete], [0, 1, 2])
                self.assertEqual([record.decode() for record in complete], _DOCS[:-1])

    def test_scan_stream_truncation(self):
        stream = _stream()
        generator = scan_bson_stream(stream[:-2])
        first = next(generator)
        self.assertEqual(first.index, 0)
        with self.assertRaises(TruncatedBSONStream) as ctx:
            list(generator)
        self.assertEqual(len(ctx.exception.records), 3)

    def test_truncated_tail_shorter_than_size_prefix(self):
        stream = _stream() + b"\x00\x00"
        with self.assertRaisesRegex(TruncatedBSONStream, "not enough data for a BSON document"):
            list(scan_bson_stream(stream))

    def test_invalid_message_size_and_bad_eoo(self):
        with self.assertRaisesRegex(InvalidBSON, "invalid message size"):
            list(scan_bson_stream(b"\x04\x00\x00\x00\x00"))
        bad_eoo = bytearray(encode({"a": 1}))
        bad_eoo[-1] = 1
        with self.assertRaisesRegex(InvalidBSON, "bad eoo"):
            list(scan_bson_stream(bytes(bad_eoo)))

    def test_complete_document_with_invalid_contents(self):
        corrupted = _corrupt_element(encode({"a": 1}))
        stream = encode({"ok": 1}) + corrupted
        good, bad = BSONBatch(stream).frame()
        self.assertEqual(good.decode(), {"ok": 1})
        with self.assertRaises(InvalidBSONDocument) as ctx:
            bad.decode()
        self.assertIs(ctx.exception.record, bad)
        self.assertIsInstance(ctx.exception, InvalidBSON)
        with self.assertRaises(InvalidBSONDocument):
            bad.get("a")
        with self.assertRaises(InvalidBSONDocument):
            bad["a"]

    def test_truncation_distinct_from_business_rejection(self):
        corrupted_batch = encode({"ok": 1}) + _corrupt_element(encode({"a": 1}))
        truncated_batch = _stream()[:-3]
        results = list(
            audit_batches(
                [("truncated", truncated_batch), ("rejected", corrupted_batch), ("good", _stream())]
            )
        )
        self.assertEqual([result.label for result in results], ["truncated", "rejected", "good"])
        self.assertIsNotNone(results[0].truncation)
        self.assertIsNone(results[0].invalid_document)
        self.assertEqual(len(results[0].records), 3)
        self.assertIsNone(results[1].truncation)
        with self.assertRaises(InvalidBSONDocument):
            results[1].records[1].decode()
        self.assertIsNone(results[2].truncation)
        self.assertEqual([record.decode() for record in results[2].records], _DOCS)

    def test_validate_reports_invalid_record(self):
        corrupted = encode({"ok": 1}) + _corrupt_element(encode({"a": 1}))
        with self.assertRaises(InvalidBSONDocument):
            BSONBatch(corrupted).validate()
        self.assertEqual([record.decode() for record in BSONBatch(_stream()).validate()], _DOCS)


class TestRecordFilter(UnitTest):
    def test_filter_selects_records(self):
        records = list(
            scan_bson_stream(_stream(), record_filter=lambda record: record["kind"] == "normal")
        )
        self.assertEqual([record.index for record in records], [0, 1, 3])

    def test_filter_runs_during_file_scan(self):
        stream = _stream()
        records = list(
            open_bson_file(
                BytesIO(stream), record_filter=lambda record: record.index == 2, max_window_bytes=20
            )
        )
        self.assertEqual([record.index for record in records], [2])
        self.assertEqual(records[0].decode(), _DOCS[2])


class TestSelectiveReads(UnitTest):
    def test_selected_records_only_touch_their_spans(self):
        docs = [{"_id": index, "pad": "p" * 4096} for index in range(12)]
        stream = b"".join(encode(doc) for doc in docs)
        batch = BSONBatch(stream)
        picked = batch.records([2, 9])
        self.assertEqual([record.index for record in picked], [2, 9])
        self.assertEqual([record.decode() for record in picked], [docs[2], docs[9]])
        # Framing reads each size/terminator, plus only two full documents.
        framing_cost = 5 * len(docs)
        expected_cap = framing_cost + len(encode(docs[2])) + len(encode(docs[9]))
        self.assertLessEqual(batch.read_bytes, expected_cap)
        self.assertLess(batch.read_bytes, len(stream) // 4)

    def test_unknown_index_raises(self):
        batch = BSONBatch(_stream())
        with self.assertRaises(IndexError):
            batch.records([4])
        with self.assertRaises(IndexError):
            batch.records([-1])

    def test_indexing_and_iteration(self):
        batch = BSONBatch(_stream())
        self.assertEqual(batch[2].decode(), _DOCS[2])
        self.assertEqual([record.index for record in batch], [0, 1, 2, 3])

    def test_read_amplification_under_quarter_across_batches(self):
        # Model the deployment shape: a dozen return batches, only a few
        # designated positions audited in each.
        batches = [
            b"".join(encode({"_id": index, "pad": "p" * 2048}) for index in range(20))
            for _ in range(12)
        ]
        total_bytes = 0
        read_bytes = 0
        for payload in batches:
            batch = BSONBatch(payload)
            total_bytes += len(payload)
            picked = batch.records([3, 14])
            self.assertEqual(len(picked), 2)
            read_bytes += batch.read_bytes
        self.assertLess(read_bytes, total_bytes // 4)


class _MaxReadSizeFile:
    """Binary file wrapper that records the largest single read request."""

    def __init__(self, stream: bytes) -> None:
        self._stream = BytesIO(stream)
        self.max_read = 0

    def read(self, size: int = -1) -> bytes:
        self.max_read = max(self.max_read, size)
        return self._stream.read(size)


class TestOpenBsonFile(UnitTest):
    def test_windows_smaller_than_documents(self):
        docs = [{"_id": index, "pad": "p" * 100} for index in range(6)]
        stream = b"".join(encode(doc) for doc in docs)
        first_size = len(encode(docs[0]))
        for window in (7, first_size - 1, first_size + 3, len(stream) + 100):
            with self.subTest(window=window):
                records = list(open_bson_file(BytesIO(stream), max_window_bytes=window))
                self.assertEqual([record.index for record in records], list(range(6)))
                self.assertEqual(
                    [record.offset for record in records][1:],
                    [sum(len(encode(d)) for d in docs[:i]) for i in range(1, 6)],
                )
                self.assertEqual([record.decode() for record in records], docs)

    def test_records_keep_their_bytes_after_iteration(self):
        stream = _stream()
        records = list(open_bson_file(BytesIO(stream), max_window_bytes=13))
        self.assertEqual([record.decode() for record in records], _DOCS)

    def test_truncated_file_yields_then_raises(self):
        stream = _stream()
        records = []
        with self.assertRaises(TruncatedBSONStream):
            records.extend(open_bson_file(BytesIO(stream[:-2]), max_window_bytes=11))
        self.assertEqual(len(records), 3)
        self.assertEqual([record.decode() for record in records], _DOCS[:3])

    def test_invalid_window_size(self):
        with self.assertRaises(ValueError):
            list(open_bson_file(BytesIO(_stream()), max_window_bytes=4))

    def test_default_window_is_64_mib(self):
        self.assertEqual(MAX_WINDOW_BYTES, 64 * 1024 * 1024)

    def test_no_read_exceeds_the_window(self):
        docs = [{"_id": index, "pad": "p" * 300} for index in range(10)]
        stream = b"".join(encode(doc) for doc in docs)
        window = 128
        tracked = _MaxReadSizeFile(stream)
        records = list(open_bson_file(tracked, max_window_bytes=window))
        self.assertEqual([record.decode() for record in records], docs)
        self.assertLessEqual(tracked.max_read, window)

    def test_default_window_caps_a_large_file(self):
        docs = [{"_id": index, "pad": "p" * 100} for index in range(50)]
        tracked = _MaxReadSizeFile(b"".join(encode(doc) for doc in docs))
        records = list(open_bson_file(tracked))
        self.assertEqual(len(records), len(docs))
        self.assertLessEqual(tracked.max_read, MAX_WINDOW_BYTES)


class TestBSONBatchArchive(UnitTest):
    def setUp(self) -> None:
        self.first_batch = encode({"ok": 1}) + _corrupt_element(encode({"a": 1}))
        self.second_batch = _stream()
        self.archive = BSONBatchArchive()
        self.first = self.archive.ingest_batch(self.first_batch, path="first.bson")
        self.second = self.archive.ingest_batch(self.second_batch, path="second.bson")

    def test_ingest_is_idempotent(self):
        self.assertIs(self.archive.ingest_batch(self.first_batch), self.first)
        self.assertEqual(len(self.archive.batches), 2)
        self.assertEqual(len(self.first.batch_id), 32)
        self.assertEqual(self.first.batch_id, bytes.fromhex(self.first.batch_id_hex))

    def test_origin_confirmed_once(self):
        confirmed = self.archive.confirm(
            self.first.batch_id, 0, "receipt-0", error="business-reject"
        )
        self.assertIsInstance(confirmed, ConfirmedRecord)
        self.assertEqual(confirmed.origin, (self.first.batch_id, 0))
        self.assertEqual(confirmed.receipt, "receipt-0")
        self.assertEqual(confirmed.offset, self.first[0].offset)
        self.assertEqual(confirmed.size, self.first[0].size)
        # Re-confirming the same origin is idempotent.
        self.assertIs(self.archive.confirm(self.first.batch_id, 0, "receipt-0"), confirmed)
        self.assertEqual(len(self.archive.confirmed), 1)
        with self.assertRaises(ValueError):
            self.archive.confirm(self.first.batch_id, 0, "receipt-rewrite")

    def test_same_document_in_another_batch_is_a_distinct_origin(self):
        first_origin = self.archive.confirm(self.first.batch_id, 0, "receipt-a")
        # The second batch's index 0 is a different document but lives in a
        # different physical batch, so it gets its own confirmation.
        second_origin = self.archive.confirm(self.second.batch_id, 0, "receipt-b")
        self.assertNotEqual(first_origin.origin, second_origin.origin)
        self.assertEqual(self.archive.get_record(*second_origin.origin).decode(), _DOCS[0])
        with self.assertRaises(KeyError):
            self.archive.get_record(b"\x00" * 32, 0)

    def test_confirmation_points_at_the_physical_record(self):
        self.archive.confirm(self.first.batch_id, 1, "receipt-x", error="bad-payload")
        record = self.archive.get_record(self.first.batch_id, 1)
        with self.assertRaises(InvalidBSONDocument):
            record.decode()
        confirmed = self.archive.confirmed[(self.first.batch_id, 1)]
        self.assertEqual(confirmed.error, "bad-payload")
        self.assertEqual(confirmed.size, record.size)

    def test_save_and_load_restart(self):
        self.archive.confirm(self.first.batch_id, 0, "receipt-0")
        self.archive.confirm(self.second.batch_id, 2, "receipt-2")
        with tempfile.TemporaryDirectory() as directory:
            first_path = os.path.join(directory, "first.bson")
            second_path = os.path.join(directory, "second.bson")
            with open(first_path, "wb") as handle:
                handle.write(self.first_batch)
            with open(second_path, "wb") as handle:
                handle.write(self.second_batch)
            journal = os.path.join(directory, "archive.jsonl")
            self.archive.save(journal)
            restarted = BSONBatchArchive.load(journal)
            self.assertEqual(len(restarted.confirmed), 2)
            key = (self.first.batch_id, 0)
            self.assertEqual(restarted.confirmed[key].receipt, "receipt-0")
            self.assertEqual(restarted.get_record(self.second.batch_id, 2).decode(), _DOCS[2])
            # Loading again never duplicates an origin.
            reloaded = BSONBatchArchive.load(journal)
            self.assertEqual(len(reloaded.confirmed), 2)

    def test_load_rejects_tampered_batch(self):
        self.archive.confirm(self.first.batch_id, 0, "receipt-0")
        with tempfile.TemporaryDirectory() as directory:
            first_path = os.path.join(directory, "first.bson")
            with open(first_path, "wb") as handle:
                handle.write(self.first_batch)
            journal = os.path.join(directory, "archive.jsonl")
            self.archive.save(journal)
            with open(first_path, "wb") as handle:
                handle.write(self.first_batch + b"\x00")
            with self.assertRaises(InvalidBSON):
                BSONBatchArchive.load(journal)

    def test_framing_matches_decode_all(self):
        self.assertEqual(
            [record.decode() for record in BSONBatch(self.second_batch).frame()],
            decode_all(self.second_batch),
        )


if __name__ == "__main__":
    unittest.main()
