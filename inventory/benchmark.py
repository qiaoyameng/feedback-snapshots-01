"""Measurable efficiency and equivalence contract for the narrow reads.

The scenario's quantitative acceptance is checked here against any
:class:`~inventory.ports.ReadPort`:

* twenty narrow (projection-limited, stable-sorted) page queries share one
  issued snapshot version and together reproduce the same-version full
  projected query item by item;
* their total read/decoded BSON byte volume is below one fifth of the
  legacy whole-batch unprojected read that transfers every large body field.

The offline :class:`~inventory.ports.InMemoryReadPort` counts real
:mod:`bson` encodings; :class:`~inventory.mongo_port.PyMongoReadPort` counts
the actual command/reply documents observed through command monitoring.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from inventory.contract import (
    DEFAULT_DISPLAY_FIELDS,
    ByteReport,
    OpBytes,
)
from inventory.legacy import legacy_store_preview
from inventory.spec import (
    QuerySpec,
    count_spec,
    display_projection,
    page_spec,
    stable_sort,
    store_filter,
)

if TYPE_CHECKING:
    from inventory.ports import ReadPort
    from inventory.service import InventoryService

FIFTH_THRESHOLD = 0.2


def make_product(
    shop_id: str,
    index: int,
    *,
    body_bytes: int = 1024,
    tie_group_size: int = 50,
) -> dict[str, Any]:
    """Build one product document with a large, never-displayed body."""
    return {
        "_id": f"{shop_id}:{index:09d}",
        "shop_id": shop_id,
        "sku": f"SKU-{index:09d}",
        "title": f"商品 {index:09d}",
        # Many rows share a sort value; the _id tiebreaker keeps order total.
        "sort_rank": index // tie_group_size,
        "price": (index % 997) + 1,
        "status": "on_sale",
        "body": "B" * body_bytes,
    }


def seed_product_catalog(
    port: ReadPort,
    *,
    shop_id: str = "shop-bench",
    document_count: int = 20_000,
    body_bytes: int = 1024,
    tie_group_size: int = 50,
) -> int:
    """Insert a large-field product catalog one document at a time."""
    insert_one = getattr(port, "insert_one", None)
    if insert_one is None:  # pragma: no cover - only the memory port seeds
        raise TypeError("seed_product_catalog requires a port with insert_one")
    for index in range(document_count):
        insert_one(
            make_product(
                shop_id,
                index,
                body_bytes=body_bytes,
                tie_group_size=tie_group_size,
            )
        )
    return document_count


@dataclass
class ByteContractResult:
    """Outcome of the twenty-narrow-query versus legacy full-batch check."""

    shop_id: str
    total: int
    narrow_query_count: int
    page_size: int
    narrow_report: ByteReport
    baseline: OpBytes
    ratio_read_and_decoded: float
    ratio_response: float
    ratio_decoded: float
    items_match_same_version_full: bool
    ids_match_same_version_full: bool
    below_one_fifth: bool
    narrow_ids: list[Any] = field(default_factory=list)
    full_ids: list[Any] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return (
            self.items_match_same_version_full
            and self.ids_match_same_version_full
            and self.below_one_fifth
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "shop_id": self.shop_id,
            "total": self.total,
            "narrow_query_count": self.narrow_query_count,
            "page_size": self.page_size,
            "narrow_bytes": self.narrow_report.as_dict(),
            "baseline_bytes": {
                "label": self.baseline.label,
                "request_bytes": self.baseline.request_bytes,
                "response_bytes": self.baseline.response_bytes,
                "decoded_bytes": self.baseline.decoded_bytes,
                "read_and_decoded_bytes": self.baseline.read_and_decoded_bytes,
                "documents": self.baseline.documents,
            },
            "ratios": {
                "read_and_decoded": self.ratio_read_and_decoded,
                "response": self.ratio_response,
                "decoded": self.ratio_decoded,
                "threshold": FIFTH_THRESHOLD,
            },
            "items_match_same_version_full": self.items_match_same_version_full,
            "ids_match_same_version_full": self.ids_match_same_version_full,
            "below_one_fifth": self.below_one_fifth,
            "passed": self.passed,
        }


def run_byte_contract(
    port: ReadPort,
    *,
    shop_id: str = "shop-bench",
    narrow_query_count: int = 20,
    page_size: int | None = None,
    display_fields: tuple[str, ...] = DEFAULT_DISPLAY_FIELDS,
) -> ByteContractResult:
    """Run the quantitative narrow-query contract against ``port``."""
    query_filter = store_filter(shop_id)

    # Exact total and the issued version are established by a count snapshot.
    snapshot = port.open_snapshot()
    try:
        count_result = port.exact_count(count_spec(shop_id), snapshot)
        total = count_result.value
        if total <= 0:
            raise ValueError(f"shop {shop_id!r} has no seeded products")

        if page_size is None:
            page_size = math.ceil(total / narrow_query_count)

        narrow_report = ByteReport()
        narrow_items: list[dict[str, Any]] = []
        for page_number in range(1, narrow_query_count + 1):
            spec = page_spec(
                shop_id,
                page_number,
                page_size,
                fields=display_fields,
            )
            result = port.find_page(spec, snapshot)
            narrow_report.add(result.bytes)
            narrow_items.extend(result.value)

        # Same-version full query with the same narrow projection and order.
        full_spec = QuerySpec(
            label="same-version-full",
            filter=query_filter,
            sort=stable_sort(),
            projection=display_projection(display_fields),
            skip=0,
            limit=0,
        )
        full_result = port.find_page(full_spec, snapshot)
        full_items = full_result.value
    finally:
        port.close_snapshot(snapshot)

    narrow_ids = [item.get("_id") for item in narrow_items]
    full_ids = [item.get("_id") for item in full_items]
    ids_match = narrow_ids == full_ids
    items_match = len(narrow_items) == len(full_items) and all(
        narrow_item == full_item
        for narrow_item, full_item in zip(narrow_items, full_items, strict=True)
    )

    # Legacy baseline: one live whole-batch read, no projection, full bodies.
    legacy = legacy_store_preview(
        port,
        shop_id,
        page_size=page_size,
        page_count=narrow_query_count,
    )
    baseline = legacy.byte_record

    narrow_combined = narrow_report.read_and_decoded_bytes
    baseline_combined = baseline.read_and_decoded_bytes
    ratio_combined = narrow_combined / baseline_combined if baseline_combined else float("inf")
    ratio_response = (
        narrow_report.response_bytes / baseline.response_bytes
        if baseline.response_bytes
        else float("inf")
    )
    ratio_decoded = (
        narrow_report.decoded_bytes / baseline.decoded_bytes
        if baseline.decoded_bytes
        else float("inf")
    )
    below = (
        ratio_combined < FIFTH_THRESHOLD
        and ratio_response < FIFTH_THRESHOLD
        and ratio_decoded < FIFTH_THRESHOLD
    )

    return ByteContractResult(
        shop_id=shop_id,
        total=total,
        narrow_query_count=narrow_query_count,
        page_size=page_size,
        narrow_report=narrow_report,
        baseline=baseline,
        ratio_read_and_decoded=ratio_combined,
        ratio_response=ratio_response,
        ratio_decoded=ratio_decoded,
        items_match_same_version_full=items_match,
        ids_match_same_version_full=ids_match,
        below_one_fifth=below,
        narrow_ids=narrow_ids,
        full_ids=full_ids,
    )


def check_preview_matches_same_version_full(
    service: InventoryService,
    port: ReadPort,
    shop_id: str,
    *,
    page_count: int = 2,
) -> tuple[bool, list[str]]:
    """Verify the service's first pages equal the same-version full prefix."""
    snapshot = service.load_store_preview(shop_id, page_count=page_count)
    if snapshot.status.value != "consistent":
        return False, [f"unexpected status {snapshot.status.value}: {snapshot.evidence}"]
    token = snapshot.version
    assert token is not None
    version_snapshot = port.open_version_snapshot(token)
    try:
        full_spec = QuerySpec(
            label="preview-equivalence-full",
            filter=snapshot.filter,
            sort=stable_sort(service.sort_field),
            projection=display_projection(service.display_fields),
            skip=0,
            limit=0,
        )
        full_result = port.find_page(full_spec, version_snapshot)
    finally:
        port.close_snapshot(version_snapshot)

    expected = full_result.value[: len(snapshot.items)]
    problems: list[str] = []
    if [item.get("_id") for item in snapshot.items] != [item.get("_id") for item in expected]:
        problems.append("page id sequence differs from same-version full prefix")
    for index, (actual, wanted) in enumerate(zip(snapshot.items, expected, strict=True)):
        if actual != wanted:
            problems.append(f"item {index} differs: {actual!r} != {wanted!r}")
    if snapshot.total != len(full_result.value):
        problems.append(
            f"exact total {snapshot.total} != same-version full count {len(full_result.value)}"
        )
    return not problems, problems


__all__ = [
    "ByteContractResult",
    "check_preview_matches_same_version_full",
    "make_product",
    "run_byte_contract",
    "seed_product_catalog",
]
