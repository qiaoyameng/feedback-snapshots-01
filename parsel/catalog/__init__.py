"""Offline catalog collection built on top of :mod:`parsel`.

Two catalogs can share one actual request and one stored response while each
interprets successors through its own columns, pagination parameters and
issues. All state is durable so an interrupted run resumes without dropping
branches or duplicating rows, and a list is published only when every
declared branch of an issue has termination evidence.
"""

from __future__ import annotations

from parsel.catalog.engine import Collector
from parsel.catalog.model import (
    BranchSpec,
    BranchStatus,
    CatalogSpec,
    FetchFailedError,
    FetchOutcome,
    Gap,
    IncompleteListError,
    IssueIndex,
    Manifest,
    PageInterpretation,
    Product,
    ProductRecord,
    RefetchPlan,
    RequestTicket,
)
from parsel.catalog.store import CatalogStore, ResponseConflict
from parsel.catalog.verify import (
    AcceptanceError,
    accept_manifest,
    accept_response,
    verify_provenance,
)

__all__ = [
    "AcceptanceError",
    "BranchSpec",
    "BranchStatus",
    "CatalogSpec",
    "CatalogStore",
    "Collector",
    "FetchFailedError",
    "FetchOutcome",
    "Gap",
    "IncompleteListError",
    "IssueIndex",
    "Manifest",
    "PageInterpretation",
    "Product",
    "ProductRecord",
    "RefetchPlan",
    "RequestTicket",
    "ResponseConflict",
    "accept_manifest",
    "accept_response",
    "verify_provenance",
]
