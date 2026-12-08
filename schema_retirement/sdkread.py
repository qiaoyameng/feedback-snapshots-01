"""Read CloudEvents archives and receipts with either generation of the SDK.

The *compat* generation uses the ``cloudevents.v1`` compatibility namespace,
which preserves the previous SDK's dict-like event API.  The *core* generation
uses ``cloudevents.core`` (the v2 rewrite).  Both are real implementations that
ship with this repository; neither is a hand-written JSON parser.

The module deliberately yields a neutral :class:`ReadEvent` so the rest of the
tool never depends on one SDK's object shape.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from dateutil.parser import isoparse

from cloudevents.core.formats.json import JSONFormat
from cloudevents.v1.http import from_json as compat_from_json

JSONFORMAT = JSONFormat()

GENERATIONS = ("compat", "core")


class ReadError(Exception):
    """Raised when an SDK cannot turn a stored line into a CloudEvent."""


@dataclass(frozen=True)
class ReadEvent:
    """Generation-neutral view of a CloudEvent."""

    generation: str = field(compare=False)
    specversion: str
    id: str
    source: str
    type: str
    time: str
    schema: str | None
    schema_field: str
    extensions: dict[str, Any] = field(default_factory=dict)
    data: Any = None

    def extension(self, name: str, default: Any = None) -> Any:
        return self.extensions.get(name, default)


def _iso_time(value: object) -> str:
    """Normalise both SDK time representations to RFC 3339 UTC."""

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    text = str(value or "")
    try:
        parsed = isoparse(text)
    except ValueError:
        return text
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_compat(line: str, generation: str) -> ReadEvent:
    event = compat_from_json(line)
    attributes = {name: event[name] for name in event}
    schema_field = "schemaurl" if event["specversion"] == "0.3" else "dataschema"
    builtin = {
        "specversion",
        "id",
        "source",
        "type",
        "datacontenttype",
        "dataschema",
        "schemaurl",
        "subject",
        "time",
        "datacontentencoding",
        "data",
        "data_base64",
    }
    return ReadEvent(
        generation=generation,
        specversion=event["specversion"],
        id=event["id"],
        source=event["source"],
        type=event["type"],
        time=_iso_time(attributes.get("time")),
        schema=attributes.get(schema_field),
        schema_field=schema_field,
        extensions={k: v for k, v in attributes.items() if k not in builtin},
        data=event.get_data(),
    )


def _read_core(line: str, generation: str) -> ReadEvent:
    event = JSONFORMAT.read(None, line)
    attributes = event.get_attributes()
    schema_field = "schemaurl" if event.get_specversion() == "0.3" else "dataschema"
    builtin = {
        "specversion",
        "id",
        "source",
        "type",
        "datacontenttype",
        "dataschema",
        "schemaurl",
        "subject",
        "time",
        "datacontentencoding",
    }
    return ReadEvent(
        generation=generation,
        specversion=event.get_specversion(),
        id=event.get_id(),
        source=event.get_source(),
        type=event.get_type(),
        time=_iso_time(attributes.get("time")),
        schema=attributes.get(schema_field),
        schema_field=schema_field,
        extensions={k: v for k, v in attributes.items() if k not in builtin},
        data=event.get_data(),
    )


def read_line(line: str, generation: str = "compat") -> ReadEvent:
    """Parse one stored JSON line with the requested SDK generation."""

    if generation not in GENERATIONS:
        raise ValueError(f"unknown SDK generation: {generation!r}")
    try:
        if generation == "compat":
            return _read_compat(line, generation)
        return _read_core(line, generation)
    except Exception as exc:  # noqa: BLE001 - normalise SDK surface errors
        raise ReadError(f"{generation} SDK rejected line: {exc}") from exc


def read_both(line: str) -> tuple[ReadEvent, ReadEvent]:
    """Parse a line with both generations and reject divergent readings."""

    compat = read_line(line, "compat")
    core = read_line(line, "core")
    probe = (
        compat.specversion,
        compat.id,
        compat.source,
        compat.type,
        compat.schema,
        compat.data,
    )
    if probe != (
        core.specversion,
        core.id,
        core.source,
        core.type,
        core.schema,
        core.data,
    ):
        raise ReadError(
            "SDK generations disagree: "
            f"compat={(compat.specversion, compat.id, compat.schema)!r} "
            f"core={(core.specversion, core.id, core.schema)!r}"
        )
    return compat, core
