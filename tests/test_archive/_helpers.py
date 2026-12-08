#  Copyright 2026-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Shared builders and fixtures for the archive regression.

Two wire producers are exercised side by side:

* :func:`sdk_wire` serializes through the real ``JSONFormat``, whose
  ``json.dumps`` call escapes every non-ASCII character (pure ASCII bytes).
* :func:`external_wire` emits a hand-built, fully valid structured event that
  keeps genuine multibyte UTF-8 on the wire (``ensure_ascii=False``) and may be
  framed with CRLF, as an external producer would send it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v1.event import CloudEvent

from journal import MAX_RECORD_BYTES, Journal

HERE = Path(__file__).resolve().parent
CRASHER = HERE / "_crasher.py"
MEMLOAD = HERE / "_memload.py"

BASE_TIME = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
SOURCE = "/archive/ingress"
EVENT_TYPE = "com.example.archive.record"
FORMAT = JSONFormat()


@dataclass(frozen=True)
class RecordSpec:
    """The canonical expectation for one archived record."""

    index: int
    event_id: str
    source: str
    event_type: str
    time: datetime
    data: Any
    wire: bytes
    framed: bytes

    def matches(self, event: Any) -> None:
        assert event.get_id() == self.event_id
        assert event.get_source() == self.source
        assert event.get_type() == self.event_type
        assert event.get_time() == self.time
        assert event.get_data() == self.data
        assert event.get_specversion() == "1.0"


def _attributes(index: int) -> dict[str, Any]:
    return {
        "id": f"evt-{index:08d}",
        "source": SOURCE,
        "type": EVENT_TYPE,
        "specversion": "1.0",
        "time": BASE_TIME + timedelta(microseconds=index),
    }


def sdk_wire(index: int, data: Any) -> RecordSpec:
    """One record serialized by the SDK itself (Chinese is \\u-escaped)."""
    attributes = _attributes(index)
    event = CloudEvent(dict(attributes), data)
    wire = FORMAT.write(event)
    assert all(byte < 0x80 for byte in wire), "SDK output must stay ASCII"
    return RecordSpec(
        index=index,
        event_id=attributes["id"],
        source=attributes["source"],
        event_type=attributes["type"],
        time=attributes["time"],
        data=data,
        wire=wire,
        framed=wire + b"\n",
    )


def external_wire(index: int, data: Any, *, crlf: bool = False) -> RecordSpec:
    """A valid external event carrying real UTF-8 bytes, optionally CRLF."""
    attributes = _attributes(index)
    envelope = {
        "specversion": "1.0",
        "id": attributes["id"],
        "source": attributes["source"],
        "type": attributes["type"],
        "time": attributes["time"].isoformat().replace("+00:00", "Z"),
        "datacontenttype": "application/json",
        "data": data,
    }
    wire = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    assert any(byte >= 0x80 for byte in wire), "external event must be raw UTF-8"
    delimiter = b"\r\n" if crlf else b"\n"
    return RecordSpec(
        index=index,
        event_id=attributes["id"],
        source=attributes["source"],
        event_type=attributes["type"],
        time=attributes["time"],
        data=data,
        wire=wire,
        framed=wire + delimiter,
    )


def binary_wire(index: int, payload: bytes) -> RecordSpec:
    """A binary event body; the SDK emits it as ``data_base64``."""
    attributes = _attributes(index)
    event = CloudEvent(dict(attributes), bytes(payload))
    wire = FORMAT.write(event)
    return RecordSpec(
        index=index,
        event_id=attributes["id"],
        source=attributes["source"],
        event_type=attributes["type"],
        time=attributes["time"],
        data=bytes(payload),
        wire=wire,
        framed=wire + b"\n",
    )


def sized_text_wire(index: int, target_frame_bytes: int) -> RecordSpec:
    """Build a UTF-8 text frame with an exact on-disk size, in one shot.

    The SDK escapes each Chinese character to a 6-byte ``\\uXXXX`` pair and
    leaves each ASCII character at one byte, so any encoded length is reachable
    by combining whole Chinese characters with a short ASCII remainder.
    """
    base_frame = len(sdk_wire(index, "").framed)
    # An empty string payload encodes as the two quote bytes; every encoded
    # payload byte adds exactly one frame byte on top of that base length.
    encoded_needed = target_frame_bytes - base_frame
    chinese_count, ascii_count = divmod(encoded_needed, 6)
    payload = "中" * chinese_count + "a" * ascii_count
    spec = sdk_wire(index, payload)
    assert len(spec.framed) == target_frame_bytes
    return spec


def near_limit_wire(index: int) -> RecordSpec:
    """Largest legal frame: exactly ``MAX_RECORD_BYTES`` including the LF."""
    return sized_text_wire(index, MAX_RECORD_BYTES)


def over_limit_wire(index: int) -> RecordSpec:
    """A frame one byte over the hard per-record cap."""
    return sized_text_wire(index, MAX_RECORD_BYTES + 1)


# --------------------------------------------------------------------------- #
# Byte-level chunking
# --------------------------------------------------------------------------- #
def fixed_chunks(blob: bytes, size: int) -> list[bytes]:
    return [blob[i : i + size] for i in range(0, len(blob), size)]


def lcg_chunks(blob: bytes, seed: int = 1337, max_size: int = 64) -> list[bytes]:
    """Deterministic pseudo-random chunking; same seed yields the same cuts."""
    chunks: list[bytes] = []
    state = seed
    cursor = 0
    while cursor < len(blob):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        size = 1 + state % max_size
        chunks.append(blob[cursor : cursor + size])
        cursor += size
    return chunks


def multibyte_cuts(blob: bytes) -> list[bytes]:
    """Cut at every byte boundary around the first multibyte sequence."""
    start = next(i for i, byte in enumerate(blob) if byte >= 0x80)
    end = start + 1
    while end < len(blob) and blob[end] >= 0x80:
        end += 1
    cuts = [start, start + 1, start + 2, end - 1, end]
    cuts = sorted({cut for cut in cuts if 0 < cut < len(blob)})
    chunks: list[bytes] = []
    previous = 0
    for cut in cuts:
        chunks.append(blob[previous:cut])
        previous = cut
    chunks.append(blob[previous:])
    return chunks


def every_chunk_plan(blob: bytes) -> dict[str, list[bytes]]:
    """The same bytes split several ways, including 1-byte fragmentation."""
    return {
        "one-byte": fixed_chunks(blob, 1),
        "three-byte": fixed_chunks(blob, 3),
        "seven-byte": fixed_chunks(blob, 7),
        "multibyte-boundary": multibyte_cuts(blob),
        "lcg-random": lcg_chunks(blob),
    }


# --------------------------------------------------------------------------- #
# Readback helpers
# --------------------------------------------------------------------------- #
def assert_roundtrip_order(root: Path, expected: Sequence[RecordSpec]) -> None:
    events = list(Journal(root, read_only=True).read_all())
    assert len(events) == len(expected)
    for event, spec in zip(events, expected):
        spec.matches(event)


def run_driver(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(HERE), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def stream_template_blobs(count: int) -> Iterator[bytes]:
    """Deterministic record mix shared by the 20k and 200k memory runs."""
    chinese = "夜间归档一行记录一个结构化事件中文负载🎉"
    for index in range(count):
        kind = index % 4
        if kind == 0:
            yield sdk_wire(index, {"seq": index, "msg": chinese}).framed
        elif kind == 1:
            yield external_wire(index, {"seq": index, "msg": chinese}, crlf=True).framed
        elif kind == 2:
            yield binary_wire(index, bytes((index * 7 + 3) % 256 for _ in range(64))).framed
        else:
            yield sdk_wire(index, "x" * 512).framed


def crash_batch() -> list[RecordSpec]:
    """Mixed batch reused by the crash/retry subprocesses."""
    chinese = "夜间归档中断与重试负载🎉"
    return [
        sdk_wire(0, {"msg": chinese, "seq": 0}),
        external_wire(1, {"msg": chinese, "seq": 1}),
        external_wire(2, {"msg": chinese, "seq": 2}, crlf=True),
        binary_wire(3, bytes(range(256))),
        sdk_wire(4, "short"),
        near_limit_wire(5),
        external_wire(6, {"msg": chinese, "seq": 6}),
        sdk_wire(7, {"nested": {"a": [1, 2, 3], "ok": True}}),
        external_wire(8, {"msg": chinese, "seq": 8}, crlf=True),
        binary_wire(9, b"\x00\xff" * 128),
        sdk_wire(10, None),
        sdk_wire(11, {"msg": chinese, "seq": 11}),
    ]
