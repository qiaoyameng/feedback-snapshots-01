"""Tests for command-monitoring byte extraction in the Mongo adapter.

These build real PyMongo monitoring event objects (no socket) to verify the
adapter pairs started/succeeded events by request id and derives the actual
command/reply BSON sizes and decoded batch document bytes.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

import bson
from bson.timestamp import Timestamp
from inventory.mongo_port import PyMongoReadPort
from pymongo.monitoring import CommandStartedEvent, CommandSucceededEvent

pytestmark = pytest.mark.default

ADDRESS = ("127.0.0.1", 27017)


def _port() -> PyMongoReadPort:
    return PyMongoReadPort.__new__(PyMongoReadPort)


def _started(command: dict, request_id: int) -> CommandStartedEvent:
    return CommandStartedEvent(command, "commerce", request_id, ADDRESS, None)


def _succeeded(reply: dict, command_name: str, request_id: int) -> CommandSucceededEvent:
    return CommandSucceededEvent(
        timedelta(microseconds=120), reply, command_name, request_id, ADDRESS, None
    )


def test_find_events_produce_wire_and_decoded_byte_counts() -> None:
    documents = [
        {"_id": "p1", "title": "a", "body": "X" * 100},
        {"_id": "p2", "title": "b", "body": "Y" * 100},
    ]
    command = {
        "find": "products",
        "filter": {"shop_id": "s"},
        "sort": [["sort_rank", 1], ["_id", 1]],
        "projection": {"_id": 1, "title": 1},
        "skip": 0,
        "limit": 2,
        "lsid": {"id": bson.Binary(b"session")},
    }
    reply = {
        "ok": 1.0,
        "cursor": {"id": 0, "ns": "commerce.products", "firstBatch": documents},
        "atClusterTime": Timestamp(1_700_000_000, 1),
    }
    events = [
        ("started", _started(command, 7)),
        ("succeeded", _succeeded(reply, "find", 7)),
    ]

    record = _port()._bytes_from_events(
        "preview-page-1",
        events,
        fallback_request=0,
        fallback_decoded=0,
        fallback_documents=0,
    )

    assert record.request_bytes == len(bson.encode(command))
    assert record.response_bytes == len(bson.encode(reply))
    assert record.decoded_bytes == sum(len(bson.encode(doc)) for doc in documents)
    assert record.documents == 2


def test_count_event_has_no_decoded_documents() -> None:
    command = {"count": "products", "query": {"shop_id": "s"}, "lsid": {"id": bson.Binary(b"s")}}
    reply = {"ok": 1.0, "n": 7, "atClusterTime": Timestamp(1_700_000_000, 1)}
    events = [
        ("started", _started(command, 8)),
        ("succeeded", _succeeded(reply, "count", 8)),
    ]

    record = _port()._bytes_from_events(
        "exact-count",
        events,
        fallback_request=0,
        fallback_decoded=0,
        fallback_documents=0,
    )

    assert record.request_bytes == len(bson.encode(command))
    assert record.response_bytes == len(bson.encode(reply))
    assert record.decoded_bytes == 0
    assert record.documents == 0


def test_getmore_batches_are_counted() -> None:
    first_batch = [{"_id": "a"}]
    next_batch = [{"_id": "b"}, {"_id": "c"}]
    find_reply = {"ok": 1.0, "cursor": {"id": 123, "firstBatch": first_batch}}
    get_more_reply = {"ok": 1.0, "cursor": {"id": 123, "nextBatch": next_batch}}
    events = [
        ("started", _started({"find": "products"}, 9)),
        ("succeeded", _succeeded(find_reply, "find", 9)),
        ("started", _started({"getMore": 123, "collection": "products"}, 10)),
        ("succeeded", _succeeded(get_more_reply, "getMore", 10)),
    ]

    record = _port()._bytes_from_events(
        "preview-page-2",
        events,
        fallback_request=0,
        fallback_decoded=0,
        fallback_documents=0,
    )

    assert record.documents == 3
    assert record.decoded_bytes == sum(len(bson.encode(doc)) for doc in [*first_batch, *next_batch])
    assert record.response_bytes == len(bson.encode(find_reply)) + len(bson.encode(get_more_reply))


def test_unrelated_monitoring_commands_are_ignored() -> None:
    hello_reply = {"ok": 1.0, "ismaster": True, "maxWireVersion": 17}
    events = [
        ("started", _started({"hello": 1}, 1)),
        ("succeeded", _succeeded(hello_reply, "hello", 1)),
    ]

    record = _port()._bytes_from_events(
        "preview-page-1",
        events,
        fallback_request=11,
        fallback_decoded=22,
        fallback_documents=3,
    )

    # No metered command matched -> deterministic fallback accounting.
    assert record.request_bytes == 11
    assert record.decoded_bytes == 22
    assert record.documents == 3
    assert record.response_bytes == 0
