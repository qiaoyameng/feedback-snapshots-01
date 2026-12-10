"""Root-level facade for the inventory catalog dispatch scenario.

Re-exports the canonical :mod:`catalog_dispatch` API under inventory-domain
names, so callers can either use the package or ``import inventory`` from the
repository root.
"""

from catalog_dispatch import *  # noqa: F401,F403
from catalog_dispatch import (  # noqa: F401
    AsyncCatalogCoordinator,
    AuditReport,
    CancelRecord,
    Category,
    Confirmation,
    FetchJob,
    FetchRecord,
    FetchResponse,
    HttpTransport,
    OrphanRecord,
    ScriptedTransport,
    ShiftRecord,
    Subscription,
    Transport,
    address_key,
    resolve_link,
    site_origin,
)
from catalog_dispatch import CatalogCoordinator
from catalog_dispatch import CatalogCoordinator as CatalogService
from catalog_dispatch import CatalogCoordinator as DispatchCoordinator
from catalog_dispatch import CatalogCoordinator as FetchCoordinator
from catalog_dispatch import CatalogCoordinator as InventoryCatalog
from catalog_dispatch import CatalogCoordinator as InventoryCoordinator
from catalog_dispatch import CatalogCoordinator as InventoryDispatch
from catalog_dispatch import CatalogCoordinator as RequestCoalescer
from catalog_dispatch import CatalogCoordinator as SharedRequestCoordinator
from catalog_dispatch import Category as InventoryCategory
from catalog_dispatch import FetchResponse as InventoryMaterial
from catalog_dispatch import ScriptedTransport as InventoryTransport
from catalog_dispatch import ShiftRecord as ShiftLedger

__all__ = [
    "CatalogCoordinator",
    "InventoryCatalog",
    "InventoryCoordinator",
    "InventoryDispatch",
    "CatalogService",
    "DispatchCoordinator",
    "FetchCoordinator",
    "RequestCoalescer",
    "SharedRequestCoordinator",
    "InventoryCategory",
    "InventoryMaterial",
    "InventoryTransport",
    "ShiftLedger",
    "AsyncCatalogCoordinator",
    "Category",
    "FetchResponse",
    "ScriptedTransport",
    "HttpTransport",
    "Transport",
    "Subscription",
    "FetchJob",
    "ShiftRecord",
    "FetchRecord",
    "CancelRecord",
    "Confirmation",
    "OrphanRecord",
    "AuditReport",
    "resolve_link",
    "site_origin",
    "address_key",
]
