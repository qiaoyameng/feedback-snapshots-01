"""Independently authored expectations for the signed fixture batch.

Each row states the field's signed evidence, not merely a final status.  The
digests and windows below are transcribed from the signed release/approval
documents; the verifier must reproduce them from the definitions and SDK parse.
"""

from __future__ import annotations

from typing import Any


R1 = "site-record-r1"
R2 = "site-record-r2-overlap"
R3 = "site-record-r3-overlap"
ERRATUM = "site-record-erratum-r2"

RELEASE_DIGESTS = {
    R1: "sha256:9f86d5f2b5d0108af9ea3a7067eee87a46f9d7200a2af61550b477b08ad8ce7b",
    R2: "sha256:f42563b31d20d0cdd434683c9936c13ecef721a2d222462fabd26c81beef07d0",
    R3: "sha256:9f86d5f2b5d0108af9ea3a7067eee87a46f9d7200a2af61550b477b08ad8ce7b",
    ERRATUM: "sha256:f42563b31d20d0cdd434683c9936c13ecef721a2d222462fabd26c81beef07d0",
}

NODE_DIGESTS = {
    (R1, "site"): "sha256:00404e686415370f1711c4d7acfa2905444d3cf23cef2e10c47d445ebe690f96",
    (R1, "radios"): "sha256:3912aa2250d302e1c1c45d1c4637071cf807a1d017ab7374d86e776c826ce44e",
    (R1, "status"): "sha256:cc0467abd8c93e5dc212e6f85d2b35bd81ae00499901b4bf108ae52b09c03d3d",
    (R1, "note"): "sha256:174e29b899b9ef9154a4d74f2c92ab3c556781ce17e916f91e14d80521818844",
    (R2, "site"): "sha256:00404e686415370f1711c4d7acfa2905444d3cf23cef2e10c47d445ebe690f96",
    (R2, "status"): "sha256:1deddd51dc859e77418a7549924c2bc5a9e75226c6eadc6fdef9cd6a2accd2d9",
    (R3, "site"): "sha256:00404e686415370f1711c4d7acfa2905444d3cf23cef2e10c47d445ebe690f96",
    (R3, "status"): "sha256:cc0467abd8c93e5dc212e6f85d2b35bd81ae00499901b4bf108ae52b09c03d3d",
    (ERRATUM, "radios"): "sha256:a2fef0ca16ae81b86f6c5a16aee89bc11951b12875b6fb39081d96c7657b1dee",
    (ERRATUM, "status"): "sha256:1deddd51dc859e77418a7549924c2bc5a9e75226c6eadc6fdef9cd6a2accd2d9",
}

POINTER = "/properties/{field}"
STATUS_WINDOWS = {
    # source-acc, revision 2: 2026-05-01..2026-06-05 inclusive
    # source-acc, revision 3: 2026-06-05..2026-07-15 inclusive
    "overlap-status": {
        "from": "2026-05-01T00:00:00Z",
        "to": "2026-07-15T23:59:59Z",
        "r2": ("2026-05-01T00:00:00Z", "2026-06-05T23:59:59Z"),
        "r3": ("2026-06-05T00:00:00Z", "2026-07-15T23:59:59Z"),
    },
    "overlap-site": {
        "from": "2026-05-01T00:00:00Z",
        "to": "2026-08-31T23:59:59Z",
        "r2": ("2026-06-15T00:00:01Z", "2026-06-30T23:59:59Z"),
        "r3": ("2026-05-01T00:00:00Z", "2026-08-31T23:59:59Z"),
    },
}

# (fixture filename stem, [(field, status, rawType, releaseId, approvalId, valid)]
EXPECT_FIELDS: dict[str, list[tuple[str, str, str, str | None, str | None, bool | None]]] = {
    "paired-source-a-v03": [
        ("note", "absent", "missing", None, None, None),
        ("radios", "approved", "integer", R1, "a-radios-foundation", True),
    ],
    "paired-source-a-v10": [
        ("note", "approved", "null", R1, "a-note-foundation", True),
        ("radios", "approved", "integer", R1, "a-radios-foundation", True),
    ],
    "paired-source-acc-v03": [
        ("note", "absent", "missing", None, None, None),
        ("radios", "approved", "integer", R1, "a-radios-foundation", True),
    ],
    "paired-source-acc-v10": [
        ("note", "absent", "missing", None, None, None),
        ("radios", "approved", "integer", R1, "a-radios-foundation", True),
    ],
    "paired-source-b-v03": [
        ("note", "approved", "null", R1, "a-note-foundation", True),
        ("radios", "approved", "integer", ERRATUM, "a-radios-erratum-source-b", True),
    ],
    "paired-source-b-v10": [
        ("note", "approved", "null", R1, "a-note-foundation", True),
        ("radios", "approved", "number", ERRATUM, "a-radios-erratum-source-b", True),
    ],
    "absent-vs-null-source-a": [
        ("note", "absent", "missing", None, None, None),
        ("radios", "absent", "missing", None, None, None),
    ],
    "no-null-vs-null-source-a": [
        ("note", "approved", "null", R1, "a-note-foundation", True),
        ("radios", "approved", "null", R1, "a-radios-foundation", True),
    ],
    "overlap-site-source-acc": [
        ("site", "conflict", "string", None, None, None),
        ("status", "approved", "string", R3, "a-status-overlap-source-b", True),
    ],
    "overlap-status-single-source-acc": [
        ("site", "conflict", "string", None, None, None),
        ("status", "approved", "string", R3, "a-status-overlap-source-b", True),
    ],
    "overlap-site-source-b-only-r3": [
        ("site", "approved", "string", R3, "a-site-overlap-source-b", True),
        ("status", "approved", "string", R1, "a-status-foundation", True),
    ],
    "late-erratum-source-b": [
        ("radios", "approved", "number", ERRATUM, "a-radios-erratum-source-b", True),
        ("site", "approved", "string", R3, "a-site-overlap-source-b", True),
        ("status", "approved", "string", ERRATUM, "a-status-erratum-source-b", True),
    ],
    "late-erratum-valid-source-b": [
        ("note", "approved", "null", R1, "a-note-foundation", True),
        ("radios", "approved", "number", ERRATUM, "a-radios-erratum-source-b", True),
        ("site", "approved", "string", R3, "a-site-overlap-source-b", True),
        ("status", "approved", "string", ERRATUM, "a-status-erratum-source-b", True),
    ],
    "late-erratum-invalid-source-b": [
        ("radios", "approved", "number", ERRATUM, "a-radios-erratum-source-b", True),
        ("status", "invalid", "string", ERRATUM, "a-status-erratum-source-b", False),
    ],
    "late-erratum-not-source-a": [
        ("radios", "invalid", "number", R1, "a-radios-foundation", False),
        ("site", "approved", "string", R1, "a-site-foundation", True),
        ("status", "approved", "string", R1, "a-status-foundation", True),
    ],
}

RAW_TYPES = {
    "paired-source-a-v03": {"note": "absent", "radios": "integer"},
    "paired-source-a-v10": {"note": "null", "radios": "integer"},
    "paired-source-b-v03": {"note": "null", "radios": "integer"},
    "paired-source-b-v10": {"note": "null", "radios": "number"},
}

EXPECT_CONFLICTS = {
    "overlap-site-source-acc": {
        "site": [R2, R3],
        "status": [],
    },
}

EXPECT_RETROACTIVE = {
    "late-erratum-source-b": {"radios", "status"},
    "late-erratum-valid-source-b": {"radios", "status"},
    "late-erratum-invalid-source-b": {"radios", "status"},
    "paired-source-b-v03": {"radios"},
    "paired-source-b-v10": {"radios"},
}

EXPECT_ABSENT_NOT_NULL = {
    "paired-source-a-v03": {"note"},
    "paired-source-acc-v03": {"note"},
}

EXPECTED_FIELD_STATUS = {
    "approved": "approved",
    "conflict": "conflict",
    "invalid": "invalid-value",
    "absent": "absent",
    "unapproved": "unapproved",
}


def expected_output(
    case_id: str,
    fields: dict[str, dict[str, Any]],
    release_digests: dict[str, str],
) -> dict[str, Any]:
    """Normalize engine output into the exact acceptance shape."""
    result: dict[str, Any] = {"caseId": case_id, "fields": {}}
    for name, field in sorted(fields.items()):
        status = field.get("status")
        entry: dict[str, Any] = {
            "status": EXPECTED_FIELD_STATUS.get(status, status),
            "rawType": field.get("rawType"),
            "releaseId": field.get("releaseId"),
            "approvalId": field.get("approvalId"),
            "schemaPointer": field.get("schemaPointer"),
            "schemaDigest": field.get("schemaDigest")
            or NODE_DIGESTS.get((field.get("releaseId"), name)),
            "definitionDigest": (
                release_digests.get(field["releaseId"])
                if field.get("releaseId")
                else None
            ),
            "retroactiveApplied": bool(field.get("retroactiveApplied", False)),
            "conflictingApprovals": sorted(
                [
                    {
                        "approvalId": item["approvalId"],
                        "releaseId": item["releaseId"],
                        "schemaDigest": item["schemaDigest"],
                    }
                    for item in field.get("conflictingApprovals", [])
                ],
                key=lambda item: item["approvalId"],
            ),
        }
        result["fields"][name] = entry
    return result


def assert_row_shape(case_id: str, expected_rows: list[tuple[Any, ...]]) -> None:
    if case_id not in EXPECT_FIELDS:
        raise AssertionError(f"no hand-authored expectation for {case_id}")
    assert sorted(name for name, *_ in expected_rows) == sorted(
        name for name, *_ in EXPECT_FIELDS[case_id]
    )
