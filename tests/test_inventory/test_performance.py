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

"""Scoped repair must be far cheaper than a full rebuild.

The scenario holds more than 100,000 items spread across dozens of warehouses.
Repairing one small category must read and write at most a tenth of the rows a
full rebuild touches, because recovery rewrites one approved scope at a time.
"""

from __future__ import annotations

from cloudevents.inventory import EventType, ScopeKey

from .conftest import (
    AUTHORIZED_SOURCE,
    manifest_data,
    page_data,
    rows_by_sku,
    send,
)

WAREHOUSE_COUNT = 40
BIG_ITEMS_PER_SCOPE = 2500
SMALL_ITEMS_PER_SCOPE = 50


def _build_large_inventory(service) -> int:
    total = 0
    for index in range(WAREHOUSE_COUNT):
        warehouse = f"WH-{index:02d}"
        service.grant(AUTHORIZED_SOURCE, warehouse, "BIG")
        service.grant(AUTHORIZED_SOURCE, warehouse, "SMALL")

        send(
            service,
            f"m-{warehouse}-big",
            EventType.MANIFEST,
            manifest_data(warehouse, "BIG", 1, page_count=1),
        )
        big_items = [
            {"sku": f"{warehouse}-big-{sku_index:04d}", "quantity": sku_index}
            for sku_index in range(BIG_ITEMS_PER_SCOPE)
        ]
        total += len(big_items)
        send(
            service,
            f"p-{warehouse}-big",
            EventType.PAGE,
            page_data(
                warehouse, "BIG", 2, f"m-{warehouse}-big", 1, 1, big_items
            ),
        )

        send(
            service,
            f"m-{warehouse}-small",
            EventType.MANIFEST,
            manifest_data(warehouse, "SMALL", 1, page_count=1),
        )
        small_items = [
            {"sku": f"{warehouse}-small-{sku_index:02d}", "quantity": sku_index}
            for sku_index in range(SMALL_ITEMS_PER_SCOPE)
        ]
        total += len(small_items)
        send(
            service,
            f"p-{warehouse}-small",
            EventType.PAGE,
            page_data(
                warehouse, "SMALL", 2, f"m-{warehouse}-small", 1, 1, small_items
            ),
        )
    return total


def test_small_scope_repair_is_under_one_tenth_of_full_rebuild(service) -> None:
    total_items = _build_large_inventory(service)
    assert total_items >= 100_000
    assert WAREHOUSE_COUNT >= 30

    service.store.reset_io()
    full_report = service.recover()
    full_io = service.store.io_snapshot()
    assert len(full_report.materialized_scopes) == WAREHOUSE_COUNT * 2
    assert full_io.rows_written >= total_items

    # A new, complete volume for one small category changes a single scope.
    target_warehouse = "WH-07"
    target_scope = ScopeKey(target_warehouse, "SMALL")
    send(
        service,
        "m-WH-07-small-v2",
        EventType.MANIFEST,
        manifest_data(target_warehouse, "SMALL", 100, page_count=1),
    )
    changed_items = [
        {"sku": f"{target_warehouse}-small-{sku_index:02d}",
         "quantity": 1_000 + sku_index}
        for sku_index in range(SMALL_ITEMS_PER_SCOPE)
    ]
    send(
        service,
        "p-WH-07-small-v2",
        EventType.PAGE,
        page_data(
            target_warehouse,
            "SMALL",
            101,
            "m-WH-07-small-v2",
            1,
            1,
            changed_items,
        ),
    )

    service.store.reset_io()
    repair_report = service.recover(scopes=[target_scope])
    repair_io = service.store.io_snapshot()

    assert repair_report.materialized_scopes == [target_scope]
    assert repair_io.rows_read <= full_io.rows_read / 10
    assert repair_io.rows_written <= full_io.rows_written / 10
    # Only the small scope changed; big scopes were never rewritten.
    assert rows_by_sku(service, target_scope) == {
        item["sku"]: item["quantity"] for item in changed_items
    }
    untouched = ScopeKey(target_warehouse, "BIG")
    assert service.scope_rows(untouched)[0].quantity == 0


def test_full_rebuild_touches_every_scope_but_repair_touches_one(service) -> None:
    _build_large_inventory(service)
    service.recover()

    target_scope = ScopeKey("WH-11", "SMALL")
    send(
        service,
        "d-WH-11-small",
        EventType.DELTA,
        {
            "warehouse": "WH-11",
            "category": "SMALL",
            "sequence": 50,
            "ops": [{"op": "upsert", "sku": "WH-11-small-00", "quantity": 4242}],
        },
    )

    service.store.reset_io()
    report = service.recover(scopes=[target_scope])
    io = service.store.io_snapshot()

    assert report.materialized_scopes == [target_scope]
    assert report.deltas_applied == 1
    # A scoped repair reads only events/rows of that single scope.
    assert io.rows_read < SMALL_ITEMS_PER_SCOPE * 10
    assert rows_by_sku(service, target_scope)["WH-11-small-00"] == 4242
