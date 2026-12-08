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

"""Scope-aware inventory recovery over HTTP CloudEvents.

Public entry points:

* :class:`~cloudevents.inventory.engine.InventoryService` — ingestion and
  per-scope recovery backed by a durable store;
* :class:`~cloudevents.inventory.store.Store` — SQLite durable storage with
  crash checkpoints;
* :func:`~cloudevents.inventory.events.parse_http_event` — SDK-backed parsing
  of binary and structured HTTP CloudEvents;
* :mod:`cloudevents.inventory.messages` — SDK-backed message builders.
"""

from .engine import InventoryService
from .errors import (
    InvalidEventError,
    InventoryError,
    RecoveryError,
    UnauthorizedSourceError,
)
from .events import parse_http_event
from .messages import (
    HTTPRequest,
    build_binary_message,
    build_message,
    build_structured_message,
)
from .model import (
    DeltaOp,
    EventType,
    IOCounter,
    InventoryItem,
    LedgerRow,
    MessageMode,
    PublishedReceipt,
    Receipt,
    ReceivedEvent,
    RecoveryReport,
    ScopeKey,
)
from .store import Store

__all__ = [
    "DeltaOp",
    "EventType",
    "HTTPRequest",
    "IOCounter",
    "InvalidEventError",
    "InventoryError",
    "InventoryItem",
    "InventoryService",
    "LedgerRow",
    "MessageMode",
    "PublishedReceipt",
    "Receipt",
    "ReceivedEvent",
    "RecoveryError",
    "RecoveryReport",
    "ScopeKey",
    "Store",
    "UnauthorizedSourceError",
    "build_binary_message",
    "build_message",
    "build_structured_message",
    "parse_http_event",
]
