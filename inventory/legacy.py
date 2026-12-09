"""The legacy inventory integration kept as the comparison baseline.

This module models the old access pattern described by the scenario so the
new service can be measured against it:

1. the exact total is a separate live ``count`` with no shared snapshot;
2. preview ordering sorts only by the shared business value (no unique
   tiebreaker), so equal-valued rows can shuffle between pages;
3. the preview is sliced from one whole-batch read of every matching
   document with **no projection**, transferring the large product body
   fields that the page never displays.

The legacy result is intentionally not version-safe; tests and benchmarks
use it to reproduce the original failure modes and to measure the byte
savings of the narrow snapshot flow.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from inventory.ports import ReadPort, ReadResult, SnapshotHandle
from inventory.spec import DEFAULT_SORT_FIELD, QuerySpec, legacy_sort, store_filter

if TYPE_CHECKING:
    from inventory.contract import OpBytes


@dataclass
class LegacyInventoryResult:
    """Output of the old integration: a live count plus sliced full rows."""

    shop_id: str
    total: int
    pages: tuple[list[dict], ...]
    full_read: ReadResult[list[dict]]

    @property
    def byte_record(self) -> OpBytes:
        return self.full_read.bytes

    @property
    def fetched_documents(self) -> int:
        return len(self.full_read.value)


def legacy_store_preview(
    port: ReadPort,
    shop_id: str,
    *,
    page_size: int = 20,
    page_count: int = 2,
    sort_field: str = DEFAULT_SORT_FIELD,
    status: str | None = None,
) -> LegacyInventoryResult:
    """Run the old unpinned, single-key-sorted, unprojected inventory read."""
    query_filter = store_filter(shop_id, status=status)
    total = port.legacy_count(query_filter)
    full_read = port.legacy_find_all(query_filter, legacy_sort(sort_field))
    rows = full_read.value
    pages = tuple(
        rows[(page_number - 1) * page_size : page_number * page_size]
        for page_number in range(1, page_count + 1)
    )
    return LegacyInventoryResult(
        shop_id=shop_id,
        total=total,
        pages=pages,
        full_read=full_read,
    )


@dataclass
class LegacyPagedResult:
    """Separate unpinned legacy page queries with the unstable sort."""

    shop_id: str
    pages: tuple[list[dict], ...]
    records: tuple[OpBytes, ...]

    @property
    def ids(self) -> list:
        return [item.get("_id") for page in self.pages for item in page]


def legacy_paged_preview(
    port: ReadPort,
    shop_id: str,
    *,
    page_size: int = 20,
    page_count: int = 2,
    sort_field: str = DEFAULT_SORT_FIELD,
    status: str | None = None,
) -> LegacyPagedResult:
    """Issue the old page-by-page reads without a snapshot or tiebreaker.

    Each page is an independent live query ordered only by the shared sort
    value and projects nothing, reproducing both the cross-page duplicate
    hazard and the over-fetch of heavy fields.
    """
    query_filter = store_filter(shop_id, status=status)
    pages: list[list[dict]] = []
    records: list[OpBytes] = []
    for page_number in range(1, page_count + 1):
        spec = QuerySpec(
            label=f"legacy-page-{page_number}",
            filter=query_filter,
            sort=legacy_sort(sort_field),
            projection=None,
            skip=(page_number - 1) * page_size,
            limit=page_size,
        )
        # A fresh bare handle per page means no version pinning: the port
        # reads its current committed state for every page.
        result = port.find_page(spec, SnapshotHandle())
        pages.append(result.value)
        records.append(result.bytes)
    return LegacyPagedResult(
        shop_id=shop_id,
        pages=tuple(pages),
        records=tuple(records),
    )


__all__ = [
    "LegacyInventoryResult",
    "LegacyPagedResult",
    "legacy_paged_preview",
    "legacy_store_preview",
]
