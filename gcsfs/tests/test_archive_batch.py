import asyncio
import json

import pytest

from gcsfs.archive_batch import (
    COMPLETE,
    GenerationUnavailableError,
    RangeReadError,
    FAILED,
    PARTIAL,
    PENDING,
    ArchiveBatch,
    ArchiveOrder,
    BoundedReadError,
    ByteRange,
    GenerationIndex,
    GCSRangeSource,
    InMemoryRangeSource,
    PageCursor,
    Submission,
    SubmissionReceipt,
    parse_csv_records,
    render_receipts,
    subtract_ranges,
    union_ranges,
)


def index_for(generation, ranges, scope="X", object_name="archive.bin"):
    return GenerationIndex.from_dict(
        {
            "generation": generation,
            "object": object_name,
            "entries": {
                scope: {"ranges": [[block.start, block.end] for block in ranges]}
            },
        }
    )


def run(coro):
    return asyncio.run(coro)


BODY = b"".join(
    [
        b"id,dept,note\n",
        b"r1,X,alpha\n",
        b"r2,Y,bravo\n",
        b"r3,X,long\nvalue\n",
        b"r4,Y,delta\n",
    ]
)
# Offsets: header 0-10, r1 10-22, r2 22-34, r3 34-45, r4 45-58
X_RANGES = (ByteRange(0, 22), ByteRange(24, 45))
Y_RANGES = (ByteRange(22, 24), ByteRange(45, len(BODY)))


class TestByteRange:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("0-4095", ByteRange(0, 4096)),
            ("0:4096", ByteRange(0, 4096)),
            ((0, 4096), ByteRange(0, 4096)),
            ({"offset": 0, "length": 4096}, ByteRange(0, 4096)),
            ({"start": 0, "end": 4096}, ByteRange(0, 4096)),
            ({"first": 0, "last": 4095}, ByteRange(0, 4096)),
            (ByteRange(0, 4096), ByteRange(0, 4096)),
        ],
    )
    def test_from_value_spellings(self, value, expected):
        assert ByteRange.from_value(value) == expected

    def test_inclusive_http_spelling(self):
        assert ByteRange(0, 4096).to_inclusive() == "bytes=0-4095"

    @pytest.mark.parametrize("value", ["", "", (5, 5), (-1, 4)])
    def test_rejects_empty_or_reversed(self, value):
        with pytest.raises((ValueError, TypeError)):
            if isinstance(value, str):
                ByteRange.from_value(value)
            else:
                ByteRange(*value)

    def test_single_byte_inclusive_string(self):
        assert ByteRange.from_value("1-1") == ByteRange(1, 2)

    def test_union_and_subtract(self):
        merged = union_ranges([ByteRange(0, 4), ByteRange(4, 8), ByteRange(10, 12)])
        assert merged == (ByteRange(0, 8), ByteRange(10, 12))
        assert subtract_ranges([ByteRange(0, 10)], [ByteRange(2, 4)]) == (
            ByteRange(0, 2),
            ByteRange(4, 10),
        )


class TestGenerationIndex:
    def test_requires_generation(self):
        with pytest.raises(ValueError):
            GenerationIndex.from_dict({"entries": {"X": {"ranges": [[0, 1]]}}})

    def test_accepts_inclusive_and_offset_length(self):
        index = GenerationIndex.from_dict(
            {
                "generation": "123",
                "object": "bucket/obj",
                "entries": {
                    "X": {"ranges": ["0-4095", "9000:10000"]},
                    "Y": {"offset": 5000, "length": 4},
                },
            }
        )
        assert index.generation == 123
        assert index.ranges_for("X") == (ByteRange(0, 4096), ByteRange(9000, 10000))
        assert index.ranges_for("Y") == (ByteRange(5000, 5004),)

    def test_coverage(self):
        index = index_for(1, [ByteRange(0, 4), ByteRange(8, 12)])
        assert index.covers([ByteRange(0, 2)])
        assert index.covers([ByteRange(1, 3), ByteRange(8, 12)])
        assert not index.covers([ByteRange(2, 8)])
        assert not index.covers([ByteRange(0, 5)])


class TestCsvRecords:
    def test_complete_records_only(self):
        records = parse_csv_records(
            b"id,note\nr1,alpha\nr2,partial",
            [ByteRange(0, 18), ByteRange(18, 27)],
            {"header": True},
        )
        assert [record.original_id for record in records] == ["r1"]

    def test_quoted_newline_is_one_record(self):
        body = b'id,note\nr1,"spans\nboth"\nr2,end\n'
        records = parse_csv_records(body, [ByteRange(0, len(body))], {"header": True})
        assert [record.original_id for record in records] == ["r1", "r2"]
        assert records[0].ranges == (ByteRange(8, 23),)

    def test_contiguous_ranges_bridge_a_record(self):
        body = b"id,note\nr1,spans\n"
        records = parse_csv_records(
            body,
            [ByteRange(0, 17)],
            {"header": True},
        )
        assert [record.original_id for record in records] == ["r1"]

    def test_contiguous_split_without_trailing_newline_needs_end_marker(self):
        body = b"id,note\nr1,spans"
        records = parse_csv_records(
            body,
            [ByteRange(0, 12), ByteRange(12, 16)],
            {"header": True},
        )
        assert records == []
        records = parse_csv_records(
            body,
            [ByteRange(0, 12), ByteRange(12, 16)],
            {"header": True, "complete_through_end": True},
        )
        assert [record.original_id for record in records] == ["r1"]

    def test_gap_is_never_bridged(self):
        # Bytes 22-24 belong to another department.  Joining across the gap
        # would turn the tail of r1 plus the head of r2/r3 into a fabricated
        # record.  The inner segment's leading fragment is therefore dropped.
        records = parse_csv_records(
            BODY,
            X_RANGES,
            {"header": True, "continuation_starts": (24,)},
        )
        # [24, 45) begins at the start of r2's line and is contiguous, so r2
        # is a real record; nothing may span the 22-24 gap.
        assert [record.original_id for record in records] == ["r2"]

    def test_header_in_separate_segment_still_works(self):
        # The header at [0, 8) and data at [8, 16) are adjacent; a caller that
        # reads both can still use the header for column names.
        body = b"id,note\nr1,a\nr2,b\n"
        records = parse_csv_records(
            body,
            [ByteRange(0, 8), ByteRange(8, len(body))],
            {"header": True},
        )
        assert [record.original_id for record in records] == ["r1", "r2"]


class TestReceipts:
    def test_round_trip(self):
        receipt = SubmissionReceipt(
            submission_id="s1",
            object_name="archive.bin",
            requested_generation=9,
            status=COMPLETE,
            index_generation=9,
            body_generation=9,
            confirmed_ranges=(ByteRange(0, 4),),
            confirmed_record_ids=("r1",),
            record_count=1,
            scope="X",
        )
        restored = SubmissionReceipt.from_dict(receipt.to_dict())
        assert restored == receipt

    def test_document_lists_generations_ranges_and_unresolved(self):
        receipts = [
            SubmissionReceipt(
                submission_id="ok",
                object_name="a",
                requested_generation=2,
                status=COMPLETE,
                index_generation=2,
                body_generation=2,
                confirmed_ranges=(ByteRange(0, 4),),
            ),
            SubmissionReceipt(
                submission_id="wait",
                object_name="b",
                requested_generation=3,
                status=PENDING,
                index_generation=2,
                reason="index_generation_mismatch",
            ),
        ]
        document = render_receipts(receipts)
        assert document["unresolved"] == ["wait"]
        assert document["objects"]["a"]["read_generations"] == [2]
        assert document["objects"]["a"]["confirmed_ranges"] == [
            {"offset": 0, "length": 4}
        ]
        assert document["objects"]["b"]["index_generations"] == [2]


class TestBatch:
    def test_absent_index_is_pending_not_empty(self):
        source = InMemoryRangeSource({7: BODY})
        batch = ArchiveBatch(source, index=None)
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == PENDING
        assert receipt.reason == "index_missing"
        assert receipt.confirmed_record_ids == ()
        assert source.requests == []

    def test_stale_index_keeps_new_generation_pending(self):
        source = InMemoryRangeSource({7: BODY, 8: BODY})
        batch = ArchiveBatch(source, index=index_for(6, X_RANGES))
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == PENDING
        assert receipt.reason == "index_generation_mismatch"
        assert receipt.index_generation == 6
        assert receipt.requested_generation == 7
        assert "generation 6" in receipt.note
        assert source.requests == []

    def test_matching_index_with_no_ranges_is_zero_records(self):
        source = InMemoryRangeSource({7: BODY})
        batch = ArchiveBatch(source, index=index_for(7, (), scope="X"))
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == COMPLETE
        assert receipt.reason == "no_matching_records"
        assert receipt.record_count == 0
        assert source.requests == []

    def test_budget_and_bounded_requests(self):
        source = InMemoryRangeSource({7: BODY})
        batch = ArchiveBatch(
            source, index=index_for(7, X_RANGES), byte_budget=32 * 1024
        )
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == COMPLETE
        requested = [block for _, blocks in source.requests for block in blocks]
        assert sum(block.length for block in requested) == sum(
            block.length for block in X_RANGES
        )
        assert batch.bytes_requested <= 32 * 1024

    def test_big_body_only_reads_two_4k_ranges(self):
        big = bytearray(b"x" * (64 * 1024 * 1024))
        big[0:20] = b"id,dept,note\nr1,X,a\n"
        blocks = (ByteRange(0, 20), ByteRange(40, 60))
        source = InMemoryRangeSource({11: bytes(big)})
        batch = ArchiveBatch(
            source, index=index_for(11, blocks), byte_budget=32 * 1024
        )
        receipt = run(
            batch.submit(
                Submission(
                    "s1", "archive.bin", 11, scope="X", csv_options={"header": True}
                )
            )
        )
        assert receipt.status == COMPLETE
        assert receipt.confirmed_ranges == blocks
        assert batch.bytes_requested == 40

    def test_second_object_in_same_round(self):
        source = InMemoryRangeSource({7: BODY}, object_name="archive.bin")
        batch = ArchiveBatch(
            source, index=index_for(7, X_RANGES, object_name="archive.bin")
        )
        batch.attach_index(
            index_for(3, (ByteRange(0, 18),), object_name="other.bin")
        )
        first = run(
            batch.submit(
                Submission(
                    "s1",
                    "archive.bin",
                    7,
                    scope="X",
                    csv_options={"header": True},
                )
            )
        )
        assert first.status == COMPLETE
        assert batch.index_for("other.bin").generation == 3

    def test_server_ignoring_range_is_bounded_read_failure(self):
        source = InMemoryRangeSource({7: BODY}, ignore_range=True)
        batch = ArchiveBatch(source, index=index_for(7, X_RANGES))
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == FAILED
        assert receipt.reason == "bounded_read_failed"
        assert receipt.confirmed_record_ids == ()
        assert receipt.confirmed_ranges == ()
        assert receipt.body_generation is None

    def test_over_budget_read_is_not_started(self):
        source = InMemoryRangeSource({7: BODY})
        batch = ArchiveBatch(source, index=index_for(7, X_RANGES), byte_budget=10)
        receipt = run(
            batch.submit(
                Submission(
                "s1", "archive.bin", 7, scope="X", csv_options={"header": True}
            )
            )
        )
        assert receipt.status == FAILED
        assert receipt.reason == "range_unavailable"
        assert source.requests == []


class TestOrders:
    def test_record_and_handover_delivery_orders(self):
        body = b"id,dept,note\nr1,X,a\nr2,X,b\n"
        source = InMemoryRangeSource({1: body})
        index = GenerationIndex.from_dict(
            {
                "generation": 1,
                "object": "archive.bin",
                "entries": {"X": {"ranges": [[0, len(body)]]}},
            }
        )
        batch = ArchiveBatch(source, index=index)
        record_order = ArchiveOrder(
            "o1",
            Submission(
                "o1", "archive.bin", 1, scope="X", csv_options={"header": True}
            ),
            delivery="record",
            claim="shared",
        )
        handover_order = ArchiveOrder(
            "o2",
            Submission(
                "o2", "archive.bin", 1, scope="X", csv_options={"header": True}
            ),
            delivery="handover",
            original_ids=("r2", "r1"),
            claim="shared-other",
        )
        records, _ = run(batch.submit_order(record_order))
        assert [record.original_id for record in records] == ["r1", "r2"]
        records, _ = run(batch.submit_order(handover_order))
        assert [record.original_id for record in records] == ["r2", "r1"]

    def test_two_orders_do_not_double_claim_same_range(self):
        body = b"id,dept,note\nr1,X,a\nr2,X,b\n"
        source = InMemoryRangeSource({1: body})
        index = GenerationIndex.from_dict(
            {
                "generation": 1,
                "object": "archive.bin",
                "entries": {"X": {"ranges": [[0, len(body)]]}},
            }
        )
        batch = ArchiveBatch(source, index=index)
        first = ArchiveOrder(
            "o1",
            Submission(
                "o1", "archive.bin", 1, scope="X", csv_options={"header": True}
            ),
            delivery="record",
            claim="same",
        )
        second = ArchiveOrder(
            "o2",
            Submission(
                "o2", "archive.bin", 1, scope="X", csv_options={"header": True}
            ),
            delivery="record",
            claim="same",
        )
        first_records, _ = run(batch.submit_order(first))
        second_records, _ = run(batch.submit_order(second))
        assert [record.original_id for record in first_records] == ["r1", "r2"]
        assert second_records == []

    def test_paging_continues_at_next_range(self):
        body = b"id,dept,note\nr1,X,a\nr2,X,b\nr3,X,c\n"
        source = InMemoryRangeSource({1: body})
        index = GenerationIndex.from_dict(
            {
                "generation": 1,
                "object": "archive.bin",
                "entries": {"X": {"ranges": [[0, len(body)]]}},
            }
        )
        batch = ArchiveBatch(source, index=index)
        order = ArchiveOrder(
            "o1",
            Submission(
                "o1", "archive.bin", 1, scope="X", csv_options={"header": True}
            ),
            delivery="record",
        )
        first, receipt = run(batch.submit_order(order, max_records=1))
        assert [record.original_id for record in first] == ["r1"]
        assert receipt.status == PARTIAL
        cursor = PageCursor.from_dict(receipt.metadata["cursor"])
        second, receipt = run(batch.submit_order(order, cursor=cursor, max_records=1))
        assert [record.original_id for record in second] == ["r2"]
        assert receipt.status == PARTIAL
        cursor = PageCursor.from_dict(receipt.metadata["cursor"])
        third, receipt = run(batch.submit_order(order, cursor=cursor))
        assert [record.original_id for record in third] == ["r3"]
        assert receipt.status == COMPLETE

    def test_handover_missing_ids_stay_pending(self):
        body = b"id,dept,note\nr1,X,a\n"
        source = InMemoryRangeSource({1: body})
        index = GenerationIndex.from_dict(
            {
                "generation": 1,
                "object": "archive.bin",
                "entries": {"X": {"ranges": [[0, len(body)]]}},
            }
        )
        batch = ArchiveBatch(source, index=index)
        order = ArchiveOrder(
            "o1",
            Submission(
                "o1",
                "archive.bin",
                1,
                scope="X",
                original_ids=("r1", "r2"),
                csv_options={"header": True},
            ),
            delivery="handover",
            original_ids=("r1", "r2"),
        )
        records, receipt = run(batch.submit_order(order))
        assert [record.original_id for record in records] == ["r1"]
        assert receipt.status == PENDING
        assert receipt.reason == "missing_original_ids"


class TestLateArrival:
    def test_second_half_brings_record_but_not_duplicate(self):
        body = b'id,note\nr1,a\nr2,"spans\nboth"\n'
        split = body.index(b"both")
        first_half = (ByteRange(0, split),)
        second_half = (ByteRange(split, len(body)),)
        source = InMemoryRangeSource({5: body})
        index = index_for(5, first_half)
        batch = ArchiveBatch(source, index=index)
        submission = Submission(
            "s1", "archive.bin", 5, scope="X", csv_options={"header": True}
        )
        receipt = run(batch.submit(submission))
        assert receipt.status == COMPLETE
        assert receipt.confirmed_record_ids == ("r1",)

        # The second segment arrives in a later round with the same generation.
        source2 = InMemoryRangeSource({5: body})
        index2 = index_for(5, first_half + second_half)
        batch2 = ArchiveBatch(source2, index=index2)
        receipt2 = run(batch2.submit(replace_submission(submission)))
        assert receipt2.status == COMPLETE
        assert receipt2.confirmed_record_ids == ("r1", "r2")

    def test_other_department_receipt_does_not_hide_second_half(self):
        body = b"id,dept,note\nr1,X,a\nr2,Y,b\nr3,X,c\n"
        # Each boundary falls on a line boundary, so each department has
        # independently confirmable records.
        source = InMemoryRangeSource({2: body})
        x_index = GenerationIndex.from_dict(
            {
                "generation": 2,
                "object": "archive.bin",
                "entries": {
                    "X": {"ranges": [[0, 20], [27, len(body)]]},
                    "Y": {"ranges": [[20, 27]]},
                },
            }
        )
        batch = ArchiveBatch(source, index=x_index)
        x_receipt = run(
            batch.submit(
                Submission(
                    "x", "archive.bin", 2, scope="X", csv_options={"header": True}
                )
            )
        )
        y_receipt = run(
            batch.submit(
                Submission(
                    "y", "archive.bin", 2, scope="Y", csv_options={"header": True}
                )
            )
        )
        assert x_receipt.status == COMPLETE
        assert y_receipt.status == COMPLETE
        assert y_receipt.confirmed_record_ids == ("r2",)


def replace_submission(submission):
    return Submission(
        submission_id=submission.submission_id,
        object_name=submission.object_name,
        generation=submission.generation,
        scope=submission.scope,
        ranges=submission.ranges,
        original_ids=submission.original_ids,
        csv_options=submission.csv_options,
    )


class _FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.body_reads = 0

    async def read(self):
        self.body_reads += 1
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def get(self, url, headers=None, params=None):
        self.requests.append((url, headers, params))
        return self.response


class _FakeFS:
    _location = "https://example"
    requester_pays = False
    project = "project"

    def __init__(self, response):
        self.response = response
        self.session = _FakeSession(response)

    def split_path(self, path):
        return "bucket", "obj", None

    def _get_headers(self, headers):
        return dict(headers)

    def _get_params(self, params):
        return dict(params)

    async def _set_session(self):
        return self.session


class TestGCSRangeSource:
    def test_bounded_200_never_reads_body(self):
        response = _FakeResponse(200, b"whole 64 MiB object")
        fs = _FakeFS(response)
        source = GCSRangeSource(fs, "bucket/obj", 1)
        with pytest.raises(BoundedReadError):
            run(source.read_ranges(1, [ByteRange(0, 4)]))
        assert response.body_reads == 0
        assert fs.session.requests[0][1]["Range"] == "bytes=0-3"

    def test_partial_content_is_accepted(self):
        response = _FakeResponse(206, b"abcd")
        source = GCSRangeSource(_FakeFS(response), "bucket/obj", 1)
        chunks = run(source.read_ranges(1, [ByteRange(0, 4)]))
        assert chunks[0].data == b"abcd"

    def test_partial_content_wrong_generation_is_rejected(self):
        response = _FakeResponse(206, b"abcd", {"x-goog-generation": "2"})
        source = GCSRangeSource(_FakeFS(response), "bucket/obj", 1)
        with pytest.raises(GenerationUnavailableError):
            run(source.read_ranges(1, [ByteRange(0, 4)]))

    def test_short_partial_response_is_rejected(self):
        response = _FakeResponse(206, b"ab")
        source = GCSRangeSource(_FakeFS(response), "bucket/obj", 1)
        with pytest.raises(RangeReadError):
            run(source.read_ranges(1, [ByteRange(0, 4)]))


class TestMultipleObjectsInOneRound:
    def test_two_indexed_files_are_processed_in_one_round(self):
        body_a = b"id,dept,n\nr1,X,a\n"
        body_b = b"id,dept,n\nr2,Y,b\n"
        sources = {
            "a.bin": InMemoryRangeSource({3: body_a}, object_name="a.bin"),
            "b.bin": InMemoryRangeSource({4: body_b}, object_name="b.bin"),
        }

        class MultiSource:
            async def read_ranges(self, generation, ranges):
                name = "a.bin" if generation == 3 else "b.bin"
                return await sources[name].read_ranges(generation, ranges)

            async def info(self):
                return {}

        batch = ArchiveBatch(MultiSource(), index=None)
        batch.attach_index(
            GenerationIndex.from_dict(
                {
                    "generation": 3,
                    "object": "a.bin",
                    "entries": {"X": {"ranges": [[0, len(body_a)]]}},
                }
            )
        )
        batch.attach_index(
            GenerationIndex.from_dict(
                {
                    "generation": 4,
                    "object": "b.bin",
                    "entries": {"Y": {"ranges": [[0, len(body_b)]]}},
                }
            )
        )
        receipts = run(
            batch.submit_many(
                [
                    Submission(
                        "a", "a.bin", 3, scope="X", csv_options={"header": True}
                    ),
                    Submission(
                        "b", "b.bin", 4, scope="Y", csv_options={"header": True}
                    ),
                ]
            )
        )
        assert [receipt.status for receipt in receipts] == [COMPLETE, COMPLETE]
        assert receipts[0].confirmed_record_ids == ("r1",)
        assert receipts[1].confirmed_record_ids == ("r2",)
        document = batch.document()
        assert set(document["objects"]) == {"a.bin", "b.bin"}

    def test_mismatched_object_index_does_not_leak_scope_ranges(self):
        body = b"id,dept,n\nr1,X,a\n"
        batch = ArchiveBatch(InMemoryRangeSource({1: body}), index=None)
        batch.attach_index(
            GenerationIndex.from_dict(
                {
                    "generation": 1,
                    "object": "other.bin",
                    "entries": {"X": {"ranges": [[0, len(body)]]}},
                }
            )
        )
        receipt = run(
            batch.submit(
                Submission(
                    "s", "archive.bin", 1, scope="X", csv_options={"header": True}
                )
            )
        )
        assert receipt.status == PENDING
        assert receipt.reason == "index_missing"


class TestReceiptPerObject:
    def test_same_object_round_reports_both_generations(self):
        batch = ArchiveBatch(InMemoryRangeSource({1: BODY}), index=None)
        batch.attach_index(index_for(1, X_RANGES, object_name="a.bin"))
        batch.attach_index(index_for(2, (ByteRange(0, 10),), object_name="b.bin"))
        run(
            batch.submit_many(
                [
                    Submission(
                        "a", "a.bin", 1, scope="X", csv_options={"header": True}
                    ),
                    Submission(
                        "b", "b.bin", 3, scope="Y", csv_options={"header": True}
                    ),
                ]
            )
        )
        document = batch.document()
        assert document["objects"]["a.bin"]["read_generations"] == [1]
        assert document["objects"]["b.bin"]["index_generations"] == [2]
        assert document["objects"]["b.bin"]["unresolved"] == ["b"]
        assert document["unresolved"] == ["b"]


class TestOrderDocumentRoundTrip:
    def test_two_issuances_keep_own_ids_and_orders_after_reopen(self):
        body = b"id,dept,note\nr1,X,a\nr2,X,b\n"
        source = InMemoryRangeSource({1: body})
        index = GenerationIndex.from_dict(
            {
                "generation": 1,
                "object": "archive.bin",
                "entries": {"X": {"ranges": [[0, len(body)]]}},
            }
        )
        order_a = ArchiveOrder(
            "A",
            Submission("A", "archive.bin", 1, scope="X", csv_options={"header": True}),
            delivery="record",
            claim="shared",
        )
        order_b = ArchiveOrder(
            "B",
            Submission("B", "archive.bin", 1, scope="X", csv_options={"header": True}),
            delivery="handover",
            original_ids=("r2", "r1"),
            claim="shared-b",
            created_at="2026-12-12T00:00:00Z",
        )
        document_a = json.loads(json.dumps(order_a.to_dict()))
        document_b = json.loads(json.dumps(order_b.to_dict()))
        reopened_a = ArchiveOrder.from_dict(document_a)
        reopened_b = ArchiveOrder.from_dict(document_b)
        assert reopened_a.original_ids is None
        assert reopened_a.delivery == "record"
        assert reopened_b.original_ids == ("r2", "r1")
        assert reopened_b.created_at == "2026-12-12T00:00:00Z"
        assert reopened_b.submission.csv_options == {"header": True}

        batch = ArchiveBatch(source, index=index)
        records_a, _ = run(batch.submit_order(reopened_a))
        records_b, _ = run(batch.submit_order(reopened_b))
        assert [record.original_id for record in records_a] == ["r1", "r2"]
        assert [record.original_id for record in records_b] == ["r2", "r1"]
