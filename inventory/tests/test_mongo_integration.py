"""End-to-end tests against a real MongoDB read port.

These tests are skipped unless a MongoDB is reachable at
``INVENTORY_MONGO_URI`` (default ``mongodb://localhost:27017``).  They
exercise the actual PyMongo snapshot-session path, command-monitoring byte
metering and the quantitative contract against a live server.

Run locally with a server::

    INVENTORY_MONGO_URI=mongodb://localhost:27017 \
        .venv/bin/python -m pytest inventory/tests/test_mongo_integration.py -o addopts="" -q
"""

from __future__ import annotations

import os
import uuid

import pytest

from inventory.benchmark import run_byte_contract
from inventory.contract import ConsistencyStatus
from inventory.mongo_port import PyMongoReadPort
from inventory.service import InventoryService

pytestmark = pytest.mark.default

MONGO_URI = os.environ.get("INVENTORY_MONGO_URI", "mongodb://localhost:27017")


def _mongo_available() -> bool:
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError

    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=500)
    try:
        client.admin.command("ping")
        return True
    except PyMongoError:
        return False
    finally:
        client.close()


pytestmark = [
    pytest.mark.default,
    pytest.mark.skipif(not _mongo_available(), reason="MongoDB not reachable"),
]


@pytest.fixture
def mongo_port():
    database = f"inventory_contract_{uuid.uuid4().hex[:12]}"
    port = PyMongoReadPort.from_uri(MONGO_URI, database=database, collection="products")
    try:
        yield port, database
    finally:
        port._client.drop_database(database)
        port.close()


def test_real_mongo_consistent_pages_empty_and_reopen(mongo_port) -> None:
    port, _ = mongo_port
    docs = []
    for index in range(6):
        docs.append(
            {
                "_id": f"tie-{index + 1:02d}",
                "shop_id": "shop-tie",
                "sort_rank": 7,
                "title": f"同排序值 {index}",
                "price": index,
                "status": "on_sale",
                "body": "B" * 256,
            }
        )
    port.insert_many(docs)
    port.collection.create_index([("shop_id", 1), ("sort_rank", 1)])

    service = InventoryService(port, page_size=2, page_count=2)
    snapshot = service.load_store_preview("shop-tie")

    assert snapshot.status is ConsistencyStatus.CONSISTENT
    assert snapshot.total == 6
    assert [item["_id"] for item in snapshot.items] == [
        "tie-01",
        "tie-02",
        "tie-03",
        "tie-04",
    ]
    assert snapshot.version is not None and snapshot.version.timestamp is not None
    assert all("body" not in item for item in snapshot.items)

    reopened = service.reopen_preview(snapshot.issued_handle, "shop-tie", page=2, page_size=2)
    assert [item["_id"] for item in reopened.items] == ["tie-03", "tie-04"]

    port.collection.delete_many({"shop_id": "shop-tie"})
    empty = service.load_store_preview("shop-tie")
    assert empty.status is ConsistencyStatus.EMPTY
    assert empty.total == 0

    historical = service.reopen_preview(snapshot.issued_handle, "shop-tie", page=1, page_size=20)
    assert {item["_id"] for item in historical.items} == {f"tie-{i:02d}" for i in range(1, 7)}


def test_real_mongo_twenty_narrow_queries_byte_contract(mongo_port) -> None:
    port, _ = mongo_port
    from inventory.benchmark import seed_product_catalog

    seed_product_catalog(port, shop_id="shop-bench", document_count=3_000, body_bytes=2_048)

    contract = run_byte_contract(port, shop_id="shop-bench", narrow_query_count=20)

    assert contract.ids_match_same_version_full
    assert contract.items_match_same_version_full
    assert contract.below_one_fifth
    assert contract.ratio_read_and_decoded < 0.2
