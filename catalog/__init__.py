"""Price-catalog publishing ledger.

The package reproduces the supplier price-catalog workflow described in the
audit scenario:

- feeds arrive as incremental, half-page or full files;
- incremental / half-page feeds never remove items, while a full feed only
  revokes items that are absent from it when absence revocation has been
  explicitly authorized for that feed;
- finance may sign standalone manual corrections (e.g. weekend prices) which
  override the formal-price column until the correction is cancelled;
- every publication is an immutable snapshot carrying both the formal
  (正式价) and trial (试算价) columns, so historical pages and the evidence
  they were based on stay openable after later changes.
"""

from catalog.core import (
    CatalogLedger,
    DayKind,
    FeedFile,
    FeedItem,
    FeedKind,
    ManualCorrection,
    PriceSet,
    Publication,
    PublishedRow,
)

__all__ = [
    "CatalogLedger",
    "DayKind",
    "FeedFile",
    "FeedItem",
    "FeedKind",
    "ManualCorrection",
    "PriceSet",
    "Publication",
    "PublishedRow",
]
