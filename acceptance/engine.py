"""Resolve which approved definition revision governs each field of an event."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from acceptance.canonical import canonical_bytes, format_time, parse_time, sha256_digest
from acceptance.material import (
    Approval,
    MaterialError,
    Release,
    load_approvals,
    load_key_set,
    load_releases,
    release_pointer_value,
)
from acceptance.schema import Validator


SIGNED_ADDRESS = "https://schemas.relay.example.org/site-record"


def wire_attribute(specversion: str) -> str:
    return "schemaurl" if specversion == "0.3" else "dataschema"


def _json_type(value: Any, present: bool = True) -> str:
    if not present:
        return "missing"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _candidate(
    approval: Approval, release: Release, pointer: str, digest: str
) -> dict[str, Any]:
    return {
        "approvalId": approval.approval_id,
        "releaseId": release.release_id,
        "schemaPointer": pointer,
        "schemaDigest": digest,
        "authority": approval.authority,
        "validFrom": format_time(approval.valid_from),
        "validUntil": format_time(approval.valid_until),
        "approvedAt": format_time(approval.approved_at),
        "approvalSignedAt": format_time(approval.signed_at)
        if hasattr(approval, "signed_at")
        else str(approval.signature["signedAt"]),
        "releaseSignedAt": str(release.signature["signedAt"]),
        "retroactive": bool(approval.raw.get("retroactive", False)),
    }

def resolve_field(
    field: str,
    source: str,
    occurred_at: datetime,
    releases: Mapping[str, Release],
    approvals: Mapping[str, Approval],
) -> dict[str, Any]:
    """Find every signed approval that governs this field at this instant."""
    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for approval in approvals.values():
        if approval.field != field:
            continue
        if not approval.covers_source(source):
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "source-out-of-scope",
                }
            )
            continue
        release = releases.get(approval.release_id)
        if release is None:
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "unknown-release",
                }
            )
            continue
        if release.definition_digest != approval.release_digest:
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "release-digest-mismatch",
                }
            )
            continue
        if not (release.published_at <= occurred_at <= release.withdrawn_at):
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "release-window",
                }
            )
            continue
        if not (approval.valid_from <= occurred_at <= approval.valid_until):
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "approval-window",
                }
            )
            continue
        if approval.approved_at > occurred_at and not approval.raw.get(
            "retroactive", False
        ):
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "approved-after-event",
                }
            )
            continue
        if release.errata_of is not None and release.errata_of not in releases:
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "missing-base-release",
                }
            )
            continue
        try:
            release_pointer_value(release.root, approval.schema_pointer)
        except MaterialError:
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "unknown-schema-pointer",
                }
            )
            continue
        digest = sha256_digest(
            canonical_bytes(
                release_pointer_value(release.root, approval.schema_pointer)
            )
        )
        if digest != approval.schema_digest:
            rejected.append(
                {
                    "approvalId": approval.approval_id,
                    "releaseId": approval.release_id,
                    "reason": "schema-node-digest-mismatch",
                }
            )
            continue
        candidates.append(
            {
                **_candidate(approval, release, approval.schema_pointer, digest),
                "scopeSpecificity": 1 if source in approval.source_scope else 0,
            }
        )

    # A source-specific approval outranks the wildcard baseline for that field.
    if candidates:
        best_scope = max(candidate["scopeSpecificity"] for candidate in candidates)
        candidates = [
            candidate
            for candidate in candidates
            if candidate["scopeSpecificity"] == best_scope
        ]

    # A signed erratum supersedes the base release only for the fields it names.
    errata = [
        candidate
        for candidate in candidates
        if releases[candidate["releaseId"]].errata_of is not None
        and field in releases[candidate["releaseId"]].affected_fields
    ]
    if errata:
        latest = max(errata, key=lambda item: item["approvedAt"])
        chosen_erratum = [item for item in errata if item["approvedAt"] == latest["approvedAt"]]
        if len(chosen_erratum) == 1:
            candidates = chosen_erratum

    if not candidates:
        return {
            "status": "unapproved",
            "rejected": sorted(rejected, key=lambda item: item["approvalId"]),
        }

    if len(candidates) > 1:
        return {
            "status": "conflict",
            "conflictingApprovals": sorted(
                candidates, key=lambda item: item["approvalId"]
            ),
            "rejected": sorted(rejected, key=lambda item: item["approvalId"]),
        }

    chosen = candidates[0]
    retroactive_applied = (
        chosen["retroactive"]
        and parse_time(chosen["approvedAt"]) > occurred_at
    )
    return {
        "status": "approved",
        "candidate": chosen,
        "rejected": sorted(rejected, key=lambda item: item["approvalId"]),
        "retroactiveApplied": retroactive_applied,
    }


def evaluate_event(
    envelope: Mapping[str, Any],
    releases: Mapping[str, Release],
    approvals: Mapping[str, Approval],
) -> dict[str, Any]:
    """Parse one signed fixture envelope containing an actual SDK message."""
    from cloudevents.core.bindings.http import HTTPMessage, from_http_event

    message = envelope.get("event", envelope)
    headers = message.get("headers")
    body = message.get("body")
    if not isinstance(headers, dict) or not isinstance(body, str):
        raise MaterialError("fixture message must contain string headers and body")

    event = from_http_event(
        HTTPMessage(
            headers={str(k): str(v) for k, v in headers.items()},
            body=body.encode("utf-8"),
        )
    )
    occurred_at = event.get_time()
    if occurred_at is None:
        raise MaterialError("fixture event is missing time")
    declared = event.get_dataschema()
    expected_wire = wire_attribute(event.get_specversion())
    attributes = event.get_attributes()
    if expected_wire not in attributes:
        raise MaterialError(
            f"wire attribute {expected_wire!r} missing from parsed event"
        )
    if declared != SIGNED_ADDRESS:
        raise MaterialError(f"unexpected declared schema address {declared!r}")
    payload = event.get_data()
    if not isinstance(payload, dict):
        raise MaterialError("fixture data must be a JSON object")

    focus = tuple(envelope.get("focusFields", ()))
    fields: dict[str, Any] = {}
    for field in sorted({approval.field for approval in approvals.values()}):
        present = field in payload
        raw = payload.get(field)
        base: dict[str, Any] = {
            "rawType": _json_type(raw, present),
            "value": raw if present else {"present": False},
        }
        if not present:
            fields[field] = {"status": "absent", **base}
            continue
        decision = resolve_field(field, event.get_source(), occurred_at, releases, approvals)
        fields[field] = {**base, **decision}
        if decision["status"] != "approved":
            continue
        candidate = fields[field].pop("candidate")
        fields[field].update(
            {
                "releaseId": candidate["releaseId"],
                "approvalId": candidate["approvalId"],
                "schemaPointer": candidate["schemaPointer"],
                "schemaDigest": candidate["schemaDigest"],
                "validFrom": candidate["validFrom"],
                "validUntil": candidate["validUntil"],
                "approvedAt": candidate["approvedAt"],
                "approvalSignedAt": candidate["approvalSignedAt"],
                "releaseSignedAt": candidate["releaseSignedAt"],
                "authority": candidate["authority"],
                "retroactive": candidate["retroactive"],
            }
        )
        release = releases[candidate["releaseId"]]
        validator = Validator(release.root, candidate["releaseId"])
        ok, detail = validator.validate_property(candidate["schemaPointer"], raw)
        fields[field]["validation"] = {"valid": ok, "detail": detail}
        if not ok:
            fields[field]["status"] = "invalid"
        fields[field]["definitionDigest"] = release.definition_digest
        fields[field]["declaredAddress"] = declared
        fields[field]["wireAttribute"] = expected_wire
        fields[field]["releaseErrataOf"] = release.errata_of
        fields[field]["releaseAffectedFields"] = list(release.affected_fields)

    return {
        "caseId": envelope.get("caseId"),
        "eventId": event.get_id(),
        "specversion": event.get_specversion(),
        "source": event.get_source(),
        "occurredAt": format_time(occurred_at),
        "declaredAddress": declared,
        "wireAttribute": expected_wire,
        "focusFields": list(focus),
        "fields": {
            name: value
            for name, value in fields.items()
            if not focus or name in focus
        },
    }


class DefinitionRegistry:
    """Holds the signed definitions and approvals used for one run."""

    def __init__(self, data_dir, meter, keys=None) -> None:
        self.data_dir = data_dir
        self.meter = meter
        self.keys = keys if keys is not None else load_key_set(data_dir)
        self.releases = load_releases(data_dir, self.keys, meter)
        self.approvals = load_approvals(data_dir, self.keys, meter)

    def evaluate(self, message: Mapping[str, Any]) -> dict[str, Any]:
        return evaluate_event(message, self.releases, self.approvals)
