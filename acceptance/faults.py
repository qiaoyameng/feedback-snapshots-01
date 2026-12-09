"""Deliberately faulty readers used to prove the verifier detects real regressions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from acceptance.canonical import canonical_bytes, format_time, sha256_digest
from acceptance.material import Approval, Release
from acceptance.schema import Validator


MODE_VERSION_ADDRESS_ONLY = "address-only"
MODE_WHOLE_EVENT_SINGLE_REVISION = "whole-event-single-revision"
MODE_STALE_ARTIFACT = "stale-artifact"


@dataclass
class FaultMode:
    name: str
    description: str


FAULT_MODES = {
    MODE_VERSION_ADDRESS_ONLY: FaultMode(
        MODE_VERSION_ADDRESS_ONLY,
        "checks only that schemaurl/dataschema declares the shared address",
    ),
    MODE_WHOLE_EVENT_SINGLE_REVISION: FaultMode(
        MODE_WHOLE_EVENT_SINGLE_REVISION,
        "applies one definition revision to the entire event",
    ),
    MODE_STALE_ARTIFACT: FaultMode(
        MODE_STALE_ARTIFACT,
        "reads the old reader artifact and rewrites newly approved fields",
    ),
}


def build_table(releases: Mapping[str, Release], field: str) -> dict[str, Any]:
    entries = {}
    for release in releases.values():
        node = release.root["properties"][field]
        entries[release.release_id] = {
            "definitionDigest": release.definition_digest,
            "schemaDigest": sha256_digest(canonical_bytes(node)),
            "fieldSchema": node,
        }
    return entries


def address_only_reader(
    envelope: Mapping[str, Any],
    releases: Mapping[str, Release],
    approvals: Mapping[str, Approval],
    stale: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Only compare the declared schema address; never resolve per-field evidence."""
    from cloudevents.core.bindings.http import HTTPMessage, from_http_event

    message = envelope["event"]
    event = from_http_event(
        HTTPMessage(
            headers={str(k): str(v) for k, v in message["headers"].items()},
            body=message["body"].encode("utf-8"),
        )
    )
    declared = event.get_dataschema()
    if stale is not None:
        declared = stale.get("declaredAddress", declared)
    rows: dict[str, Any] = {}
    payload = event.get_data() or {}
    for field in sorted({approval.field for approval in approvals.values()}):
        present = field in payload
        value = payload.get(field)
        rows[field] = {
            "status": "approved" if present else "absent",
            "rawType": (
                "null"
                if value is None
                else "integer"
                if isinstance(value, int) and not isinstance(value, bool)
                else "number"
                if isinstance(value, float)
                else "string"
                if isinstance(value, str)
                else "missing"
                if not present
                else "object"
            ),
            "declaredAddress": declared,
            "releaseId": None,
            "approvalId": None,
            "validation": {"valid": present, "detail": "address-only"},
            "retroactiveApplied": False,
            "conflictingApprovals": [],
        }
    return {
        "caseId": envelope.get("caseId"),
        "specversion": event.get_specversion(),
        "source": event.get_source(),
        "occurredAt": format_time(event.get_time()),
        "mode": MODE_VERSION_ADDRESS_ONLY,
        "fields": rows,
    }


def whole_event_reader(
    envelope: Mapping[str, Any],
    releases: Mapping[str, Release],
    approvals: Mapping[str, Approval],
    fixed_release_id: str,
) -> dict[str, Any]:
    """Apply one revision to every field, regardless of per-field approvals."""
    from cloudevents.core.bindings.http import HTTPMessage, from_http_event

    message = envelope["event"]
    event = from_http_event(
        HTTPMessage(
            headers={str(k): str(v) for k, v in message["headers"].items()},
            body=message["body"].encode("utf-8"),
        )
    )
    release = releases[fixed_release_id]
    validator = Validator(release.root, fixed_release_id)
    payload = event.get_data() or {}
    rows: dict[str, Any] = {}
    for field in sorted({approval.field for approval in approvals.values()}):
        present = field in payload
        value = payload.get(field)
        ok = False
        if present:
            ok, _ = validator.validate_property(f"/properties/{field}", value)
        rows[field] = {
            "status": "approved" if present and ok else "invalid" if present else "absent",
            "rawType": "null" if value is None else "integer" if isinstance(value, int) and not isinstance(value, bool) else "number" if isinstance(value, float) else "string" if isinstance(value, str) else "missing",
            "releaseId": fixed_release_id,
            "approvalId": f"whole-event::{fixed_release_id}",
            "validation": {"valid": ok, "detail": "whole-event"},
            "retroactiveApplied": False,
            "conflictingApprovals": [],
        }
    return {
        "caseId": envelope.get("caseId"),
        "specversion": event.get_specversion(),
        "source": event.get_source(),
        "occurredAt": format_time(event.get_time()),
        "mode": MODE_WHOLE_EVENT_SINGLE_REVISION,
        "fields": rows,
    }


def stale_artifact_reader(
    envelope: Mapping[str, Any],
    releases: Mapping[str, Release],
    approvals: Mapping[str, Approval],
    stale: Mapping[str, Any],
) -> dict[str, Any]:
    """Read the old artifact batch, then silently rewrite a pending field."""
    from cloudevents.core.bindings.http import HTTPMessage, from_http_event

    message = envelope["event"]
    event = from_http_event(
        HTTPMessage(
            headers={str(k): str(v) for k, v in message["headers"].items()},
            body=message["body"].encode("utf-8"),
        )
    )
    payload = event.get_data() or {}
    rows: dict[str, Any] = {}
    for field in sorted({approval.field for approval in approvals.values()}):
        present = field in payload
        value = payload.get(field)
        old = {"releaseId": stale["releaseId"], "approvalId": stale["approvalId"]}
        rows[field] = {
            "status": "approved" if present else "absent",
            "rawType": "null" if value is None else "integer" if isinstance(value, int) and not isinstance(value, bool) else "number" if isinstance(value, float) else "string" if isinstance(value, str) else "missing",
            **old,
            "validation": {"valid": present, "detail": "stale-artifact"},
            "retroactiveApplied": bool(stale.get("retroactiveApplied", False)),
            "conflictingApprovals": [],
        }
    return {
        "caseId": envelope.get("caseId"),
        "specversion": event.get_specversion(),
        "source": event.get_source(),
        "occurredAt": format_time(event.get_time()),
        "mode": MODE_STALE_ARTIFACT,
        "fields": rows,
    }
