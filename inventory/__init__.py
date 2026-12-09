"""Consistent store inventory reads on top of PyMongo.

This package delivers the inventory-page contract described by the task:

* exact filtered total and the first two stable preview pages from one
  provable read version (snapshot session / ``atClusterTime``);
* deterministic pagination via the ``(sort_rank, _id)`` total-order sort;
* a tagged result that distinguishes ``EMPTY`` (a proven zero-match shop)
  from ``EVIDENCE_UNAVAILABLE`` (missing proof of a same-version view);
* historical preview reopening at an issued version handle;
* the separate unfiltered ``estimated_document_count`` dashboard contract;
* narrow projections and byte accounting proving the read-volume reduction
  against the legacy whole-batch, full-document integration.

Offline use with the deterministic in-memory port::

    from inventory import InMemoryReadPort, InventoryService

    port = InMemoryReadPort(products)
    page = InventoryService(port, page_size=20).load_store_preview("shop-1")

Against MongoDB::

    from inventory import create_mongo_service

    service = create_mongo_service(
        "mongodb://localhost:27017", database="commerce", collection="products"
    )
    snapshot = service.load_store_preview("shop-1")

Run the full offline acceptance and byte contract with::

    python -m inventory
"""

from __future__ import annotations

from inventory.contract import (
    DEFAULT_DISPLAY_FIELDS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_SORT_FIELD,
    ByteReport,
    ConsistencyStatus,
    EstimateReport,
    EvidenceGap,
    EvidenceReason,
    InventorySnapshot,
    OpBytes,
    PagePreview,
    VersionToken,
)
from inventory.errors import (
    ConsistencyEvidenceUnavailable,
    InventoryError,
    SnapshotVersionUnavailable,
)
from inventory.legacy import LegacyInventoryResult, legacy_store_preview
from inventory.ports import InMemoryReadPort, ReadPort, ReadResult, SnapshotHandle
from inventory.service import InventoryService
from inventory.spec import (
    QuerySpec,
    count_spec,
    display_projection,
    legacy_sort,
    page_spec,
    stable_sort,
    store_filter,
)

__version__ = "1.0.0"

__all__ = [
    "DEFAULT_DISPLAY_FIELDS",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SORT_FIELD",
    "ByteReport",
    "ConsistencyEvidenceUnavailable",
    "ConsistencyStatus",
    "EstimateReport",
    "EvidenceGap",
    "EvidenceReason",
    "InMemoryReadPort",
    "InventoryError",
    "InventoryService",
    "InventorySnapshot",
    "LegacyInventoryResult",
    "OpBytes",
    "PagePreview",
    "QuerySpec",
    "ReadPort",
    "ReadResult",
    "SnapshotHandle",
    "SnapshotVersionUnavailable",
    "VersionToken",
    "count_spec",
    "create_mongo_service",
    "display_projection",
    "legacy_sort",
    "legacy_store_preview",
    "page_spec",
    "stable_sort",
    "store_filter",
]


def create_mongo_service(
    uri: str,
    *,
    database: str,
    collection: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    page_count: int = 2,
    sort_field: str = DEFAULT_SORT_FIELD,
    display_fields: tuple[str, ...] = DEFAULT_DISPLAY_FIELDS,
    **client_kwargs: object,
) -> InventoryService:
    """Create an :class:`InventoryService` backed by a real MongoDB read port.

    The returned service owns the MongoClient; call ``service.port.close()``
    when done (the port is the :class:`~inventory.mongo_port.PyMongoReadPort`).
    """
    from inventory.mongo_port import PyMongoReadPort

    port = PyMongoReadPort.from_uri(
        uri,
        database=database,
        collection=collection,
        **client_kwargs,  # type: ignore[arg-type]
    )
    return InventoryService(
        port,
        page_size=page_size,
        page_count=page_count,
        sort_field=sort_field,
        display_fields=display_fields,
    )
