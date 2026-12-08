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

from cloudevents.ledger.wire import (
    CORRSEQ_EXTENSION,
    ReopenedEnvelope,
    make_wire_message,
    open_wire_event,
    parse_timestamp,
)

from tests.test_ledger.conftest import make_event


def test_structured_message_with_time_reopens_with_offset(utc):
    business_time = datetime.datetime(2026, 3, 7, 19, 0, tzinfo=utc)
    event = make_event("evt-offset", 0, business_time)
    headers, body = make_wire_message(event)

    envelope = open_wire_event(headers, body)

    assert envelope.structured is True
    assert envelope.wire_time_present is True
    assert envelope.wire_time() == business_time
    assert envelope.event["id"] == "evt-offset"
    assert envelope.corrseq == 0


def test_non_utc_offset_is_preserved_and_normalizable(utc):
    shifted = datetime.datetime(
        2026, 3, 8, 0, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8))
    )
    envelope = open_wire_event(
        *make_wire_message(make_event("evt-shift", 0, shifted))
    )

    assert envelope.wire_time_present is True
    assert envelope.wire_time().utcoffset() == datetime.timedelta(hours=8)
    assert envelope.wire_time().astimezone(utc) == datetime.datetime(
        2026, 3, 7, 16, 30, tzinfo=utc
    )


@pytest.mark.parametrize("binary_mode", [False, True])
def test_time_less_wire_gets_sdk_time_but_is_flagged_untrusted(binary_mode):
    event = make_event("evt-old", 0, None)
    assert "time" in event._get_attributes()  # SDK already synthesized one

    headers, body = make_wire_message(event, include_time=False, binary_mode=binary_mode)
    if binary_mode:
        assert "ce-time" not in {key.lower() for key in headers}
    else:
        assert b'"time"' not in body

    envelope = open_wire_event(headers, body)

    assert envelope.structured is not binary_mode
    assert envelope.wire_time_present is False
    assert envelope.wire_time() is None
    # The SDK still hands back a synthesized timestamp on the reopened event.
    assert envelope.event.get("time") is not None


def test_binary_binding_round_trips_corrseq_and_data():
    event = make_event("evt-bin", 2, None, data={"reading": 42})
    headers, body = make_wire_message(
        event, include_time=False, binary_mode=True
    )

    envelope = open_wire_event(headers, body)

    assert envelope.structured is False
    assert envelope.event[CORRSEQ_EXTENSION] == 2
    assert envelope.corrseq == 2
    assert envelope.event.get_data() == {"reading": 42}


def test_journal_record_reopens_the_original_bytes():
    event = make_event("evt-journal", 1, None)
    envelope = open_wire_event(
        *make_wire_message(event, include_time=False, binary_mode=True)
    )
    record = envelope.to_journal_record()

    reopened = ReopenedEnvelope.from_journal_record(record)

    assert reopened.body == envelope.body
    assert reopened.headers == envelope.headers
    assert reopened.structured is False
    assert reopened.wire_time_present is False
    assert reopened.event["id"] == "evt-journal"
    assert reopened.corrseq == 1


def test_parse_timestamp_rejects_naive_values():
    with pytest.raises(ValueError):
        parse_timestamp("2026-03-08T00:00:00")


def test_garbage_message_is_rejected():
    with pytest.raises(Exception):
        open_wire_event({"content-type": "application/json"}, b"not-a-cloudevent")
