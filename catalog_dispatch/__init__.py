"""catalog_dispatch — shared detail fetch coordination for inventory catalogs.

Implements request coalescing for categories waiting on the same resolved
detail address, cancellation isolation (one side cancels, the other is still
delivered on the original request), base-URL sensitive relative link
resolution, shift-scoped ledgers with late-body suppression, and persistent
category-to-source relationships across shifts.

The package depends only on the Python standard library.
"""

from .links import address_key, resolve_link, site_origin
from .models import (
    AuditReport,
    CancelRecord,
    Category,
    Confirmation,
    FetchRecord,
    FetchResponse,
    OrphanRecord,
    ShiftRecord,
)
from .coordinator import (
    CancelledError as CatalogCancelledError,
    CatalogCoordinator,
    FetchJob,
    Subscription,
)
from .async_bridge import AsyncCatalogCoordinator
from .transport import CallableTransport, HttpTransport, ScriptedCall, ScriptedTransport, Transport, TransportError

__version__ = "1.0.0"

# Descriptive aliases for the same canonical concepts.
InventoryCatalog = CatalogCoordinator
InventoryCoordinator = CatalogCoordinator
DetailRequestCoordinator = CatalogCoordinator
SharedDetailCoordinator = CatalogCoordinator
FetchCoordinator = CatalogCoordinator
RequestCoalescer = CatalogCoordinator
SharedRequestCoordinator = CatalogCoordinator
CatalogFetchCoordinator = CatalogCoordinator
InventoryDispatch = CatalogCoordinator
CatalogService = CatalogCoordinator
DispatchCoordinator = CatalogCoordinator
InventoryCategory = Category
Material = FetchResponse
ReconciliationReport = AuditReport
ShiftLedger = ShiftRecord
FakeTransport = ScriptedTransport
ScriptedServer = ScriptedTransport

__all__ = [
    "resolve_link",
    "site_origin",
    "address_key",
    "AuditReport",
    "CancelRecord",
    "Category",
    "Confirmation",
    "FetchRecord",
    "FetchResponse",
    "OrphanRecord",
    "ShiftRecord",
    "ShiftLedger",
    "CatalogCoordinator",
    "InventoryCatalog",
    "InventoryCoordinator",
    "DetailRequestCoordinator",
    "SharedDetailCoordinator",
    "FetchCoordinator",
    "RequestCoalescer",
    "SharedRequestCoordinator",
    "CatalogFetchCoordinator",
    "InventoryDispatch",
    "CatalogService",
    "DispatchCoordinator",
    "InventoryCategory",
    "Material",
    "ReconciliationReport",
    "CatalogCancelledError",
    "CancelledError",
    "FetchJob",
    "Subscription",
    "AsyncCatalogCoordinator",
    "Transport",
    "ScriptedTransport",
    "ScriptedServer",
    "FakeTransport",
    "ScriptedCall",
    "HttpTransport",
    "CallableTransport",
    "TransportError",
    "__version__",
]

CancelledError = CatalogCancelledError
