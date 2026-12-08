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

from cloudevents.core.formats.json import JSONFormat
from cloudevents.settlement.events import make_event
from cloudevents.settlement.inbox import EventInbox

DAY = "2026-12-08"


def test_events_round_trip_through_sdk(inbox: EventInbox) -> None:
    event = make_event("source-a", 1, DAY, qty=3)
    record, created = inbox.ingest(event)
    assert created
    # The stored record parses back into a real SDK CloudEvent.
    parsed = record.event
    assert parsed.get_source() == "source-a"
    assert parsed.get_subject() == DAY
    assert parsed.get_data()["qty"] == 3
    assert JSONFormat().write(parsed) == JSONFormat().write(event)


def test_ingest_is_idempotent_on_event_id_and_content(inbox: EventInbox) -> None:
    event = make_event("source-a", 1, DAY)
    assert inbox.ingest(event)[1]
    assert not inbox.ingest(event)[1]
    assert inbox.ingest_batch([event, make_event("source-b", 1, DAY)]) == 1
    assert inbox.total_events(DAY) == 2


def test_same_source_seq_keeps_snapshot_and_revision(inbox: EventInbox) -> None:
    snapshot = make_event("source-a", 1, DAY, op="snapshot", qty=10)
    revision = make_event(
        "source-a",
        1,
        DAY,
        op="snapshot",
        qty=11,
        rev=1,
        event_id="source-a-1-1-snapshot",
    )
    inbox.ingest_batch([snapshot, revision])
    records = list(inbox.stream(DAY))
    assert len(records) == 2
    assert {record.event_id for record in records} == {
        snapshot.get_id(),
        revision.get_id(),
    }


def test_ack_gate_simulates_delayed_receipt(inbox: EventInbox) -> None:
    inbox.ingest_batch([make_event("source-a", seq, DAY) for seq in range(1, 4)])
    records = list(inbox.stream(DAY))
    inbox.set_ack_gate(lambda record: record.seq != 2)

    assert inbox.ack(records[1]) is None
    assert inbox.unacked_sources(DAY) == {"source-a": 3}

    acked = inbox.ack_batch(records)
    assert acked == 2
    assert inbox.unacked_sources(DAY) == {"source-a": 1}

    inbox.set_ack_gate(None)
    receipt = inbox.ack(records[1])
    assert receipt is not None
    assert receipt.high_watermark == 3
    assert receipt.acked_count == 3
    assert inbox.unacked_sources(DAY) == {}


def test_receipts_are_scoped_per_business_day(inbox: EventInbox) -> None:
    inbox.ingest_batch(
        [
            make_event("source-a", 1, "2026-12-08"),
            make_event("source-a", 1, "2026-12-09"),
        ]
    )
    records = list(inbox.stream("2026-12-08"))
    inbox.ack_batch(records)
    day_one = inbox.get_receipt("2026-12-08", "source-a")
    assert day_one is not None and day_one.acked_count == 1
    assert inbox.get_receipt("2026-12-09", "source-a") is None


def test_stream_filters_and_read_counter(inbox: EventInbox) -> None:
    inbox.ingest_batch([make_event("source-a", seq, DAY) for seq in range(1, 6)])
    inbox.reset_read_counter()
    slice_records = list(inbox.stream(DAY, source="source-a", seq_from=2, seq_to=3))
    assert [record.seq for record in slice_records] == [2, 3]
    assert inbox.reads == 2

    inbox.ack_batch(slice_records)
    unacked = list(inbox.stream(DAY, include_acked=False))
    assert [record.seq for record in unacked] == [1, 4, 5]

    inbox.reset_read_counter()
    list(inbox.stream(DAY, count_reads=False))
    assert inbox.reads == 0


def test_reopen_inbox_preserves_state(paths: dict[str, Path]) -> None:
    with EventInbox(paths["db"]) as store:
        store.ingest(make_event("source-a", 1, DAY))
    with EventInbox(paths["db"]) as reopened:
        assert reopened.total_events(DAY) == 1
        assert reopened.get_receipt(DAY, "source-a") is None


def test_event_requires_subject_and_seq(inbox: EventInbox) -> None:
    bad = make_event("source-a", 1, DAY)
    bad.get_attributes().pop("subject")
    with pytest.raises(ValueError):
        inbox.ingest(bad)
