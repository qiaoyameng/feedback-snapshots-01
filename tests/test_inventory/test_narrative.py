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

"""Single end-to-end narrative matching the reported incident.

Timeline:

1. a previous release publishes a correct, complete snapshot;
2. two newer valid increment batches arrive after that release;
3. the latest recovery volume covers two categories of one warehouse: one
   page is missing, the other category is signed by an unauthorized source;
4. a stale, older baseline arrives late;
5. the complete proof for a different warehouse arrives afterwards.

The recovered ledger must keep proven rows, apply increments exactly once,
perform the authorized deletion, and leave unproven rows untouched, while the
published snapshot remains re-openable from its original receipt.
"""

from __future__ import annotations

from cloudevents.inventory import EventType, MessageMode, ScopeKey

from .conftest import (
    AUTHORIZED_SOURCE,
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
SCOPE_REMOTE = ScopeKey("WH-9", "CAT-A")


def test_full_incident_narrative(service) -> None:
    service.grant(AUTHORIZED_SOURCE, "WH-9", "CAT-A")

    # 1. Previous release: complete baseline, published with a receipt.
    send(
        service,
        "release-manifest",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 1, page_count=1),
        mode=MessageMode.BINARY,
    )
    send(
        service,
        "release-page",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            2,
            "release-manifest",
            1,
            1,
            [
                {"sku": "keep-1", "quantity": 100},
                {"sku": "keep-2", "quantity": 200},
                {"sku": "gone", "quantity": 5},
            ],
        ),
    )
    service.recover()
    release = service.publish_snapshot("previous-release")

    # 2. Two newer valid increment batches after the release.
    send(
        service,
        "delta-batch-1",
        EventType.DELTA,
        delta_data(
            WAREHOUSE,
            "CAT-A",
            10,
            [
                {"op": "upsert", "sku": "keep-1", "quantity": 110},
                {"op": "delete", "sku": "gone"},
            ],
        ),
        mode=MessageMode.BINARY,
    )
    send(
        service,
        "delta-batch-2",
        EventType.DELTA,
        delta_data(
            WAREHOUSE,
            "CAT-A",
            20,
            [{"op": "upsert", "sku": "new-sku", "quantity": 7}],
        ),
    )
    first_recovery = service.recover()
    expected = {"keep-1": 110, "keep-2": 200, "new-sku": 7}
    assert rows_by_sku(service, SCOPE_A) == expected
    assert first_recovery.deltas_applied == 2
    assert first_recovery.rows_deleted == 1

    # 3a. Re-sent recovery volume for CAT-A (older baseline sequence, arriving
    #     after the increments): one of two pages never arrives.
    send(
        service,
        "latest-manifest-a",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 5, page_count=2),
    )
    send(
        service,
        "latest-manifest-a-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            6,
            "latest-manifest-a",
            1,
            2,
            [{"sku": "keep-1", "quantity": 999999}],
        ),
        mode=MessageMode.BINARY,
    )

    # 3b. Latest volume for CAT-B is entirely signed by an unauthorized source.
    send(
        service,
        "latest-manifest-b",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-B", 5, page_count=1),
        source=UNAUTHORIZED_SOURCE,
    )
    send(
        service,
        "latest-manifest-b-p1",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-B",
            6,
            "latest-manifest-b",
            1,
            1,
            [{"sku": "rogue-row", "quantity": 1}],
        ),
        source=UNAUTHORIZED_SOURCE,
        mode=MessageMode.BINARY,
    )

    # 4. A stale, older baseline for CAT-A arrives late. Its sequence (0) is
    #    below the released manifest (1), so it can never become the baseline.
    send(
        service,
        "stale-manifest",
        EventType.MANIFEST,
        manifest_data(WAREHOUSE, "CAT-A", 0, page_count=1),
    )
    send(
        service,
        "stale-page",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            0,
            "stale-manifest",
            1,
            1,
            [{"sku": "keep-1", "quantity": 1}, {"sku": "keep-2", "quantity": 2}],
        ),
    )

    first_report = service.recover()
    assert first_report.skipped_incomplete == [SCOPE_A]
    assert first_report.skipped_unauthorized == [SCOPE_B]
    assert first_report.materialized_scopes == []

    # Missing page must not look like an empty inventory; rogue rows never land.
    assert rows_by_sku(service, SCOPE_A) == expected
    assert service.scope_rows(SCOPE_B) == []
    assert service.receipt("latest-manifest-b").authorized is False

    # Increments remain applied once even after another recovery pass.
    again = service.recover()
    assert again.deltas_applied == 0
    assert rows_by_sku(service, SCOPE_A) == expected

    # 5. The complete proof for the other warehouse arrives later.
    send(
        service,
        "remote-manifest",
        EventType.MANIFEST,
        manifest_data("WH-9", "CAT-A", 1, page_count=1),
        mode=MessageMode.BINARY,
    )
    send(
        service,
        "remote-page",
        EventType.PAGE,
        page_data(
            "WH-9",
            "CAT-A",
            2,
            "remote-manifest",
            1,
            1,
            [{"sku": "remote-1", "quantity": 42}],
        ),
    )
    second_report = service.recover()
    assert second_report.materialized_scopes == [SCOPE_REMOTE]
    assert second_report.skipped_incomplete == [SCOPE_A]
    assert second_report.skipped_unauthorized == [SCOPE_B]
    assert rows_by_sku(service, SCOPE_REMOTE) == {"remote-1": 42}
    assert rows_by_sku(service, SCOPE_A) == expected

    # The previous published result still reopens with its original rows.
    reopened = service.reopen_snapshot(release.receipt_hash)
    assert {row.sku: row.quantity for row in reopened} == {
        "keep-1": 100,
        "keep-2": 200,
        "gone": 5,
    }

    # When the missing page finally arrives, the new baseline plus all newer
    # deltas is materialized and the authorized deletion is reflected.
    send(
        service,
        "latest-manifest-a-p2",
        EventType.PAGE,
        page_data(
            WAREHOUSE,
            "CAT-A",
            102,
            "latest-manifest-a",
            2,
            2,
            [
                {"sku": "keep-2", "quantity": 222},
                {"sku": "keep-3", "quantity": 333},
            ],
        ),
    )
    final_report = service.recover()
    assert final_report.materialized_scopes == [SCOPE_A]
    final_rows = rows_by_sku(service, SCOPE_A)
    assert final_rows == {
        "keep-1": 110,
        "keep-2": 222,
        "keep-3": 333,
        "new-sku": 7,
    }
    assert "gone" not in final_rows
    # The two increment batches are replayed once against the new baseline;
    # the authorized deletion was already observed in the first recovery.
    assert final_report.deltas_applied == 2
    assert first_recovery.rows_deleted == 1
