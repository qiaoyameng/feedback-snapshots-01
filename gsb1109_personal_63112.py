"""Task-id compatibility facade for GSB1109-PERSONAL-63112.

Canonical implementation: :mod:`position_migration`.
"""

from __future__ import annotations

from position_allocation import *  # noqa: F401,F403
from position_allocation import (  # noqa: F401
    MigrationGateway,
    Position,
    ExtendedAllocation,
    WarehouseReceipt,
    ConflictRecord,
    Delivery,
    Envelope,
    Subscription,
    run_narrative,
)

__all__ = [
    "MigrationGateway",
    "Position",
    "ExtendedAllocation",
    "WarehouseReceipt",
    "ConflictRecord",
    "Delivery",
    "Envelope",
    "Subscription",
    "run_narrative",
]
