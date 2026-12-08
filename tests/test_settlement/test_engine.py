#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from pathlib import Path

import pytest

from cloudevents.core.v1.event import CloudEvent
from cloudevents.settlement.engine import SettlementEngine
from cloudevents.settlement.events import make_event
from cloudevents.settlement.exceptions import (
    ReceiptsPendingError,
    SettlementIncompleteError,
    SettlementIntegrityError,
)
from cloudevents.settlement.inbox import EventInbox

DAY = "2026-12-08"
EXPECTED = {"source-a": 5, "source-b": 5}


def _base_volume() -> list[CloudEvent]:
    events = []
    for source in ("source-a", "source-b"):
        for seq in range(1, 6):
            events.append(make_event(source, seq, DAY, key=f"{source}-k{seq}", qty=seq))
    return events


def test_snapshot_boundary_and_late_revision_counted_once(
    inbox: EventInbox, engine: SettlementEngine
) -> None:
    events = [
        # Snapshot of key K crossing the earlier snapshot boundary.
        make_event(
            "source-a",
            1,
            DAY,
            key="K",
            op="snapshot",
            qty=100,
            event_id="K-snapshot",
        ),
        # Increment of the same key, already in the next round but back-filled.
        make_event(
            "source-a",
            2,
            DAY,
            key="K",
            op="increment",
            qty=5,
            event_id="K-increment",
        ),
        # Same revision delivered through both snapshot and increment channels
        # with distinct ids and the same sequence: only one may take effect.
        make_event(
            "source-a",
            3,
            DAY,
            key="K",
            op="increment",
            rev=1,
            qty=7,
            event_id="K-revision-snapshot-channel",
        ),
        make_event(
            "source-a",
            3,
            DAY,
            key="K",
            op="increment",
            rev=1,
            qty=7,
            event_id="K-revision-increment-channel",
        ),
        make_event("source-b", 1, DAY, key="B1", qty=2),
    ]
    inbox.ingest_batch(events)

    manifest = engine.settle(DAY, {"source-a": 3, "source-b": 1})

    assert manifest.valid_count == 2
    assert manifest.statistics["total_qty"] == 114  # 100 + 5 + 7, and 2
    assert manifest.revision_count == 2
    included = [item for item in manifest.evidence if item.included]
    excluded = [item for item in manifest.evidence if not item.included]
    assert len(manifest.evidence) == 5
    assert len(included) == 4  # one winning record per (source, seq)
    assert len(excluded) == 1
    assert excluded[0].source == "source-a" and excluded[0].seq == 3
    assert manifest.duplicate_skips == 0


def test_under_delivery_reports_gap_then_completes(
    inbox: EventInbox, engine: SettlementEngine
) -> None:
    inbox.ingest_batch(_base_volume()[:-1])  # drop source-b seq 5
    with pytest.raises(SettlementIncompleteError) as exc:
        engine.settle(DAY, EXPECTED)
    assert exc.value.gaps[0].source == "source-b"
    assert exc.value.gaps[0].missing == 1

    forced = engine.settle(DAY, EXPECTED, force_publish=True)
    assert forced.version == 1
    assert [(gap.source, gap.first_seq) for gap in forced.gaps] == [("source-b", 5)]

    inbox.ingest(make_event("source-b", 5, DAY, key="source-b-k5", qty=5))
    completed = engine.settle(DAY, EXPECTED)
    assert completed.version == 2
    assert completed.gaps == ()
    assert completed.valid_count == 10


def test_delayed_receipts_block_until_acked(
    inbox: EventInbox, engine: SettlementEngine, paths: dict[str, Path]
) -> None:
    inbox.ingest_batch(_base_volume())
    inbox.set_ack_gate(lambda record: record.source != "source-b")
    with pytest.raises(ReceiptsPendingError) as exc:
        engine.settle(DAY, EXPECTED)
    assert exc.value.pending == {"source-b": 5}

    inbox.set_ack_gate(None)
    manifest = engine.settle(DAY, EXPECTED)
    assert manifest.valid_count == 10
    receipts = {receipt.source: receipt for receipt in manifest.receipts}
    assert receipts["source-b"].acked_count == 5


def test_adjacent_versions_keep_chain_and_old_version_reopens(
    inbox: EventInbox, engine: SettlementEngine
) -> None:
    inbox.ingest_batch(_base_volume())
    first = engine.settle(DAY, EXPECTED)
    assert first.version == 1 and first.previous_manifest_digest is None

    inbox.ingest(
        make_event(
            "source-a",
            6,
            DAY,
            key="source-a-k6",
            qty=6,
            event_id="source-a-6-late",
        )
    )
    second = engine.settle(DAY, {"source-a": 6, "source-b": 5})
    assert second.version == 2
    assert second.previous_manifest_digest == first.digest()

    reopened_one = engine.reopen(DAY, version=1)
    reopened_two = engine.reopen(DAY)
    assert reopened_one.verified and reopened_two.verified
    assert reopened_two.chain_valid
    assert engine.list_versions(DAY) == [1, 2]


def test_reopen_detects_tampered_manifest(
    inbox: EventInbox, engine: SettlementEngine
) -> None:
    inbox.ingest_batch(_base_volume())
    engine.settle(DAY, EXPECTED)
    target = engine._manifest_path(DAY, 1)
    import json

    payload = json.loads(target.read_bytes())
    payload["valid_count"] += 1
    target.write_text(json.dumps(payload))
    with pytest.raises(SettlementIntegrityError):
        engine.reopen(DAY, version=1)


def test_patch_carries_ranges_and_signed_statistics(
    inbox: EventInbox, engine: SettlementEngine
) -> None:
    inbox.ingest_batch(_base_volume())
    first = engine.settle(DAY, EXPECTED)
    inbox.ingest(
        make_event(
            "source-b",
            6,
            DAY,
            key="source-b-k6",
            qty=9,
            event_id="source-b-6-late",
        )
    )
    inbox.reset_read_counter()
    second = engine.patch(DAY, "source-b", 6, 6)

    assert inbox.reads == 1
    assert second.based_on_version == 1
    assert second.carried_statistics == first.statistics
    ranges = {item.source: item for item in second.sources}
    assert ranges["source-b"].last_seq == 6
    assert ranges["source-a"] == next(
        item for item in first.sources if item.source == "source-a"
    )
    assert second.statistics["valid_count"] == first.valid_count + 1
    assert engine.reopen(DAY).verified
