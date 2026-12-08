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

"""Shared fixtures and builders for inventory recovery tests."""

from __future__ import annotations

from typing import Any, Mapping

import pytest

from cloudevents.inventory import (
    EventType,
    InventoryService,
    MessageMode,
    Receipt,
    ScopeKey,
    Store,
    build_message,
)

AUTHORIZED_SOURCE = "erp://inventory-reader"
OTHER_SOURCE = "erp://warehouse-team"
UNAUTHORIZED_SOURCE = "crm://sales-bot"
WAREHOUSE = "WH-1"


@pytest.fixture
def store(tmp_path: pytest.TempPathFactory) -> Store:
    db_path = str(tmp_path / "inventory.db")
    opened = Store(db_path)
    yield opened
    opened.close()


@pytest.fixture
def service(store: Store) -> InventoryService:
    svc = InventoryService(store)
    svc.grant(AUTHORIZED_SOURCE, WAREHOUSE, "CAT-A")
    svc.grant(AUTHORIZED_SOURCE, WAREHOUSE, "CAT-B")
    svc.grant(AUTHORIZED_SOURCE, WAREHOUSE, "CAT-C")
    svc.grant(OTHER_SOURCE, WAREHOUSE, "CAT-B")
    return svc


def manifest_data(
    warehouse: str,
    category: str,
    sequence: int,
    page_count: int,
) -> dict[str, Any]:
    return {
        "warehouse": warehouse,
        "category": category,
        "sequence": sequence,
        "page_count": page_count,
    }


def page_data(
    warehouse: str,
    category: str,
    sequence: int,
    manifest_id: str,
    page: int,
    page_count: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "warehouse": warehouse,
        "category": category,
        "sequence": sequence,
        "manifest_id": manifest_id,
        "page": page,
        "page_count": page_count,
        "items": items,
    }


def delta_data(
    warehouse: str,
    category: str,
    sequence: int,
    ops: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "warehouse": warehouse,
        "category": category,
        "sequence": sequence,
        "ops": ops,
    }


def send(
    service: InventoryService,
    event_id: str,
    event_type: EventType,
    data: Mapping[str, Any],
    *,
    source: str = AUTHORIZED_SOURCE,
    mode: MessageMode = MessageMode.STRUCTURED,
) -> Receipt:
    request = build_message(mode, event_id, source, event_type.value, data)
    return service.ingest_http(request.headers, request.body)


def rows_by_sku(service: InventoryService, scope: ScopeKey) -> dict[str, int]:
    return {row.sku: row.quantity for row in service.scope_rows(scope)}
