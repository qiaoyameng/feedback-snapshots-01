"""Tests that both SDK generations read the same stored lines.

These tests use the real ``cloudevents.v1`` and ``cloudevents.core`` APIs.  A
failed read through either generation must surface as :class:`ReadError`, not
as a silently coerced value.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v03.event import CloudEvent as V03
from cloudevents.core.v1.event import CloudEvent as V1
from schema_retirement.sdkread import ReadError, read_both, read_line

FMT = JSONFormat()


def _v03(schemaurl="https://legacy.example/schemas/c001/orders.v1.json"):
    event = V03(
        {
            "specversion": "0.3",
            "id": "a-1",
            "source": "urn:site:S01",
            "type": "com.example.order.replay",
            "time": datetime(2025, 1, 1, tzinfo=timezone.utc),
            "schemaurl": schemaurl,
            "subject": "order-1",
            "consumer": "C001",
        },
        {"sequence": 1},
    )
    return FMT.write(event).decode("utf-8")


def _v1(dataschema="https://current.example/schemas/c001/orders.v2.json"):
    event = V1(
        {
            "specversion": "1.0",
            "id": "b-1",
            "source": "urn:site:S01",
            "type": "com.example.order.live",
            "time": datetime(2025, 5, 1, tzinfo=timezone.utc),
            "dataschema": dataschema,
        },
        {"sequence": 2},
    )
    return FMT.write(event).decode("utf-8")


def test_v03_schemaurl_is_the_schema_attribute_in_both_sdks():
    compat, core = read_both(_v03())
    assert compat.schema_field == "schemaurl"
    assert core.schema_field == "schemaurl"
    assert compat.schema == core.schema == "https://legacy.example/schemas/c001/orders.v1.json"


def test_v03_dataschema_getter_aliases_schemaurl():
    _, core = read_both(_v03())
    assert core.schema == "https://legacy.example/schemas/c001/orders.v1.json"


def test_v1_uses_dataschema_not_schemaurl():
    compat, core = read_both(_v1())
    assert compat.schema_field == core.schema_field == "dataschema"
    assert core.schema == "https://current.example/schemas/c001/orders.v2.json"


def test_extension_fields_survive_both_sdks():
    compat, core = read_both(_v03())
    assert compat.extension("consumer") == "C001"
    assert core.extension("consumer") == "C001"


def test_malformed_line_is_a_hard_read_error_in_both_generations():
    broken = json.dumps({"specversion": "0.3", "type": "x"})
    with pytest.raises(ReadError):
        read_line(broken, "compat")
    with pytest.raises(ReadError):
        read_line(broken, "core")


def test_unknown_generation_is_rejected():
    with pytest.raises(ValueError):
        read_line(_v03(), "v3")


def test_times_normalise_to_the_same_rfc3339_form():
    line = _v03()
    compat, core = read_both(line)
    assert compat.time == core.time
    assert compat.time.endswith("Z")
