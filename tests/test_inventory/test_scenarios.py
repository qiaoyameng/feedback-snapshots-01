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

"""End-to-end recovery scenarios.

These cover the exact failure story: a latest recovery volume signs two
categories of one warehouse, one page is missing, another category is signed
by an unauthorized source, and a late older baseline must not clobber newer
valid increments.  Complete proofs for other warehouses arrive independently.
"""

from __future__ import annotations

from cloudevents.inventory import (
    EventType,
    MessageMode,
    ScopeKey,
)

from .conftest import (
    AUTHORIZED_SOURCE,
    OTHER_SOURCE,
    UNAUTHORIZED_SOURCE,
    WAREHOUSE,
    delta_data,
    manifest_data,
    page_data,
    rows_by_sku,
    send,
)

SCOPE_A = ScopeKey(WAREHOUSE, "CAT-A")
SCOPE_B = ScopeKey(WAREHOUSE, "CAT-B")
SCOPE_C = ScopeKey(WAREHOUSE, "CAT-C")
SCOPE_OTHER = ScopeKey("WH-2", "CAT-A")


def _seed_two_page_scope(
    service, manifest_id: str = "m-a", *, source=AUTHORIZED_SOURCE
) -> None:
    send(
        service,
        manifest_id,
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 1, page_count=2),
        source=source,
        mode=MessageMode.BINARY,
    )
    send(
        service,
        f"{manifest_id}-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            2,
            manifest_id,
            1,
            2,
            [{"sku": "a-1", "quantity": 10}, {"sku": "a-2", "quantity": 20}],
        ),
        source=source,
    )
    send(
        service,
        f"{manifest_id}-p2",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            3,
            manifest_id,
            2,
            2,
            [{"sku": "a-3", "quantity": 30}],
        ),
        source=source,
        mode=MessageMode.BINARY,
    )


def test_complete_scope_materializes_baseline_and_applies_newer_deltas(service) -> None:
    _seed_two_page_scope(service)
    send(
        service,
        "d-a-1",
        EventType.DELTA,
        delta_data(
            WAREHOUSE,
            "CAT-A",
            10,
            [
                {"op": "upsert", "sku": "a-1", "quantity": 11},
                {"op": "delete", "sku": "a-2"},
                {"op": "upsert", "sku": "a-4", "quantity": 40},
            ],
        ),
    )

    report = service.recover()
    assert report.materialized_scopes == [SCOPE_A]
    assert report.deltas_applied == 1
    assert report.rows_deleted == 1

    assert rows_by_sku(service, SCOPE_A) == {
        "a-1": 11,
        "a-3": 30,
        "a-4": 40,
    }
    deleted_basis = {
        row.sku: row.basis for row in service.scope_rows(SCOPE_A)
    }
    assert "a-2" not in deleted_basis


def test_missing_page_leaves_existing_rows_untouched(service) -> None:
    # First publish a correct, complete baseline.
    _seed_two_page_scope(service)
    service.recover()
    before = rows_by_sku(service, SCOPE_A)

    # A newer recovery volume arrives with two pages, but page 2 never comes.
    send(
        service,
        "m-a-v2",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 100, page_count=2),
    )
    send(
        service,
        "m-a-v2-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            101,
            "m-a-v2",
            1,
            2,
            [{"sku": "a-1", "quantity": 999}],
        ),
    )

    report = service.recover()
    assert report.skipped_incomplete == [SCOPE_A]
    assert report.materialized_scopes == []
    # The missing page must not be interpreted as "inventory emptied".
    assert rows_by_sku(service, SCOPE_A) == before


def test_unauthorized_source_cannot_sign_scope(service) -> None:
    # An unauthorized source signs the whole scope.
    _seed_two_page_scope(service, "m-bad", source=UNAUTHORIZED_SOURCE)

    report = service.recover()
    assert report.skipped_unauthorized == [SCOPE_A]
    assert service.scope_rows(SCOPE_A) == []

    receipt = service.receipt("m-bad")
    assert receipt is not None
    assert receipt.authorized is False


def test_partial_unauthorized_pages_do_not_complete_scope(service) -> None:
    _seed_two_page_scope(service)
    service.recover()
    before = rows_by_sku(service, SCOPE_A)

    # New volume: page 1 from the authorized reader, page 2 from an
    # unauthorized source. The scope must not be considered proven.
    send(
        service,
        "m-a-v3",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 200, page_count=2),
    )
    send(
        service,
        "m-a-v3-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 201, "m-a-v3", 1, 2,
            [{"sku": "a-1", "quantity": 1}],
        ),
    )
    send(
        service,
        "m-a-v3-p2",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 202, "m-a-v3", 2, 2,
            [{"sku": "a-3", "quantity": 2}],
        ),
        source=UNAUTHORIZED_SOURCE,
    )

    report = service.recover()
    assert report.skipped_incomplete == [SCOPE_A]
    assert rows_by_sku(service, SCOPE_A) == before


def test_late_older_manifest_cannot_overwrite_newer_deltas(service) -> None:
    # The current baseline is a high-sequence manifest plus an even newer delta.
    send(
        service,
        "m-new",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 10, page_count=2),
    )
    send(
        service,
        "m-new-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 11, "m-new", 1, 2,
            [{"sku": "a-1", "quantity": 10}, {"sku": "a-2", "quantity": 20}],
        ),
    )
    send(
        service,
        "m-new-p2",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 12, "m-new", 2, 2,
            [{"sku": "a-3", "quantity": 30}],
        ),
    )
    send(
        service,
        "d-new",
        EventType.DELTA,
        delta_data(
            WAREHOUSE, "CAT-A", 50,
            [{"op": "upsert", "sku": "a-1", "quantity": 777}],
        ),
    )
    service.recover()
    assert rows_by_sku(service, SCOPE_A)["a-1"] == 777

    # A stale baseline (older sequence) arrives late.
    send(
        service,
        "m-old",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 5, page_count=2),
        mode=MessageMode.BINARY,
    )
    send(
        service,
        "m-old-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 6, "m-old", 1, 2,
            [{"sku": "a-1", "quantity": 1}, {"sku": "a-2", "quantity": 2}],
        ),
        mode=MessageMode.BINARY,
    )
    send(
        service,
        "m-old-p2",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-A", 7, "m-old", 2, 2,
            [{"sku": "a-3", "quantity": 3}],
        ),
    )

    report = service.recover()
    # The newer manifest remains the chosen baseline; nothing is rebuilt.
    assert report.up_to_date_scopes == [SCOPE_A]
    assert rows_by_sku(service, SCOPE_A)["a-1"] == 777


def test_newer_valid_increments_are_counted_exactly_once(service) -> None:
    _seed_two_page_scope(service)
    send(
        service,
        "d-once",
        EventType.DELTA,
        delta_data(
            WAREHOUSE, "CAT-A", 20,
            [{"op": "upsert", "sku": "a-9", "quantity": 5}],
        ),
    )
    first = service.recover()
    assert first.deltas_applied == 1
    assert rows_by_sku(service, SCOPE_A)["a-9"] == 5

    # Re-delivering the same event id is a duplicate ...
    duplicate = send(
        service,
        "d-once",
        EventType.DELTA,
        delta_data(
            WAREHOUSE, "CAT-A", 20,
            [{"op": "upsert", "sku": "a-9", "quantity": 5}],
        ),
    )
    assert duplicate.duplicated is True

    # ... and repeated recovery never applies the delta a second time.
    second = service.recover()
    assert second.deltas_applied == 0
    assert second.up_to_date_scopes == [SCOPE_A]
    assert rows_by_sku(service, SCOPE_A)["a-9"] == 5


def test_scopes_of_different_warehouses_complete_independently(service) -> None:
    service.grant(AUTHORIZED_SOURCE, "WH-2", "CAT-A")
    _seed_two_page_scope(service)

    # Only WH-1 has proof initially.
    report = service.recover()
    assert report.materialized_scopes == [SCOPE_A]

    # The proof for the second warehouse arrives later, in its own time.
    send(
        service,
        "m-other",
        EventType.MANIFEST,
        manifest_data("WH-2", "CAT-A", 1, page_count=1),
    )
    send(
        service,
        "m-other-p1",
        EventType.PAGE,
        page_data(
            "WH-2", "CAT-A", 2, "m-other", 1, 1,
            [{"sku": "z-1", "quantity": 9}],
        ),
    )

    later = service.recover()
    assert later.materialized_scopes == [SCOPE_OTHER]
    assert rows_by_sku(service, SCOPE_OTHER) == {"z-1": 9}
    # The first warehouse remains intact and is not rebuilt.
    assert later.up_to_date_scopes == [SCOPE_A]


def test_other_authorized_source_may_sign_its_own_scope(service) -> None:
    send(
        service,
        "m-b",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-B", 1, page_count=1),
        source=OTHER_SOURCE,
    )
    send(
        service,
        "m-b-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE, "CAT-B", 2, "m-b", 1, 1,
            [{"sku": "b-1", "quantity": 4}],
        ),
        source=OTHER_SOURCE,
    )
    report = service.recover()
    assert report.materialized_scopes == [SCOPE_B]
    assert rows_by_sku(service, SCOPE_B) == {"b-1": 4}


def test_delta_older_than_baseline_is_ignored(service) -> None:
    _seed_two_page_scope(service)
    send(
        service,
        "d-stale",
        EventType.DELTA,
        delta_data(
            WAREHOUSE, "CAT-A", 0,
            [{"op": "upsert", "sku": "a-1", "quantity": 1}],
        ),
    )
    report = service.recover()
    assert report.deltas_applied == 0
    assert rows_by_sku(service, SCOPE_A)["a-1"] == 10
