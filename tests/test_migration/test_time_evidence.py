"""Time-evidence extraction, offset preservation and business-date rules."""

from datetime import timezone

import pytest

from cloudevents.core.bindings import http as core_http
from cloudevents.core.bindings import kafka as core_kafka
from cloudevents.core.formats.json import JSONFormat
from cloudevents.migration.scenario import build_event, encode_wire
from cloudevents.migration.time_evidence import (
    business_date_for,
    format_offset,
    parse_time_token,
)
from cloudevents.migration.wire import (
    decode_preserving,
    extract_time_token,
    from_core_http,
    from_core_kafka,
)


def test_parse_token_keeps_non_zero_offset_and_utc_instant() -> None:
    wire_time = parse_time_token("2026-12-09T00:30:00+08:00")
    assert wire_time.has_time
    assert wire_time.raw == "2026-12-09T00:30:00+08:00"
    assert wire_time.offset_minutes == 480
    assert wire_time.instant_utc is not None
    assert wire_time.instant_utc.replace(tzinfo=timezone.utc).hour == 16
    assert wire_time.instant_utc.date().isoformat() == "2026-12-08"


def test_parse_z_suffix_is_zero_offset() -> None:
    wire_time = parse_time_token("2026-03-01T08:00:00Z")
    assert wire_time.offset_minutes == 0
    assert format_offset(wire_time.offset_minutes) == "Z"
    assert format_offset(330) == "+05:30"
    assert format_offset(-300) == "-05:00"


def test_missing_token_is_pending_evidence() -> None:
    wire_time = parse_time_token(None)
    assert not wire_time.has_time
    assert wire_time.raw is None
    assert wire_time.instant_utc is None
    assert wire_time.offset_minutes is None
    assert parse_time_token("   ").raw is None


def test_business_date_follows_original_offset_not_utc_date() -> None:
    wire_time = parse_time_token("2026-12-09T00:30:00+08:00")
    assert wire_time.instant_utc.date().isoformat() == "2026-12-08"
    assert (
        business_date_for(wire_time.instant_utc, wire_time.offset_minutes)
        == "2026-12-09"
    )
    assert business_date_for(wire_time.instant_utc, 0) == "2026-12-08"
    assert (
        business_date_for(wire_time.instant_utc, 480, "Asia/Shanghai") == "2026-12-09"
    )
    assert business_date_for(None, 480) is None


@pytest.mark.parametrize(
    "combo",
    [
        ("1.0", "http", "binary"),
        ("1.0", "http", "structured"),
        ("1.0", "kafka", "binary"),
        ("1.0", "kafka", "structured"),
        ("0.3", "http", "binary"),
        ("0.3", "kafka", "structured"),
    ],
)
def test_real_bindings_roundtrip_original_offset(combo) -> None:
    token = "2026-07-15T19:45:00+05:30"
    event = build_event(
        specversion=combo[0],
        event_id="offset-roundtrip-1",
        source="/svc/offset",
        token=token,
        index=42,
    )
    wire = encode_wire(event, combo)

    extracted = extract_time_token(wire)
    assert extracted.raw == token
    assert extracted.offset_minutes == 330

    decoded, preserved = decode_preserving(wire)
    assert preserved.offset_minutes == 330
    assert decoded.get_time() is not None
    assert decoded.get_time().utcoffset().total_seconds() == 330 * 60

    if combo[1] == "http":
        message = (
            core_http.to_binary_event(decoded)
            if combo[2] == "binary"
            else core_http.to_structured_event(decoded)
        )
        rebound = from_core_http(message)
    else:
        message = (
            core_kafka.to_binary_event(decoded)
            if combo[2] == "binary"
            else core_kafka.to_structured_event(decoded)
        )
        rebound = from_core_kafka(message)
    assert extract_time_token(rebound).offset_minutes == 330


def test_missing_time_does_not_become_decode_now_in_preserved_view() -> None:
    event = build_event(
        specversion="0.3",
        event_id="no-time-history-1",
        source="/archive/legacy",
        token=None,
        index=7,
    )
    wire = encode_wire(event, ("0.3", "http", "structured"))

    raw_sdk_event = JSONFormat().read(None, wire.body)
    assert raw_sdk_event.get_time() is not None  # upstream SDK defaulting behavior
    assert raw_sdk_event.get_time().year >= 2026

    _, preserved = decode_preserving(wire)
    assert not preserved.has_time
    preserved_event, wire_time = decode_preserving(wire)
    assert wire_time.raw is None
    assert preserved_event.get_time() is None
    assert "time" not in preserved_event.get_attributes()

    reencoded = JSONFormat().write(preserved_event).decode()
    assert '"time"' not in reencoded


def test_binary_http_missing_time_header_extracts_none() -> None:
    event = build_event(
        specversion="1.0",
        event_id="no-time-binary",
        source="/svc/x",
        token=None,
        index=1,
    )
    wire = encode_wire(event, ("1.0", "http", "binary"))
    assert wire.mode == "binary"
    assert wire.header_value("time") is None
    assert extract_time_token(wire).raw is None
    decoded, wire_time = decode_preserving(wire)
    assert wire_time.raw is None
    assert decoded.get_time() is None
