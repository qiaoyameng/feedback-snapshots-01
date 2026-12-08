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

from cloudevents.ledger.wire import make_wire_message, open_wire_event
from cloudevents.v1.http import CloudEvent

BUSINESS_ZONE = "Asia/Shanghai"


def make_event(
    event_id: str,
    seq: int,
    time: datetime.datetime | str | None = None,
    *,
    data: object | None = None,
) -> CloudEvent:
    attributes: dict[str, object] = {
        "specversion": "1.0",
        "id": event_id,
        "source": "/night-shift",
        "type": "com.example.measure",
        "datacontenttype": "application/json",
        "corrseq": seq,
    }
    if time is not None:
        attributes["time"] = time if isinstance(time, str) else time.isoformat()
    return CloudEvent(attributes, data if data is not None else {"seq": seq})


def make_envelope(
    event_id: str,
    seq: int,
    time: datetime.datetime | str | None = None,
    *,
    binary_mode: bool = False,
    data: object | None = None,
):
    event = make_event(event_id, seq, time, data=data)
    headers, body = make_wire_message(
        event,
        include_time=None if time is not None else False,
        binary_mode=binary_mode,
    )
    return open_wire_event(headers, body)


@pytest.fixture()
def utc() -> datetime.timezone:
    return datetime.timezone.utc
