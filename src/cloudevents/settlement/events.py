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

"""Helpers producing real CloudEvents for settlement pipelines and tests."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from cloudevents.core.v1.event import CloudEvent

EVENT_TYPE_SNAPSHOT = "com.warehouse.snapshot"
EVENT_TYPE_INCREMENT = "com.warehouse.increment"
EVENT_TYPE_REVISION = "com.warehouse.revision"
DEFAULT_TYPE = "com.warehouse.entry"


def make_event(
    source: str,
    seq: int,
    business_day: str,
    *,
    key: str | None = None,
    qty: int = 1,
    op: str = "increment",
    rev: int = 0,
    event_id: str | None = None,
    event_type: str | None = None,
    when: datetime | None = None,
    extra: dict[str, Any] | None = None,
) -> CloudEvent:
    """Build a warehouse CloudEvent carrying settlement payload fields.

    The business day travels in the standard ``subject`` attribute while the
    source sequence, business key, quantity, operation and revision live in the
    JSON data payload.
    """
    if event_type is None:
        event_type = {
            "snapshot": EVENT_TYPE_SNAPSHOT,
            "increment": EVENT_TYPE_INCREMENT,
            "revision": EVENT_TYPE_REVISION,
        }.get(op, DEFAULT_TYPE)
    data: dict[str, Any] = {
        "seq": seq,
        "key": key if key is not None else f"{source}-k{seq}",
        "qty": qty,
        "op": op,
        "rev": rev,
    }
    if extra:
        data.update(extra)
    attributes = {
        "id": event_id or f"{source}-{seq}-{rev}-{op}",
        "source": source,
        "type": event_type,
        "subject": business_day,
        "time": when or datetime.now(timezone.utc),
        "datacontenttype": "application/json",
    }
    return CloudEvent(attributes, data)
