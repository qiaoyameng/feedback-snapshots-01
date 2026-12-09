"""Contract tests for InventoryService against the versioned in-memory port.

These tests encode the task's failure scenarios as regression checks:
mixed total/preview versions across listings, duplicate rows from equal sort
values, stale previews for an empty shop, missing-evidence versus real
empty, versioned historical reopen, and the loose estimate contract.
"""

from __future__ import annotations

from typing import Any

import pytest

from inventory.contract import (
    ConsistencyStatus,
    EvidenceReason,
    VersionToken,
)
from inventory.errors import (
    ConsistencyEvidenceUnavailable,
    SnapshotVersionUnavailable,
)
from inventory.legacy import legacy_paged_preview
from inventory.ports import InMemoryReadPort, ReadPort, SnapshotHandle
from inventory.service import InventoryService
from inventory.spec import store_filter

pytestmark = pytest.mark.default


def product(
    product_id: str,
    shop_id: str,
    sort_rank: int,
    *,
    body_size: int = 256,
    title: str | None = None,
    status: str = "on_sale",
) -> dict[str, Any]:
    return {
        "_id": product_id,
        "shop_id": shop_id,
        "title": title or f"商品 {product_id}",
        "sort_rank": sort_rank,
        "price": 199,
        "status": status,
        "body": "B" * body_size,
        "description": "D" * max(0, body_size // 2),
    }


class FaultyCountPort(ReadPort):
    """Read port whose count read fails with a snapshot-evidence error."""

    def __init__(
        self, inner: ReadPort, reason: EvidenceReason = EvidenceReason.SNAPSHOT_EXPIRED
    ) -> None:
        self._inner = inner
        self._reason = reason

    def open_snapshot(self) -> SnapshotHandle:
        return self._inner.open_snapshot()

    def open_version_snapshot(self, token: VersionToken) -> SnapshotHandle:
        return self._inner.open_version_snapshot(token)

    def close_snapshot(self, handle: SnapshotHandle) -> None:
        self._inner.close_snapshot(handle)

    def exact_count(self, spec: Any, handle: SnapshotHandle) -> Any:
        raise SnapshotVersionUnavailable(
            self._reason,
            "consistent snapshot view unavailable",
            code=246 if self._reason is EvidenceReason.SNAPSHOT_EXPIRED else None,
            operation=spec.label,
        )

    def find_page(self, spec: Any, handle: SnapshotHandle) -> Any:
        return self._inner.find_page(spec, handle)

    def estimated_count(self) -> Any:
        return self._inner.estimated_count()

    def legacy_count(self, query: dict[str, Any]) -> int:
        return self._inner.legacy_count(query)

    def legacy_find_all(self, query: dict[str, Any], sort: list[tuple[str, int]]) -> Any:
        return self._inner.legacy_find_all(query, sort)


def test_together_read_returns_exact_total_and_two_stable_pages() -> None:
    docs = [product(f"p{i:02d}", "shop-a", i // 3) for i in range(10)]
    service = InventoryService(InMemoryReadPort(docs), page_size=3, page_count=2)

    snapshot = service.load_store_preview("shop-a")

    assert snapshot.status is ConsistencyStatus.CONSISTENT
    assert snapshot.total == 10
    assert len(snapshot.pages) == 2
    assert [page.page for page in snapshot.pages] == [1, 2]
    assert [item["_id"] for item in snapshot.pages[0].items] == ["p00", "p01", "p02"]
    assert [item["_id"] for item in snapshot.pages[1].items] == ["p03", "p04", "p05"]
    assert snapshot.version is not None and snapshot.version.is_proven()
    assert snapshot.issued_handle == snapshot.version.encode()
    assert all(page.version.same_version(snapshot.version) for page in snapshot.pages)


def test_equal_sort_values_never_duplicate_across_pages() -> None:
    docs = [product(f"tie-{i:02d}", "shop-tie", 7) for i in range(1, 9)]
    port = InMemoryReadPort(docs, unstable_tie_order=True)
    service = InventoryService(port, page_size=3, page_count=2)

    snapshot = service.load_store_preview("shop-tie")

    ids = [item["_id"] for item in snapshot.items]
    assert ids == ["tie-01", "tie-02", "tie-03", "tie-04", "tie-05", "tie-06"]
    assert len(ids) == len(set(ids))
    assert [item["_id"] for item in snapshot.pages[1].items] == ["tie-04", "tie-05", "tie-06"]
    # The heavy body fields never cross the read port for the preview.
    assert all("body" not in item and "description" not in item for item in snapshot.items)


def test_legacy_single_key_paging_can_duplicate_first_row() -> None:
    def pathological(label: str, group: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if label == "legacy-page-2":
            order = ["tie-03", "tie-04", "tie-05", "tie-01", "tie-02", "tie-06"]
            by_id = {doc["_id"]: doc for doc in group}
            return [by_id[doc_id] for doc_id in order]
        return group

    docs = [product(f"tie-{i:02d}", "shop-tie", 7) for i in range(1, 7)]
    port = InMemoryReadPort(docs, unstable_tie_order=True, tie_permuter=pathological)

    legacy = legacy_paged_preview(port, "shop-tie", page_size=2, page_count=2)

    assert [item["_id"] for item in legacy.pages[0]] == ["tie-01", "tie-02"]
    assert [item["_id"] for item in legacy.pages[1]] == ["tie-05", "tie-01"]
    assert legacy.ids == ["tie-01", "tie-02", "tie-05", "tie-01"]
    assert len(set(legacy.ids)) == 3
    assert legacy.ids.count("tie-01") == 2


def test_concurrent_listing_between_reads_does_not_mix_versions() -> None:
    port = InMemoryReadPort([product(f"old-{i}", "shop-mix", i) for i in range(4)])
    fired = {"done": False}

    def insert_on_count(label: str) -> None:
        if label == "exact-count" and not fired["done"]:
            fired["done"] = True
            port.insert_one(product("new-listing", "shop-mix", 99))

    port.on_query = insert_on_count
    service = InventoryService(port, page_size=20, page_count=2)

    snapshot = service.load_store_preview("shop-mix")

    assert snapshot.status is ConsistencyStatus.CONSISTENT
    assert snapshot.total == 4
    assert [item["_id"] for item in snapshot.items] == [
        "old-0",
        "old-1",
        "old-2",
        "old-3",
    ]
    # The issued version is still reopenable and excludes the late listing.
    historical = service.reopen_preview(snapshot.issued_handle, "shop-mix", page_size=20)
    assert [item["_id"] for item in historical.items] == ["old-0", "old-1", "old-2", "old-3"]

    port.on_query = None
    following = service.load_store_preview("shop-mix")
    assert following.total == 5
    assert "new-listing" in [item["_id"] for item in following.items]


def test_empty_shop_is_proven_empty_and_does_not_serve_stale_preview() -> None:
    port = InMemoryReadPort(
        [product("keep-1", "shop-empty", 1), product("keep-2", "shop-empty", 2)]
    )
    service = InventoryService(port, page_size=20)

    first = service.load_store_preview("shop-empty")
    assert first.status is ConsistencyStatus.CONSISTENT
    old_handle = first.issued_handle
    assert old_handle is not None

    deleted = port.delete_many(store_filter("shop-empty"))
    assert deleted == 2

    second = service.load_store_preview("shop-empty")
    assert second.status is ConsistencyStatus.EMPTY
    assert second.total == 0
    assert second.is_empty
    assert second.version is not None
    assert second.issued_handle != old_handle
    assert all(page.items == [] for page in second.pages)

    # The historical preview issued before the emptying reopens at its version.
    reopened = service.reopen_preview(old_handle, "shop-empty", page_size=20)
    assert [item["_id"] for item in reopened.items] == ["keep-1", "keep-2"]


def test_evidence_gap_is_distinct_from_real_empty() -> None:
    faulty = InventoryService(FaultyCountPort(InMemoryReadPort()))
    snapshot = faulty.load_store_preview("shop-missing-evidence")

    assert snapshot.status is ConsistencyStatus.EVIDENCE_UNAVAILABLE
    assert snapshot.evidence_missing
    assert snapshot.total is None
    assert snapshot.pages == ()
    assert snapshot.issued_handle is None
    assert snapshot.evidence is not None
    assert snapshot.evidence.reason is EvidenceReason.SNAPSHOT_EXPIRED
    assert snapshot.summary()["status"] == "evidence_unavailable"
    with pytest.raises(ConsistencyEvidenceUnavailable):
        snapshot.raise_if_evidence_missing()

    # A real empty shop on a healthy port is the contrasting real answer.
    healthy = InventoryService(InMemoryReadPort())
    empty_snapshot = healthy.load_store_preview("shop-really-empty")
    assert empty_snapshot.status is ConsistencyStatus.EMPTY
    assert empty_snapshot.total == 0
    assert not empty_snapshot.evidence_missing


def test_reopen_expired_version_raises_typed_evidence_error() -> None:
    port = InMemoryReadPort(history_window=3)
    for index in range(10):
        port.insert_one(product(f"win-{index}", "shop-window", index))
    service = InventoryService(port)
    old_token = VersionToken(sequence=1, origin="memory-mvcc")

    with pytest.raises(ConsistencyEvidenceUnavailable) as exc_info:
        service.reopen_preview(old_token, "shop-window")
    assert exc_info.value.gap.reason is EvidenceReason.SNAPSHOT_EXPIRED
    assert exc_info.value.gap.code == 246


def test_reopen_accepts_encoded_handle_from_snapshot() -> None:
    port = InMemoryReadPort([product("h1", "shop-h", 5), product("h2", "shop-h", 1)])
    service = InventoryService(port, page_size=1)
    snapshot = service.load_store_preview("shop-h", page_count=1)
    assert [item["_id"] for item in snapshot.items] == ["h2"]

    reopened = service.reopen_preview(snapshot.issued_handle, "shop-h", page=1, page_size=1)
    assert [item["_id"] for item in reopened.items] == ["h2"]
    assert reopened.version.same_version(snapshot.version)


def test_estimate_dashboard_uses_unfiltered_loose_contract() -> None:
    port = InMemoryReadPort([product(f"c{i}", f"shop-{i % 4}", i) for i in range(50)])
    service = InventoryService(port)

    estimate = service.estimate_catalog_total()

    assert estimate.estimated_total == 50
    assert estimate.method == "estimated_document_count"
    assert estimate.scope == "unfiltered"
    assert "approximate" in estimate.contract.lower()
    # The estimate is not a filtered per-shop exact total.
    assert estimate.bytes is not None and estimate.bytes.label == "estimated-document-count"


def test_invalid_arguments_rejected() -> None:
    service = InventoryService(InMemoryReadPort())
    with pytest.raises(ValueError):
        InventoryService(InMemoryReadPort(), page_size=0)
    with pytest.raises(ValueError):
        service.load_store_preview("shop", page_count=0)
    with pytest.raises(ValueError):
        service.reopen_preview("not-a-handle", "shop")
