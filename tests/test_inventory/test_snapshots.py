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

"""Published snapshots stay re-openable from their original receipts."""

from __future__ import annotations

import pytest

from cloudevents.inventory import (
    EventType,
    InventoryService,
    InvalidEventError,
    ScopeKey,
    Store,
)

from .conftest import (
    WAREHOUSE,
    delta_data,
    manifest_data,
    page_data,
    rows_by_sku,
    send,
)


def _seed(service) -> None:
    send(
        service,
        "m-1",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 1, page_count=1),
    )
    send(
        service,
        "p-1",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            2,
            "m-1",
            1,
            1,
            [{"sku": "a-1", "quantity": 10}, {"sku": "a-2", "quantity": 20}],
        ),
    )


def test_snapshot_reopens_with_original_rows_after_later_changes(service) -> None:
    _seed(service)
    service.recover()
    published = service.publish_snapshot("release-2026-11")

    # Later recovery changes the live ledger.
    send(
        service,
        "d-1",
        EventType.DELTA,
        delta_data(
            WAREHOUSE,
            "CAT-A",
            9,
            [
                {"op": "upsert", "sku": "a-1", "quantity": 999},
                {"op": "delete", "sku": "a-2"},
            ],
        ),
    )
    service.recover()
    assert rows_by_sku(service, ScopeKey(WAREHOUSE, "CAT-A")) == {"a-1": 999}

    reopened = service.reopen_snapshot(published.receipt_hash)
    assert {row.sku: row.quantity for row in reopened} == {
        "a-1": 10,
        "a-2": 20,
    }
    assert published.row_count == 2
    assert published.scope_count == 1
    assert published.label == "release-2026-11"


def test_snapshot_survives_a_new_process(tmp_path, service) -> None:
    _seed(service)
    service.recover()
    published = service.publish_snapshot("release-durable")
    db_path = service.store.path
    service.store.close()

    store = Store(db_path)
    try:
        fresh_service = InventoryService(store)
        rows = fresh_service.reopen_snapshot(published.receipt_hash)
        assert {row.sku: row.quantity for row in rows} == {
            "a-1": 10,
            "a-2": 20,
        }
    finally:
        store.close()


def test_unknown_snapshot_receipt_is_rejected(service) -> None:
    with pytest.raises(InvalidEventError):
        service.reopen_snapshot("deadbeef")


def test_same_content_under_same_label_has_stable_receipt(service) -> None:
    _seed(service)
    service.recover()
    first = service.publish_snapshot("same-label")
    second = service.publish_snapshot("same-label")
    assert first.receipt_hash == second.receipt_hash
