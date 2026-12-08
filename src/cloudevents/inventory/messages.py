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

"""Helpers that produce real HTTP CloudEvent messages through the SDK.

Both content modes are generated with the SDK's own writers
(:func:`cloudevents.core.bindings.http.to_binary_event` and
:func:`to_structured_event`) so test fixtures exercise the exact same
serialization path used by production senders.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from cloudevents.core.bindings.http import to_binary_event, to_structured_event
from cloudevents.core.v1.event import CloudEvent

from .model import MessageMode


@dataclass(frozen=True)
class HTTPRequest:
    """An HTTP request carrying a CloudEvent."""

    headers: dict[str, str]
    body: bytes
    mode: MessageMode


def _build_event(
    event_id: str,
    source: str,
    event_type: str,
    data: Mapping[str, Any],
    time: datetime | None = None,
) -> CloudEvent:
    attributes = {
        "id": event_id,
        "source": source,
        "type": event_type,
        "specversion": "1.0",
        "datacontenttype": "application/json",
        "time": time or datetime.now(timezone.utc),
    }
    return CloudEvent(attributes=attributes, data=dict(data))


def build_binary_message(
    event_id: str,
    source: str,
    event_type: str,
    data: Mapping[str, Any],
) -> HTTPRequest:
    """Serialize an event to an HTTP binary-mode message via the SDK."""
    message = to_binary_event(_build_event(event_id, source, event_type, data))
    return HTTPRequest(
        headers=dict(message.headers), body=bytes(message.body), mode=MessageMode.BINARY
    )


def build_structured_message(
    event_id: str,
    source: str,
    event_type: str,
    data: Mapping[str, Any],
) -> HTTPRequest:
    """Serialize an event to an HTTP structured-mode message via the SDK."""
    message = to_structured_event(_build_event(event_id, source, event_type, data))
    return HTTPRequest(
        headers=dict(message.headers),
        body=bytes(message.body),
        mode=MessageMode.STRUCTURED,
    )


def build_message(
    mode: MessageMode,
    event_id: str,
    source: str,
    event_type: str,
    data: Mapping[str, Any],
) -> HTTPRequest:
    """Serialize an event in the requested content mode."""
    if mode is MessageMode.BINARY:
        return build_binary_message(event_id, source, event_type, data)
    return build_structured_message(event_id, source, event_type, data)
