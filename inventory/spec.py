"""Query construction for the inventory read model.

The pagination contract is *stable*: every preview query sorts by the
business sort value first and by the unique ``_id`` as the final
tiebreaker.  Sorting on the shared sort value alone leaves the order of
equal-valued rows unspecified by MongoDB, so two separately executed
pages can order the tied rows differently and the second page can repeat
the first item.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from inventory.contract import DEFAULT_DISPLAY_FIELDS, DEFAULT_SORT_FIELD
from pymongo import ASCENDING, DESCENDING


def store_filter(shop_id: str, *, status: str | None = None) -> dict[str, Any]:
    """Build the filtered query for one shop."""
    query: dict[str, Any] = {"shop_id": shop_id}
    if status is not None:
        query["status"] = status
    return query


def stable_sort(
    sort_field: str = DEFAULT_SORT_FIELD,
    *,
    direction: int = ASCENDING,
    tie_breaker: str = "_id",
) -> list[tuple[str, int]]:
    """Return the total-order sort used by every inventory page query.

    The unique tiebreaker makes the ordering of rows that share
    ``sort_field`` deterministic across independent queries and pages.
    """
    return [(sort_field, direction), (tie_breaker, ASCENDING)]


def display_projection(fields: tuple[str, ...] = DEFAULT_DISPLAY_FIELDS) -> dict[str, int]:
    """Return the narrow projection containing only rendered preview fields."""
    return dict.fromkeys(fields, 1)


@dataclass(frozen=True)
class QuerySpec:
    """A single read-port query in a driver-neutral form."""

    label: str
    filter: dict[str, Any]
    sort: list[tuple[str, int]] = field(default_factory=list)
    projection: dict[str, int] | None = None
    skip: int = 0
    limit: int = 0

    def command_document(self) -> dict[str, Any]:
        """Encode the query shape used for deterministic byte accounting."""
        document: dict[str, Any] = {"filter": self.filter}
        if self.sort:
            document["sort"] = [[field_name, direction] for field_name, direction in self.sort]
        if self.projection:
            document["projection"] = self.projection
        if self.skip:
            document["skip"] = self.skip
        if self.limit:
            document["limit"] = self.limit
        return document


def page_spec(
    shop_id: str,
    page: int,
    page_size: int,
    *,
    sort_field: str = DEFAULT_SORT_FIELD,
    fields: tuple[str, ...] = DEFAULT_DISPLAY_FIELDS,
    status: str | None = None,
) -> QuerySpec:
    """Build the stable, narrowly projected spec for one preview page."""
    if page < 1:
        raise ValueError("page is 1-based and must be >= 1")
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    return QuerySpec(
        label=f"preview-page-{page}",
        filter=store_filter(shop_id, status=status),
        sort=stable_sort(sort_field),
        projection=display_projection(fields),
        skip=(page - 1) * page_size,
        limit=page_size,
    )


def count_spec(shop_id: str, *, status: str | None = None) -> QuerySpec:
    """Build the exact filtered count spec."""
    return QuerySpec(label="exact-count", filter=store_filter(shop_id, status=status))


def legacy_sort(sort_field: str = DEFAULT_SORT_FIELD) -> list[tuple[str, int]]:
    """Build the old unstable ordering: shared sort value without a tiebreaker."""
    return [(sort_field, ASCENDING)]


__all__ = [
    "DESCENDING",
    "QuerySpec",
    "count_spec",
    "display_projection",
    "legacy_sort",
    "page_spec",
    "stable_sort",
    "store_filter",
]
