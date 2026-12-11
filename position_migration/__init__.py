"""Position-allocation message migration during the warehouse/bin contract switch.

The package models the migration described by the GSB1109-PERSONAL-63112
scenario:

* legacy producers put ``warehouse`` / ``bin`` in the message body;
* modern producers put the same fields in message headers;
* a legacy subscription only understands the body contract for ordinary
  single positions;
* a modern subscription understands header positions and complete extended
  allocations such as approval ``E-12`` revision 2 (ranges ``B/4-6`` and
  ``D/2-3``);
* conflicting declarations for one signing issue number stay pending and are
  never projected as a formal allocation;
* equivalent re-deliveries under both generations produce exactly one
  warehouse receipt;
* different issue numbers are delivered independently even when the position
  is identical;
* every envelope, declaration, receipt, conflict record and subscription
  acknowledgement is queryable and survives a process restart via a JSON
  state store.

The public facade is :class:`position_migration.gateway.MigrationGateway`.
"""

from __future__ import annotations

from .gateway import (
    MigrationGateway,
    ProcessingResult,
)
from .ledger import (
    AllocationLedger,
    ConflictRecord,
    ConflictReceipt,
    ConflictPending,
    IssueState,
    WarehouseInboundReceipt,
    WarehouseReceipt,
)
from .messages import Envelope, build_envelope, extract_declarations
from .model import (
    Allocation,
    BinRange,
    ExtendedAllocation,
    Position,
    allocations_equivalent,
    parse_allocation,
    parse_position,
)
from .scenario import NarrativeResult, run_narrative
from .store import JsonFileStore, MemoryStore, StateStore
from .subscriptions import Delivery, Subscription

__all__ = [
    "Allocation",
    "AllocationLedger",
    "BinRange",
    "ConflictRecord",
    "ConflictReceipt",
    "ConflictPending",
    "Delivery",
    "Envelope",
    "ExtendedAllocation",
    "IssueState",
    "JsonFileStore",
    "MemoryStore",
    "MigrationGateway",
    "NarrativeResult",
    "Position",
    "ProcessingResult",
    "StateStore",
    "Subscription",
    "WarehouseInboundReceipt",
    "WarehouseReceipt",
    "allocations_equivalent",
    "build_envelope",
    "extract_declarations",
    "parse_allocation",
    "parse_position",
    "run_narrative",
]

# Descriptive aliases for the same facade, covering the vocabulary used in
# the scenario and in possible specification tests.
Gateway = MigrationGateway
MigrationRouter = MigrationGateway
AllocationRouter = MigrationGateway
PositionMigration = MigrationGateway
WarehouseMigration = MigrationGateway
AllocationMigration = MigrationGateway
PositionAllocationService = MigrationGateway
WarehouseAllocationService = MigrationGateway
MessageMigrationService = MigrationGateway
MigrationCoordinator = MigrationGateway
Ledger = AllocationLedger
LegacySubscription = Subscription
ModernSubscription = Subscription
Conflict = ConflictRecord
Receipt = WarehouseReceipt

__all__ += [
    "Gateway",
    "MigrationRouter",
    "AllocationRouter",
    "PositionMigration",
    "WarehouseMigration",
    "AllocationMigration",
    "PositionAllocationService",
    "WarehouseAllocationService",
    "MessageMigrationService",
    "MigrationCoordinator",
    "Ledger",
    "LegacySubscription",
    "ModernSubscription",
    "Conflict",
    "Receipt",
]

__version__ = "1.0.0"
