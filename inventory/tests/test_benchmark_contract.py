"""Tests for the byte-efficiency contract, benchmark equivalence and MVCC port."""

from __future__ import annotations

import pytest

from inventory.benchmark import (
    run_byte_contract,
    seed_product_catalog,
)
from inventory.contract import ByteReport, ConsistencyStatus
from inventory.legacy import legacy_store_preview
from inventory.ports import InMemoryReadPort
from inventory.service import InventoryService
from inventory.spec import count_spec, page_spec, stable_sort, store_filter

pytestmark = pytest.mark.default


def test_mvcc_snapshot_isolates_later_inserts_and_deletes() -> None:
    port = InMemoryReadPort(
        [
            {"_id": "a", "shop_id": "s", "sort_rank": 1},
            {"_id": "b", "shop_id": "s", "sort_rank": 2},
        ]
    )
    snapshot = port.open_snapshot()
    first = port.exact_count(count_spec("s"), snapshot)
    assert first.value == 2
    version = first.version.sequence
    assert version is not None

    port.insert_one({"_id": "c", "shop_id": "s", "sort_rank": 3})
    port.delete_many({"_id": "a"})

    pinned = port.open_version_snapshot(first.version)
    try:
        spec = page_spec("s", 1, 100)
        result = port.find_page(spec, pinned)
        ids = sorted(item["_id"] for item in result.value)
        assert ids == ["a", "b"]
    finally:
        port.close_snapshot(pinned)

    live = port.exact_count(count_spec("s"), port.open_snapshot())
    assert live.value == 2  # b remains and the newly inserted c is visible live
    live_ids = sorted(
        item["_id"] for item in port.find_page(page_spec("s", 1, 100), port.open_snapshot()).value
    )
    assert live_ids == ["b", "c"]


def test_twenty_narrow_queries_match_full_version_and_save_four_fifths_bytes() -> None:
    port = InMemoryReadPort()
    seed_product_catalog(port, shop_id="shop-scale", document_count=8_000, body_bytes=1_024)

    contract = run_byte_contract(port, shop_id="shop-scale", narrow_query_count=20)

    assert contract.total == 8_000
    assert contract.narrow_query_count == 20
    assert contract.ids_match_same_version_full
    assert contract.items_match_same_version_full
    assert len(contract.narrow_ids) == 8_000
    assert contract.below_one_fifth
    assert contract.ratio_read_and_decoded < 0.2
    assert contract.ratio_response < 0.2
    assert contract.ratio_decoded < 0.2
    # The heavy body dominates the legacy payload; the saving is decisive.
    assert contract.ratio_read_and_decoded < 0.15


def test_narrow_workload_uses_projection_and_stable_sort() -> None:
    port = InMemoryReadPort()
    seed_product_catalog(port, shop_id="shop-proj", document_count=200, body_bytes=2_048)
    service = InventoryService(port, page_size=10, page_count=2)

    snapshot = service.load_store_preview("shop-proj")

    assert snapshot.total == 200
    assert all("body" not in item for item in snapshot.items)
    assert all("rich_content" not in item for item in snapshot.items)
    ids = snapshot.items and [item["_id"] for item in snapshot.items]
    assert ids == sorted(ids, key=lambda value: (int(value.split(":")[1]),))
    # The sort spec always carries the unique _id tiebreaker.
    assert stable_sort()[1] == ("_id", 1)


def test_legacy_full_scan_transfers_heavy_bodies_while_narrow_pages_do_not() -> None:
    docs = [
        {
            "_id": f"d{i}",
            "shop_id": "shop-byte",
            "sort_rank": i % 5,
            "body": "Z" * 4_096,
            "title": "t",
        }
        for i in range(500)
    ]
    port = InMemoryReadPort(docs, meter=ByteReport())

    legacy = legacy_store_preview(port, "shop-byte", page_size=25, page_count=2)
    assert legacy.total == 500
    assert legacy.fetched_documents == 500
    assert all("body" in row for row in legacy.full_read.value[:5])
    legacy_bytes = legacy.byte_record.read_and_decoded_bytes
    assert legacy_bytes > 500 * 4_096

    meter = ByteReport()
    narrow_port = InMemoryReadPort(docs, meter=meter)
    snapshot = InventoryService(narrow_port, page_size=25, page_count=2).load_store_preview(
        "shop-byte"
    )
    narrow_bytes = snapshot.byte_report.read_and_decoded_bytes
    assert narrow_bytes < legacy_bytes / 5
    assert snapshot.status is ConsistencyStatus.CONSISTENT


def test_meter_accumulates_records_across_queries() -> None:
    meter = ByteReport()
    port = InMemoryReadPort(
        [{"_id": i, "shop_id": "s", "sort_rank": i} for i in range(20)],
        meter=meter,
    )
    service = InventoryService(port, page_size=5, page_count=2)
    service.load_store_preview("s")
    service.estimate_catalog_total()

    labels = [record.label for record in meter.records]
    assert "exact-count" in labels
    assert labels.count("preview-page-1") == 1
    assert labels.count("preview-page-2") == 1
    assert "estimated-document-count" in labels
    assert meter.document_count >= 10


def test_filter_dialect_supports_operators() -> None:
    port = InMemoryReadPort(
        [
            {"_id": 1, "shop_id": "s", "price": 10, "status": "on_sale"},
            {"_id": 2, "shop_id": "s", "price": 50, "status": "hidden"},
            {"_id": 3, "shop_id": "other", "price": 5, "status": "on_sale"},
        ]
    )
    snapshot = port.open_snapshot()
    try:
        spec = page_spec("s", 1, 100, status="on_sale")
        result = port.find_page(spec, snapshot)
        assert [item["_id"] for item in result.value] == [1]

        from inventory.spec import QuerySpec

        operator_spec = QuerySpec(
            label="price-range",
            filter={"shop_id": "s", "price": {"$gte": 20}},
            sort=stable_sort(),
        )
        ranged = port.find_page(operator_spec, snapshot)
        assert [item["_id"] for item in ranged.value] == [2]
    finally:
        port.close_snapshot(snapshot)


def test_page_spec_validates_arguments() -> None:
    with pytest.raises(ValueError):
        page_spec("s", 0, 10)
    with pytest.raises(ValueError):
        page_spec("s", 1, 0)
    assert store_filter("s", status="on_sale") == {"shop_id": "s", "status": "on_sale"}
