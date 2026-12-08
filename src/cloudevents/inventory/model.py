#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Domain model for scope-aware inventory recovery.

Inventory is organised into *approved scopes*: a ``(warehouse, category)``
pair.  Every proof (manifest, page, delta) is carried by a CloudEvent and
claims exactly one scope.  A source may only sign proofs for scopes it is
approved for.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

INVENTORY_DOMAIN: Final[str] = "com.example.inventory"

WILDCARD_CATEGORY: Final[str] = "*"


class EventType(str, Enum):
    """CloudEvent ``type`` values understood by the inventory recovery service."""

    MANIFEST = f"{INVENTORY_DOMAIN}.manifest.v1"
    PAGE = f"{INVENTORY_DOMAIN}.page.v1"
    DELTA = f"{INVENTORY_DOMAIN}.delta.v1"


class DeltaOp(str, Enum):
    """Operations carried by an incremental delta event."""

    UPSERT = "upsert"
    DELETE = "delete"


class MessageMode(str, Enum):
    """HTTP CloudEvent content mode of an inbound message."""

    BINARY = "binary"
    STRUCTURED = "structured"


@dataclass(frozen=True)
class ScopeKey:
    """An approved inventory scope identified by warehouse and category."""

    warehouse: str
    category: str

    def as_tuple(self) -> tuple[str, str]:
        return self.warehouse, self.category


@dataclass(frozen=True)
class InventoryItem:
    """A single inventory row inside a scope."""

    sku: str
    quantity: int

    def __post_init__(self) -> None:
        if not isinstance(self.sku, str) or not self.sku:
            raise ValueError("sku must be a non-empty string")
        if not isinstance(self.quantity, int) or isinstance(self.quantity, bool):
            raise ValueError("quantity must be an integer")
        if self.quantity < 0:
            raise ValueError("quantity must be non-negative")


@dataclass(frozen=True)
class LedgerRow:
    """One materialised inventory row."""

    warehouse: str
    category: str
    sku: str
    quantity: int
    basis: str
    last_event_id: str
    last_sequence: int


@dataclass(frozen=True)
class ReceivedEvent:
    """A CloudEvent parsed and validated from an inbound HTTP message."""

    event_id: str
    source: str
    event_type: EventType
    scope: ScopeKey
    sequence: int
    data: dict[str, Any]
    mode: MessageMode
    receipt_hash: str
    raw_headers: dict[str, str]
    raw_body: bytes


@dataclass(frozen=True)
class Receipt:
    """Durable ingestion acknowledgement returned to the sender."""

    event_id: str
    receipt_hash: str
    event_type: str
    warehouse: str
    category: str
    sequence: int
    mode: str
    durable: bool = True
    duplicated: bool = False
    authorized: bool = True
    superseded: bool = False


@dataclass(frozen=True)
class PublishedReceipt:
    """Receipt for an immutable published inventory snapshot."""

    receipt_hash: str
    label: str
    scope_count: int
    row_count: int
    created_at: str


@dataclass
class RecoveryReport:
    """Outcome of a recovery pass over the durable event log."""

    materialized_scopes: list[ScopeKey] = field(default_factory=list)
    skipped_incomplete: list[ScopeKey] = field(default_factory=list)
    skipped_unauthorized: list[ScopeKey] = field(default_factory=list)
    up_to_date_scopes: list[ScopeKey] = field(default_factory=list)
    deltas_applied: int = 0
    rows_deleted: int = 0

    @property
    def touched_scopes(self) -> list[ScopeKey]:
        return (
            self.materialized_scopes
            + self.skipped_incomplete
            + self.skipped_unauthorized
        )


@dataclass
class IOCounter:
    """Logical persistent I/O accounting for recovery runs.

    ``rows_read`` / ``rows_written`` count inventory rows touched, while
    ``sqlite_changes`` mirrors the underlying SQLite write amplification.
    """

    rows_read: int = 0
    rows_written: int = 0
    statements: int = 0
    sqlite_changes: int = 0

    def reset(self) -> None:
        self.rows_read = 0
        self.rows_written = 0
        self.statements = 0
        self.sqlite_changes = 0


def canonical_receipt_hash(
    event_id: str,
    source: str,
    event_type: str,
    specversion: str,
    data: dict[str, Any],
) -> str:
    """Return a stable SHA-256 digest covering the full event envelope."""
    canonical = json.dumps(
        {
            "id": event_id,
            "source": source,
            "type": event_type,
            "specversion": specversion,
            "data": data,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def snapshot_hash(rows: list[LedgerRow], label: str) -> str:
    """Stable digest of a published snapshot, keying its durable receipt."""
    payload = {
        "label": label,
        "rows": [
            [row.warehouse, row.category, row.sku, row.quantity]
            for row in sorted(
                rows, key=lambda r: (r.warehouse, r.category, r.sku)
            )
        ],
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
