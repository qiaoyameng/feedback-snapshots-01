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

import datetime

import pytest

from cloudevents.ledger import (
    DualLedger,
    MemoryStorage,
    StaleRevisionError,
    Storage,
)
from tests.test_ledger.conftest import BUSINESS_ZONE, make_envelope


@pytest.fixture()
def ledger() -> DualLedger:
    return DualLedger(MemoryStorage(), business_zone=BUSINESS_ZONE)


def test_time_less_original_is_pending_but_booked_on_receipt_day(ledger, utc):
    # Received 2026-03-08 00:30 +08:00 (night shift, just after local midnight).
    receipt = datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc)
    envelope = make_envelope("evt-night", 0, None)

    result = ledger.ingest(envelope, receipt_now=receipt)

    assert result.applied is True
    assert result.entry.receipt_day == "2026-03-08"
    assert result.entry.business_day is None
    assert result.entry.evidence_pending is True
    assert ledger.query_receipt_day("2026-03-08") == frozenset({"evt-night"})
    # No dated business cell, but the event remains fully queryable.
    assert ledger.query_evidence_pending() == frozenset({"evt-night"})
    assert ledger.query_business_day("2026-03-08") == frozenset()
    assert ledger.get_entry("evt-night").open_envelope().wire_time_present is False


def test_cross_day_correction_moves_two_business_cells_together(ledger, utc):
    receipt = datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc)
    ledger.ingest(make_envelope("evt-cross", 0, None), receipt_now=receipt)

    # Trusted business time arrives later: 2026-03-06 23:00 +08:00, i.e. the
    # other side of the local date boundary from the receipt day.
    trusted = datetime.datetime(2026, 3, 6, 15, 0, tzinfo=utc)
    result = ledger.ingest(
        make_envelope("evt-cross", 1, trusted),
        receipt_now=datetime.datetime(2026, 3, 9, 10, 0, tzinfo=utc),
    )

    assert result.entry.seq == 1
    assert result.entry.business_day == "2026-03-06"
    # Business ledger flips as a whole: the old cell loses it, the new gains it.
    assert ledger.query_business_day("2026-03-06") == frozenset({"evt-cross"})
    assert ledger.query_business_day("2026-03-08") == frozenset()
    assert ledger.query_evidence_pending() == frozenset()
    # Receipt history is fully preserved on the original receipt day only.
    assert ledger.query_receipt_day("2026-03-08") == frozenset({"evt-cross"})
    assert ledger.query_receipt_day("2026-03-06") == frozenset()
    assert ledger.query_receipt_day("2026-03-09") == frozenset()

    report = ledger.audit()
    assert report.consistent is True
    assert report.event_count == 1
    assert ledger.known_event_ids() == frozenset({"evt-cross"})


def test_boundary_midnight_maps_to_the_next_local_day(ledger, utc):
    # 16:00 UTC is exactly 00:00 midnight the next day in Asia/Shanghai.
    midnight = datetime.datetime(2026, 6, 15, 16, 0, tzinfo=utc)
    envelope = make_envelope("evt-boundary", 0, midnight)

    ledger.ingest(
        envelope,
        receipt_now=datetime.datetime(2026, 6, 15, 16, 0, tzinfo=utc),
    )

    entry = ledger.get_entry("evt-boundary")
    assert entry.receipt_day == "2026-06-16"
    assert entry.business_day == "2026-06-16"


def test_one_minute_before_midnight_stays_on_the_same_local_day(ledger, utc):
    just_before = datetime.datetime(2026, 6, 15, 15, 59, tzinfo=utc)
    ledger.ingest(
        make_envelope("evt-before", 0, just_before),
        receipt_now=just_before,
    )

    entry = ledger.get_entry("evt-before")
    assert entry.business_day == "2026-06-15"
    assert entry.receipt_day == "2026-06-15"


def test_offset_timestamp_is_bucketed_in_business_zone_not_utc(ledger):
    # 02:00 +09:00 on 03-08 is 01:00 +08:00 on 03-08, still the 07th in UTC.
    tokyo_time = datetime.datetime(
        2026, 3, 8, 2, 0,
        tzinfo=datetime.timezone(datetime.timedelta(hours=9)),
    )
    ledger.ingest(
        make_envelope("evt-tz", 0, tokyo_time),
        receipt_now=datetime.datetime(2026, 3, 7, 17, 30, tzinfo=datetime.timezone.utc),
    )

    assert ledger.get_entry("evt-tz").business_day == "2026-03-08"


def test_stale_revision_is_rejected_and_head_is_unchanged(ledger, utc):
    ledger.ingest(
        make_envelope("evt-rev", 2, datetime.datetime(2026, 3, 1, tzinfo=utc)),
        receipt_now=datetime.datetime(2026, 3, 2, tzinfo=utc),
    )

    with pytest.raises(StaleRevisionError):
        ledger.ingest(
            make_envelope("evt-rev", 1, datetime.datetime(2026, 3, 1, tzinfo=utc)),
            receipt_now=datetime.datetime(2026, 3, 2, tzinfo=utc),
        )

    assert ledger.get_entry("evt-rev").seq == 2
    assert ledger.audit().consistent is True


def test_same_sequence_redelivery_is_idempotent_and_cannot_overwrite(ledger, utc):
    business_time = datetime.datetime(2026, 3, 1, tzinfo=utc)
    ledger.ingest(
        make_envelope("evt-dup", 0, business_time),
        receipt_now=datetime.datetime(2026, 3, 2, tzinfo=utc),
    )
    ledger.ingest(
        make_envelope("evt-dup", 1, business_time, data={"reading": "first"}),
        receipt_now=datetime.datetime(2026, 3, 2, 12, 0, tzinfo=utc),
    )

    duplicate = make_envelope(
        "evt-dup", 1, business_time,
        data={"reading": "rewrite-attempt"},
    )
    result = ledger.ingest(
        duplicate, receipt_now=datetime.datetime(2026, 3, 3, tzinfo=utc)
    )

    assert result.duplicated is True
    assert result.applied is False
    entry = ledger.get_entry("evt-dup")
    assert entry.open_envelope().event.get_data() == {"reading": "first"}
    # The duplicate is not a new revision: no extra journal row or receipt cell.
    assert len(ledger.storage.iter_journal()) == 2
    assert ledger.query_receipt_day("2026-03-02") == frozenset({"evt-dup"})
    assert ledger.query_receipt_day("2026-03-03") == frozenset()


def test_correction_arriving_before_original_keeps_head_and_anchors_later(ledger, utc):
    # A correction (seq 2) is physically received before the original seq 0.
    correction_time = datetime.datetime(2026, 3, 6, 15, 0, tzinfo=utc)
    ledger.ingest(
        make_envelope("evt-ooo-anchor", 2, correction_time),
        receipt_now=datetime.datetime(2026, 3, 7, 10, 0, tzinfo=utc),
    )
    # No original yet: the event is queryable but has no immutable receipt day.
    assert ledger.query_receipt_day("2026-03-07") == frozenset()
    assert ledger.get_entry("evt-ooo-anchor").seq == 2
    assert ledger.get_entry("evt-ooo-anchor").receipt_day is None
    assert ledger.query_business_day("2026-03-06") == frozenset({"evt-ooo-anchor"})

    # The late original publication anchors the receipt day without rolling back
    # the confirmed business head.
    ledger.ingest(
        make_envelope("evt-ooo-anchor", 0, None),
        receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
    )
    entry = ledger.get_entry("evt-ooo-anchor")
    assert entry.seq == 2
    assert entry.receipt_day == "2026-03-08"
    assert entry.business_day == "2026-03-06"
    assert ledger.query_receipt_day("2026-03-08") == frozenset({"evt-ooo-anchor"})
    assert ledger.query_receipt_day("2026-03-07") == frozenset()
    assert ledger.audit().consistent is True


def test_pending_event_never_occupies_a_dated_business_cell(ledger, utc):
    ledger.ingest(
        make_envelope("evt-pending", 0, None),
        receipt_now=datetime.datetime(2026, 3, 7, 16, 30, tzinfo=utc),
    )

    # A later time-less correction keeps the event evidence-pending.
    ledger.ingest(
        make_envelope("evt-pending", 1, None),
        receipt_now=datetime.datetime(2026, 3, 8, 2, 0, tzinfo=utc),
    )

    assert ledger.query_evidence_pending() == frozenset({"evt-pending"})
    assert ledger.get_entry("evt-pending").seq == 1
    assert ledger.audit().consistent is True


def test_audit_detects_a_corrupted_live_cell(ledger, utc):
    ledger.ingest(
        make_envelope("evt-audit", 0, datetime.datetime(2026, 3, 1, tzinfo=utc)),
        receipt_now=datetime.datetime(2026, 3, 1, tzinfo=utc),
    )
    storage = ledger.storage
    storage.add_cell_member(
        Storage.RECEIPT_LEDGER, "2026-03-02", "evt-audit"
    )

    report = ledger.audit()

    assert report.consistent is False
    assert any("receipt cell 2026-03-02" in item for item in report.mismatches)
