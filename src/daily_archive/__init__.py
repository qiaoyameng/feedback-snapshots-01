"""Daily report archive: polymorphic intake, SQLite storage, stable browsing.

The two read paths are intentionally separate:

``Archive.get_item`` / ``Archive.find_by_display``
    Details.  Always include the raw JSON scalar (``2`` vs ``"02"``), the
    rendered code, the region and the category status.

``Archive.page`` / ``Archive.neighbors``
    Browsing.  Ordered numeric-region first, text-region second, missing
    codes last inside each region, ties broken by the original item id.  The
    cursor is an original item id, so same-code and cross-region boundaries
    never skip an item and repeated requests keep their position.
"""

from .archive import SCHEMA_VERSION, Archive
from .models import (
    AmbiguousCodeError,
    ArchiveError,
    ArchiveItem,
    CategoryStatus,
    CodeKind,
    InvalidCursorError,
    InvalidReportError,
    Page,
    PageRequest,
    ReadStats,
    Region,
    SortRegion,
    SourceIdentity,
    build_item,
    classify_region,
    coerce_item,
)

__version__ = "0.1.0"

__all__ = [
    "SCHEMA_VERSION",
    "AmbiguousCodeError",
    "Archive",
    "ArchiveError",
    "ArchiveItem",
    "CategoryStatus",
    "CodeKind",
    "InvalidCursorError",
    "InvalidReportError",
    "Page",
    "PageRequest",
    "ReadStats",
    "Region",
    "SortRegion",
    "SourceIdentity",
    "build_item",
    "classify_region",
    "coerce_item",
]
