"""Command-line acceptance runner.

`python -m acceptance.cli` prints machine-readable evidence for every fixture,
four distinct fault modes, and the 50k-record incremental read measurement.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from acceptance.canonical import sha256_digest, verify_document
from acceptance.engine import DefinitionRegistry
from acceptance.expectations import (
    EXPECT_CONFLICTS,
    EXPECT_FIELDS,
    EXPECT_RETROACTIVE,
    NODE_DIGESTS,
    R2,
    R3,
    RELEASE_DIGESTS,
)
from acceptance.faults import (
    FAULT_MODES,
    MODE_STALE_ARTIFACT,
    MODE_VERSION_ADDRESS_ONLY,
    MODE_WHOLE_EVENT_SINGLE_REVISION,
    address_only_reader,
    stale_artifact_reader,
    whole_event_reader,
)
from acceptance.material import ReadMeter, load_key_set
from acceptance.scale import incremental_audit, load_index


ROOT = Path(__file__).parent
DATA = ROOT / "data"
ARTIFACTS = ROOT / "artifacts"
FIXTURES = ROOT / "fixtures"


def _load_json_with_signature(
    path: Path, keys: dict[str, bytes], meter: ReadMeter
) -> dict[str, Any]:
    document = meter.read_json(path)
    signature = document.get("signature")
    if not isinstance(signature, dict) or signature.get("keyId") not in keys:
        raise SystemExit(f"{path}: unsigned or unknown signer")
    if not verify_document(document, keys[signature["keyId"]]):
        raise SystemExit(f"{path}: signature verification failed")
    return document


def _same_shape(actual: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Report every path that differs, including missing expected fields."""
    problems: list[str] = []

    def walk(left: Any, right: Any, path: str) -> None:
        if isinstance(right, dict):
            if not isinstance(left, dict):
                problems.append(f"{path}: expected object, got {type(left).__name__}")
                return
            for key in sorted(set(right) | set(left)):
                if key not in right:
                    problems.append(f"{path}.{key}: unexpected")
                elif key not in left:
                    problems.append(f"{path}.{key}: missing")
                else:
                    walk(left[key], right[key], f"{path}.{key}")
            return
        if isinstance(right, list):
            if not isinstance(left, list):
                problems.append(f"{path}: expected list")
                return
            if len(left) != len(right):
                problems.append(f"{path}: list length {len(left)} != {len(right)}")
            for index, item in enumerate(right):
                if index < len(left):
                    walk(left[index], item, f"{path}[{index}]")
            return
        if left != right:
            problems.append(f"{path}: actual={left!r} expected={right!r}")

    walk(actual, expected, "$")
    return problems


def fixture_expectations() -> dict[str, Any]:
    expected: dict[str, Any] = {}
    for case_id, rows in EXPECT_FIELDS.items():
        fields = {}
        for field, status, raw_type, release_id, approval_id, valid in rows:
            fields[field] = {
                "status": status,
                "rawType": raw_type,
                "releaseId": release_id,
                "approvalId": approval_id,
                "schemaPointer": f"/properties/{field}" if release_id else None,
                "schemaDigest": NODE_DIGESTS.get((release_id, field)),
                "definitionDigest": RELEASE_DIGESTS.get(release_id),
                "valid": valid,
                "retroactiveApplied": field in EXPECT_RETROACTIVE.get(case_id, set()),
            }
        expected[case_id] = {"caseId": case_id, "fields": fields}
    return expected


def observed_rows(actual: dict[str, Any]) -> dict[str, Any]:
    rows = {}
    for field, value in actual["fields"].items():
        rows[field] = {
            "status": value["status"],
            "rawType": value["rawType"],
            "releaseId": value.get("releaseId"),
            "approvalId": value.get("approvalId"),
            "schemaPointer": value.get("schemaPointer"),
            "schemaDigest": value.get("schemaDigest"),
            "definitionDigest": value.get("definitionDigest"),
            "valid": value.get("validation", {}).get("valid"),
            "retroactiveApplied": value.get("retroactiveApplied", False),
        }
    return {"caseId": actual["caseId"], "fields": rows}


def verify_fixtures(keys: dict[str, bytes]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    meter = ReadMeter()
    registry = DefinitionRegistry(DATA, meter, keys)
    cases: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for path in sorted(FIXTURES.glob("*.json")):
        envelope = meter.read_json(path)
        signature = envelope.get("signature")
        if not isinstance(signature, dict) or signature.get("keyId") not in keys:
            failures.append({"caseId": path.stem, "problems": ["unsigned fixture"]})
            continue
        if not verify_document(envelope, keys[signature["keyId"]]):
            failures.append({"caseId": path.stem, "problems": ["fixture signature invalid"]})
            continue
        actual = registry.evaluate(envelope)
        cases.append(actual)

    expected = fixture_expectations()
    for actual_case in cases:
        case_id = actual_case["caseId"]
        if case_id not in EXPECT_FIELDS:
            failures.append({"caseId": case_id, "problems": ["no expectation"]})
            continue
        expected_case = expected[case_id]
        actual_shape = observed_rows(actual_case)
        problems = _same_shape(actual_shape, expected_case)
        for field, expected_conflicts in EXPECT_CONFLICTS.get(case_id, {}).items():
            actual_conflicts = actual_case["fields"].get(field, {}).get(
                "conflictingApprovals", []
            )
            expected_ids = {
                {
                    (R2, "site"): "a-site-overlap-source-a",
                    (R3, "site"): "a-site-overlap-source-b",
                    (R2, "status"): "a-status-overlap-source-a",
                    (R3, "status"): "a-status-overlap-source-b",
                }[(rid, field)]: rid
                for rid in expected_conflicts
            }
            actual_ids = {
                item["approvalId"]: item["releaseId"] for item in actual_conflicts
            }
            if actual_ids != expected_ids:
                problems.append(
                    f"$.fields.{field}.conflictingApprovals: actual={actual_ids} "
                    f"expected={expected_ids}"
                )
            for item in actual_conflicts:
                release = registry.releases[item["releaseId"]]
                from acceptance.material import pointer_digest

                expected_digest = pointer_digest(
                    release.root, f"/properties/{field}"
                )
                if item["schemaDigest"] != expected_digest:
                    problems.append(
                        f"$.fields.{field}.conflictingApprovals.{item['approvalId']}."
                        f"schemaDigest actual={item['schemaDigest']} expected={expected_digest}"
                    )
        if problems:
            failures.append({"caseId": case_id, "problems": problems})

    return cases, {
        "expected": expected,
        "cases": cases,
        "failures": failures,
        "readBytes": meter.total,
    }


def verify_regressions(
    cases: list[dict[str, Any]], keys: dict[str, bytes]
) -> dict[str, Any]:
    """Run the three named faulty readers against the exact same fixtures."""
    registry = DefinitionRegistry(DATA, ReadMeter(), keys)
    results: dict[str, Any] = {}
    for mode in FAULT_MODES:
        if mode == MODE_VERSION_ADDRESS_ONLY:
            reader = lambda envelope: address_only_reader(envelope, registry.releases, registry.approvals)
        elif mode == MODE_WHOLE_EVENT_SINGLE_REVISION:
            reader = lambda envelope: whole_event_reader(envelope, registry.releases, registry.approvals, "site-record-r2-overlap")
        else:
            stale = {
                "releaseId": "site-record-r2-overlap",
                "approvalId": "legacy::a-radios-foundation",
                "declaredAddress": "https://schemas.relay.example.org/site-record",
            }
            reader = lambda envelope: stale_artifact_reader(envelope, registry.releases, registry.approvals, stale)
        detected: list[str] = []
        undetected: list[str] = []
        for path in sorted(FIXTURES.glob("*.json")):
            envelope = json.loads(path.read_text(encoding="utf-8"))
            actual = observed_rows(reader(envelope))
            expected = {
                "caseId": envelope["caseId"],
                "fields": {
                    field: {
                        "status": status,
                        "rawType": raw_type,
                        "releaseId": release_id,
                        "approvalId": approval_id,
                    }
                    for field, status, raw_type, release_id, approval_id, _valid
                    in EXPECT_FIELDS[envelope["caseId"]]
                },
            }
            actual = {
                "caseId": actual["caseId"],
                "fields": {
                    field: {
                        "status": value["status"],
                        "rawType": value["rawType"],
                        "releaseId": value["releaseId"],
                        "approvalId": value["approvalId"],
                    }
                    for field, value in actual["fields"].items()
                },
            }
            problems = _same_shape(actual, expected)
            if problems:
                detected.append(envelope["caseId"])
            else:
                undetected.append(envelope["caseId"])
        results[mode] = {
            "description": FAULT_MODES[mode].description,
            "detected": detected,
            "missed": undetected,
        }
    return results


def verify_scale(keys: dict[str, bytes]) -> dict[str, Any]:
    meter = ReadMeter()
    index = load_index(DATA, keys, meter)
    result = incremental_audit("source-a", DATA, keys, index, meter)
    return {
        "index": {
            "batchId": index.batch_id,
            "recordCount": index.record_count,
            "shardCount": index.shard_count,
            "fullBatchBytes": index.full_batch_bytes,
        },
        "pendingAudit": result.to_json(),
    }


def verify_artifacts(keys: dict[str, bytes]) -> dict[str, Any]:
    """Verify the signed checksum manifest and current pointers."""
    meter = ReadMeter()
    checksums = _load_json_with_signature(ARTIFACTS / "checksums.json", keys, meter)
    pointers = _load_json_with_signature(
        ARTIFACTS / "current-pointers.json", keys, meter
    )
    failures: list[str] = []
    for relative, expected in checksums["entries"].items():
        path = ROOT.parent / relative
        if not path.exists():
            failures.append(f"missing artifact {relative}")
            continue
        digest = sha256_digest(meter.read_bytes(path))
        if digest != expected:
            failures.append(f"{relative}: checksum mismatch")
    for name, expected in checksums["computed"]["definitions"].items():
        release = json.loads((DATA / "releases" / f"{name}.json").read_text())
        definition = (DATA / release["definitionPath"]).read_bytes()
        if sha256_digest(definition) != expected:
            failures.append(f"computed definition changed: {name}")
    for relative in (
        pointers["fixtures"],
        pointers["definitions"],
        pointers["releases"],
        pointers["approvals"],
        pointers["journalRoot"],
    ):
        if not (ROOT.parent / relative).is_dir():
            failures.append(f"pointer target missing: {relative}")
    if not (ROOT.parent / pointers["batchIndex"]).is_file():
        failures.append(f"pointer target missing: {pointers['batchIndex']}")
    return {
        "checksumsRequired": len(checksums["entries"]),
        "failures": failures,
        "readBytes": meter.total,
    }


def run() -> dict[str, Any]:
    keys = load_key_set(DATA)
    cases, fixture_report = verify_fixtures(keys)
    regressions = verify_regressions(cases, keys)
    scale = verify_scale(keys)
    artifacts = verify_artifacts(keys)
    return {
        "kind": "acceptance-report",
        "fixtures": fixture_report,
        "regressions": regressions,
        "scale": scale,
        "artifacts": artifacts,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--json", action="store_true", help="emit the full JSON report"
    )
    args = parser.parse_args()
    report = run()
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    ok = (
        not report["fixtures"]["failures"]
        and all(not value["missed"] for value in report["regressions"].values())
        and not report["artifacts"]["failures"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
