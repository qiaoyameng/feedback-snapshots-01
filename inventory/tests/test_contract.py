"""Unit tests for the inventory contract value types."""

from __future__ import annotations

import pytest

from bson.timestamp import Timestamp
from inventory.contract import (
    ByteReport,
    ConsistencyStatus,
    OpBytes,
    VersionToken,
)

pytestmark = pytest.mark.default


def test_version_token_handle_round_trip_cluster_time() -> None:
    token = VersionToken(timestamp=Timestamp(1_796_800_000, 42), origin="server-atClusterTime")
    handle = token.encode()
    assert handle.startswith("invv1.")
    restored = VersionToken.decode(handle)
    assert restored.timestamp is not None
    assert (restored.timestamp.time, restored.timestamp.inc) == (1_796_800_000, 42)
    assert token.same_version(restored)
    assert token.same_version(handle)


def test_version_token_memory_sequence_round_trip() -> None:
    token = VersionToken(sequence=123, origin="memory-mvcc")
    restored = VersionToken.decode(token.encode())
    assert restored.sequence == 123
    assert token.is_proven()
    assert restored.same_version(token)


def test_version_token_rejects_foreign_handle() -> None:
    with pytest.raises(ValueError):
        VersionToken.decode("not-an-inventory-handle")


def test_version_token_distinguishes_versions() -> None:
    first = VersionToken(timestamp=Timestamp(100, 1))
    second = VersionToken(timestamp=Timestamp(100, 2))
    later_second = VersionToken(timestamp=Timestamp(101, 1))
    assert first.same_version(Timestamp(100, 1) and VersionToken(timestamp=Timestamp(100, 1)))
    assert not first.same_version(second)
    assert not first.same_version(later_second)
    assert not first.same_version(None)


def test_consistency_status_values_are_distinct() -> None:
    assert ConsistencyStatus.CONSISTENT.value == "consistent"
    assert ConsistencyStatus.EMPTY.value == "empty"
    assert ConsistencyStatus.EVIDENCE_UNAVAILABLE.value == "evidence_unavailable"
    assert len({status.value for status in ConsistencyStatus}) == 3


def test_byte_report_aggregation_and_ratio() -> None:
    narrow = ByteReport(
        records=[
            OpBytes(
                label="p1", request_bytes=10, response_bytes=100, decoded_bytes=90, documents=5
            ),
            OpBytes(
                label="p2", request_bytes=10, response_bytes=100, decoded_bytes=90, documents=5
            ),
        ]
    )
    baseline = ByteReport(
        records=[OpBytes(label="full", request_bytes=50, response_bytes=1_000, decoded_bytes=1_000)]
    )
    assert narrow.request_bytes == 20
    assert narrow.response_bytes == 200
    assert narrow.decoded_bytes == 180
    assert narrow.document_count == 10
    assert narrow.read_and_decoded_bytes == 380
    assert baseline.read_and_decoded_bytes == 2_000
    ratio = ByteReport.ratio(narrow, baseline)
    assert ratio == pytest.approx(0.19)
    assert ratio < 0.2


def test_byte_report_ratio_requires_positive_baseline() -> None:
    with pytest.raises(ValueError):
        ByteReport.ratio(ByteReport(), ByteReport())


def test_op_bytes_dict_shape() -> None:
    record = OpBytes(label="count", request_bytes=40, response_bytes=24)
    assert record.as_dict() == {
        "label": "count",
        "request_bytes": 40,
        "response_bytes": 24,
        "decoded_bytes": 0,
        "read_and_decoded_bytes": 24,
        "documents": 0,
    }
