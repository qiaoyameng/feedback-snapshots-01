"""Local, verifiable reconciliation scenario built on marshmallow contracts."""

from __future__ import annotations

from reconcile.authz import READ_ONLY, WRITE, AuthorizationRegistry
from reconcile.errors import (
    AuthorizationError,
    ContractError,
    PersistenceError,
    ReconciliationError,
    RuleViolationError,
    VersionConflictError,
)
from reconcile.ledger import (
    DurableLedger,
    InMemoryLedger,
    Order,
    OrderLine,
    order_digest,
)
from reconcile.materials import (
    BoardMaterial,
    CorrectionLine,
    CorrectionMaterial,
    ItemFragment,
    board_fragment_rows,
    correction_fragment_rows,
    dump_board,
    dump_correction,
    parse_board,
    parse_correction,
)
from reconcile.rules import (
    GroupBalanceCap,
    RuleBook,
    TotalBalanceCap,
    UniqueLineNumbers,
)
from reconcile.scenario import (
    board_from_order,
    build_large_order,
    build_order,
    correction_from_order,
)
from reconcile.service import (
    Decision,
    Receipt,
    ReconciliationService,
    ReplayResult,
    legacy_fragment_entrypoint,
)

__all__ = [
    "READ_ONLY",
    "WRITE",
    "AuthorizationError",
    "AuthorizationRegistry",
    "BoardMaterial",
    "ContractError",
    "CorrectionLine",
    "CorrectionMaterial",
    "Decision",
    "DurableLedger",
    "GroupBalanceCap",
    "InMemoryLedger",
    "ItemFragment",
    "Order",
    "OrderLine",
    "PersistenceError",
    "Receipt",
    "ReconciliationError",
    "ReconciliationService",
    "ReplayResult",
    "RuleBook",
    "RuleViolationError",
    "TotalBalanceCap",
    "UniqueLineNumbers",
    "VersionConflictError",
    "board_fragment_rows",
    "board_from_order",
    "build_large_order",
    "build_order",
    "correction_fragment_rows",
    "correction_from_order",
    "dump_board",
    "dump_correction",
    "legacy_fragment_entrypoint",
    "order_digest",
    "parse_board",
    "parse_correction",
]
