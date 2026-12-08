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

"""Reopening raw CloudEvents HTTP messages through the real SDK binding.

Two facts about the wire message are preserved separately from the SDK event
object:

* whether the message itself carried a ``time`` attribute / ``ce-time`` header;
* the raw bytes and headers, so the exact publication can be re-audited.

This matters because both SDK ``CloudEvent`` implementations synthesize
``time = now(UTC)`` whenever the attribute is absent. The synthesized value is
explicitly untrusted for business-day bucketing, while any value present on the
wire is treated as the publisher's claimed (and, for confirmed corrections,
trusted) business time.
"""

from __future__ import annotations

import copy
import datetime
import json
import typing

from dateutil import parser as date_parser

from cloudevents.v1.conversion import to_binary, to_structured
from cloudevents.v1.http import CloudEvent, from_http

CORRSEQ_EXTENSION = "corrseq"
TIME_ATTRIBUTE = "time"


class ReopenedEnvelope:
    """A wire message reopened through the real CloudEvents HTTP binding.

    :ivar event: the SDK event produced by :func:`from_http`. When the wire
        message had no ``time`` the SDK has synthesized one, which is retained
        on the event but flagged as untrusted.
    :ivar headers: the original (lower-cased) HTTP headers.
    :ivar body: the original HTTP body.
    :ivar structured: ``True`` for structured mode, ``False`` for binary mode.
    :ivar wire_time_present: whether the wire message itself carried a time.
    """

    __slots__ = ("event", "headers", "body", "structured", "wire_time_present")

    def __init__(
        self,
        event: CloudEvent,
        headers: typing.Mapping[str, str],
        body: bytes,
        structured: bool,
        wire_time_present: bool,
    ) -> None:
        self.event = event
        self.headers = dict(headers)
        self.body = body
        self.structured = structured
        self.wire_time_present = wire_time_present

    @property
    def event_id(self) -> str:
        return self.event["id"]

    @property
    def corrseq(self) -> int:
        """Revision sequence from the ``corrseq`` extension, defaulting to 0."""
        value = self.event.get(CORRSEQ_EXTENSION)
        if value is None:
            return 0
        return int(value)

    def wire_time(self) -> typing.Optional[datetime.datetime]:
        """Parsed wire ``time`` attribute, or ``None`` if the wire had none."""
        if not self.wire_time_present:
            return None
        value = self.event.get(TIME_ATTRIBUTE)
        if value is None:
            return None
        return parse_timestamp(value)

    def to_journal_record(self) -> dict[str, typing.Any]:
        """JSON-safe record that fully preserves the original publication."""
        return {
            "headers": copy.deepcopy(dict(self.headers)),
            "body": self.body.decode("utf-8"),
            "structured": self.structured,
            "wire_time_present": self.wire_time_present,
            "corrseq": self.corrseq,
        }

    @classmethod
    def from_journal_record(
        cls, record: typing.Mapping[str, typing.Any]
    ) -> "ReopenedEnvelope":
        body = record["body"]
        if isinstance(body, str):
            body = body.encode("utf-8")
        envelope = open_wire_event(dict(record["headers"]), body)
        # The freshly reopened envelope agrees with the journal on these flags;
        # assert it rather than trusting a re-derived value silently.
        if envelope.structured != bool(record["structured"]):
            raise ValueError("Journal record binding mode does not reopen consistently")
        if envelope.wire_time_present != bool(record["wire_time_present"]):
            raise ValueError("Journal record time presence does not reopen consistently")
        return envelope


def parse_timestamp(value: typing.Any) -> datetime.datetime:
    """Parse a CloudEvents timestamp (any UTC offset) into an aware datetime."""
    if isinstance(value, datetime.datetime):
        parsed = value
    else:
        parsed = date_parser.parse(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"CloudEvents time must be timezone aware: {value!r}")
    return parsed


def _detect_binding(headers: typing.Mapping[str, str]) -> bool:
    lower = {key.lower(): value for key, value in headers.items()}
    is_binary_mode = "ce-specversion" in lower
    return not is_binary_mode


def _wire_has_time(
    headers: typing.Mapping[str, str], body: bytes, structured: bool
) -> bool:
    if not structured:
        return "ce-time" in {key.lower() for key in headers}
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return False
    return isinstance(payload, dict) and TIME_ATTRIBUTE in payload


def open_wire_event(
    headers: typing.Mapping[str, str],
    body: typing.Union[str, bytes],
) -> ReopenedEnvelope:
    """Reopen a raw HTTP CloudEvent (binary or structured) via the SDK binding.

    :param headers: HTTP headers as received on the wire.
    :param body: HTTP body as received on the wire.
    :returns: a :class:`ReopenedEnvelope` flagging whether a time was carried.
    :raises ValueError: if the message is not a recognizable CloudEvent.
    """
    normalized = {key.lower(): value for key, value in headers.items()}
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = bytes(body)
    structured = _detect_binding(normalized)
    wire_time_present = _wire_has_time(normalized, body_bytes, structured)
    event = from_http(normalized, body_bytes)
    if TIME_ATTRIBUTE not in event:
        raise ValueError("SDK binding did not yield a time attribute")
    return ReopenedEnvelope(
        event=event,
        headers=normalized,
        body=body_bytes,
        structured=structured,
        wire_time_present=wire_time_present,
    )


def make_wire_message(
    event: CloudEvent,
    *,
    include_time: typing.Optional[bool] = None,
    binary_mode: bool = False,
) -> typing.Tuple[typing.Dict[str, str], bytes]:
    """Serialize an SDK event onto the wire for ingestion tests.

    :param event: the event to serialize.
    :param include_time: controls the emitted wire time. ``None`` keeps the
        event's current attribute, ``True`` forces it, ``False`` strips it so
        the receiver reopens a time-less original publication.
    :param binary_mode: emit binary mode (``ce-*`` headers) when ``True``,
        otherwise structured mode (single JSON body).
    """
    if include_time is None:
        prepared = event
    else:
        attributes = dict(event._get_attributes())
        if include_time:
            if TIME_ATTRIBUTE not in attributes:
                raise ValueError("Cannot include a time that the event does not carry")
        else:
            attributes.pop(TIME_ATTRIBUTE, None)
        prepared = CloudEvent(attributes, event.get_data())

    if binary_mode:
        headers, body = to_binary(prepared)
        if include_time is False:
            headers = {
                key: value
                for key, value in headers.items()
                if key.lower() != "ce-time"
            }
        return headers, body

    if include_time is False:
        # Drop the field after serialization to exercise the exact "old event
        # has no time" structured wire shape.
        headers, body = to_structured(prepared)
        payload = json.loads(body)
        payload.pop(TIME_ATTRIBUTE, None)
        return headers, json.dumps(payload).encode("utf-8")
    return to_structured(prepared)
