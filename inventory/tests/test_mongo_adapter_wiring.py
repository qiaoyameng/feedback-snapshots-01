"""Wiring tests for PyMongoReadPort using fake client collaborators.

The full driver/wire path against a real MongoDB is exercised by the
benchmark/CLI when ``--mongo-uri`` is supplied; these tests verify that the
adapter maps the service contract onto the correct PyMongo calls, captures
the snapshot timestamp as version evidence, seeds historical reopen pins,
and translates snapshot failures into the typed error taxonomy.

They also exercise the real driver session code that adds
``readConcern.level=snapshot`` / ``atClusterTime`` without opening a socket.
"""

from __future__ import annotations

from typing import Any

import pytest

import bson
from bson.timestamp import Timestamp
from inventory.contract import ConsistencyStatus
from inventory.mongo_port import PyMongoReadPort
from inventory.service import InventoryService
from pymongo.errors import OperationFailure

pytestmark = pytest.mark.default

SNAPSHOT_TS = Timestamp(1_796_800_000, 7)


class FakeSession:
    def __init__(self, *, capture_on_count: bool = True) -> None:
        self._snapshot_time: Timestamp | None = None
        self.session_id = {"id": bson.Binary(b"fake-session-id")}
        self._server_session = object()
        self.ended = False
        self.capture_on_count = capture_on_count

    def end_session(self) -> None:
        self.ended = True


class FakeCursor:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)


class FakeCollection:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents
        self.calls: list[tuple[Any, ...]] = []
        self.fail_count_with_snapshot_error = False

    def count_documents(self, filter: dict[str, Any], session: Any = None, **kwargs: Any) -> int:
        self.calls.append(("count", filter, session, kwargs))
        if self.fail_count_with_snapshot_error:
            raise OperationFailure("SnapshotTooOld: snapshot history expired", code=246)
        if isinstance(session, FakeSession) and session.capture_on_count:
            # Mimic the driver's _process_response capture of atClusterTime.
            session._snapshot_time = SNAPSHOT_TS
        return sum(1 for doc in self.documents if doc.get("shop_id") == filter.get("shop_id"))

    def find(
        self,
        filter: dict[str, Any],
        projection: dict[str, int] | None = None,
        sort: list[tuple[str, int]] | None = None,
        skip: int = 0,
        limit: int = 0,
        session: Any = None,
        **kwargs: Any,
    ) -> FakeCursor:
        self.calls.append(("find", filter, projection, sort, skip, limit, session, kwargs))
        rows = [doc for doc in self.documents if doc.get("shop_id") == filter.get("shop_id")]
        if sort:
            for field_name, direction in reversed(sort):
                rows = sorted(
                    rows,
                    key=lambda doc, field_name=field_name: doc.get(field_name) or 0,
                    reverse=(direction == -1),
                )
        page = rows[skip : skip + limit] if limit else rows[skip:]
        if projection:
            page = [
                {key: doc[key] for key in projection if key == "_id" or key in doc} for doc in page
            ]
        return FakeCursor(page)

    def estimated_document_count(self, **kwargs: Any) -> int:
        self.calls.append(("estimated", kwargs))
        return len(self.documents)

    def insert_one(self, document: dict[str, Any]) -> Any:
        self.documents.append(document)
        return type("InsertResult", (), {"inserted_id": document["_id"]})()

    def insert_many(self, documents: list[dict[str, Any]]) -> Any:
        self.documents.extend(documents)
        return type("InsertManyResult", (), {"inserted_ids": [doc["_id"] for doc in documents]})()


class FakeDatabase:
    def __init__(self, collection: FakeCollection) -> None:
        self._collection = collection

    def __getitem__(self, name: str) -> FakeCollection:
        assert name == "products"
        return self._collection


class FakeClient:
    def __init__(self, collection: FakeCollection) -> None:
        self._collection = collection
        self.sessions: list[FakeSession] = []
        self.closed = False

    def __getitem__(self, database: str) -> FakeDatabase:
        assert database == "commerce"
        return FakeDatabase(self._collection)

    def start_session(self, *, snapshot: bool = False, **kwargs: Any) -> FakeSession:
        session = FakeSession()
        self.sessions.append(session)
        return session

    def close(self) -> None:
        self.closed = True


def _documents() -> list[dict[str, Any]]:
    return [
        {
            "_id": f"p{i:02d}",
            "shop_id": "shop-mongo",
            "title": f"商品 {i}",
            "sort_rank": i % 4,
            "price": i,
            "status": "on_sale",
            "body": "L" * 1_024,
        }
        for i in range(8)
    ]


def test_adapter_maps_service_flow_to_snapshot_session_and_narrow_queries() -> None:
    collection = FakeCollection(_documents())
    client = FakeClient(collection)
    port = PyMongoReadPort(client, database="commerce", collection="products")
    service = InventoryService(port, page_size=3, page_count=2)

    snapshot = service.load_store_preview("shop-mongo")

    assert snapshot.status is ConsistencyStatus.CONSISTENT
    assert snapshot.total == 8
    assert snapshot.version is not None
    assert snapshot.version.timestamp == SNAPSHOT_TS
    assert snapshot.issued_handle is not None

    count_call = next(call for call in collection.calls if call[0] == "count")
    assert count_call[1] == {"shop_id": "shop-mongo"}
    assert isinstance(count_call[2], FakeSession)

    find_calls = [call for call in collection.calls if call[0] == "find"]
    assert len(find_calls) == 2
    for call in find_calls:
        _, query, projection, sort, skip, limit, session, _ = call
        assert query == {"shop_id": "shop-mongo"}
        assert sort == [("sort_rank", 1), ("_id", 1)]
        assert projection is not None
        assert projection == {
            "_id": 1,
            "shop_id": 1,
            "title": 1,
            "sort_rank": 1,
            "price": 1,
            "status": 1,
        }
        assert "body" not in projection and "description" not in projection
        assert isinstance(session, FakeSession)
    assert find_calls[0][4] == 0 and find_calls[0][5] == 3
    assert find_calls[1][4] == 3 and find_calls[1][5] == 3

    # Adapter-produced byte records fall back to real BSON encoding of items.
    assert snapshot.byte_report.document_count == 6
    assert snapshot.byte_report.decoded_bytes > 0
    assert all("body" not in item for item in snapshot.items)

    # The snapshot session is ended after the together read.
    assert all(session.ended for session in client.sessions)


def test_reopen_seeds_at_cluster_time_on_a_fresh_snapshot_session() -> None:
    collection = FakeCollection(_documents())
    client = FakeClient(collection)
    port = PyMongoReadPort(client, database="commerce", collection="products")
    service = InventoryService(port, page_size=2)

    snapshot = service.load_store_preview("shop-mongo", page_count=1)
    handle = snapshot.issued_handle
    assert handle is not None

    preview = service.reopen_preview(handle, "shop-mongo", page=1, page_size=2)

    assert [item["_id"] for item in preview.items] == ["p00", "p04"]
    reopen_session = client.sessions[-1]
    assert reopen_session._snapshot_time == SNAPSHOT_TS
    find_call = [call for call in collection.calls if call[0] == "find"][-1]
    assert find_call[6] is reopen_session


def test_snapshot_history_error_maps_to_evidence_gap() -> None:
    collection = FakeCollection(_documents())
    collection.fail_count_with_snapshot_error = True
    port = PyMongoReadPort(FakeClient(collection), database="commerce", collection="products")
    service = InventoryService(port)

    snapshot = service.load_store_preview("shop-mongo")

    assert snapshot.status is ConsistencyStatus.EVIDENCE_UNAVAILABLE
    assert snapshot.evidence is not None
    assert snapshot.evidence.reason.value == "snapshot_expired"
    assert snapshot.evidence.code == 246
    assert snapshot.total is None


def test_estimated_count_uses_collection_metadata_without_session() -> None:
    collection = FakeCollection(_documents())
    port = PyMongoReadPort(FakeClient(collection), database="commerce", collection="products")

    report = InventoryService(port).estimate_catalog_total()

    assert report.estimated_total == 8
    assert collection.calls[-1][0] == "estimated"


def test_from_uri_builds_instrumented_lazy_client_and_closes() -> None:
    port = PyMongoReadPort.from_uri(
        "mongodb://127.0.0.1:27017",
        database="commerce",
        collection="products",
        serverSelectionTimeoutMS=50,
    )
    try:
        assert port._owns_client is True
        assert port.listener is not None
        assert port.collection.name == "products"
    finally:
        port.close()


def test_real_driver_snapshot_read_concern_pins_at_cluster_time() -> None:
    from pymongo import MongoClient

    client = MongoClient("mongodb://127.0.0.1:27017", serverSelectionTimeoutMS=50)
    try:
        session = client.start_session(snapshot=True)

        class FakeConnection:
            max_wire_version = 17

        command: dict[str, Any] = {}
        session._update_read_concern(command, FakeConnection())  # type: ignore[arg-type]
        assert command["readConcern"] == {"level": "snapshot"}

        session._snapshot_time = SNAPSHOT_TS
        pinned_command: dict[str, Any] = {}
        session._update_read_concern(pinned_command, FakeConnection())  # type: ignore[arg-type]
        assert pinned_command["readConcern"] == {
            "level": "snapshot",
            "atClusterTime": SNAPSHOT_TS,
        }

        class OldConnection:
            max_wire_version = 12

        with pytest.raises(Exception):
            session._update_read_concern({}, OldConnection())  # type: ignore[arg-type]
    finally:
        client.close()
