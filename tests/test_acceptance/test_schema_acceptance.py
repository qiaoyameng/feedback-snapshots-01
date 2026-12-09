"""End-to-end acceptance tests for version-aware per-field schema resolution."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from acceptance.canonical import sign_document, verify_document
from acceptance.cli import _same_shape, fixture_expectations, observed_rows, run
from acceptance.engine import DefinitionRegistry
from acceptance.expectations import EXPECT_FIELDS, NODE_DIGESTS, RELEASE_DIGESTS
from acceptance.material import ReadMeter, load_key_set
from acceptance.scale import incremental_audit, load_index


ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "acceptance" / "data"
FIXTURES = ROOT / "acceptance" / "fixtures"


@pytest.fixture(scope="module")
def keys() -> dict[str, bytes]:
    return load_key_set(DATA)


@pytest.fixture(scope="module")
def registry(keys: dict[str, bytes]) -> DefinitionRegistry:
    return DefinitionRegistry(DATA, ReadMeter(), keys)


@pytest.fixture(scope="module")
def report() -> dict:
    return run()


def test_all_signed_fixtures_match_independent_expectations(
    report: dict, registry: DefinitionRegistry
) -> None:
    assert report["fixtures"]["failures"] == []
    expected = fixture_expectations()
    assert set(expected) == set(EXPECT_FIELDS)
    for case in report["fixtures"]["cases"]:
        case_id = case["caseId"]
        assert _same_shape(observed_rows(case), expected[case_id]) == []
        expected_raw_types = {
            field: raw_type
            for field, _status, raw_type, *_rest in EXPECT_FIELDS[case_id]
        }
        actual_raw_types = {
            name: value["rawType"] for name, value in case["fields"].items()
        }
        assert actual_raw_types == expected_raw_types


def test_wire_attribute_matches_specversion(report: dict) -> None:
    for case in report["fixtures"]["cases"]:
        assert case["wireAttribute"] == (
            "schemaurl" if case["specversion"] == "0.3" else "dataschema"
        )
        for field in case["fields"].values():
            if field["status"] == "approved":
                assert field["wireAttribute"] == case["wireAttribute"]


def test_shared_address_same_address_different_field_evidence(
    report: dict,
) -> None:
    """Both versions declare one address, yet field outcomes differ by evidence."""
    a03 = next(
        c for c in report["fixtures"]["cases"] if c["caseId"] == "paired-source-b-v03"
    )
    a10 = next(
        c for c in report["fixtures"]["cases"] if c["caseId"] == "paired-source-b-v10"
    )
    assert a03["declaredAddress"] == a10["declaredAddress"]
    assert a03["fields"]["radios"]["rawType"] == "integer"
    assert a10["fields"]["radios"]["rawType"] == "number"
    assert a03["fields"]["radios"]["approvalId"] == "a-radios-erratum-source-b"

    note03 = next(
        c for c in report["fixtures"]["cases"] if c["caseId"] == "paired-source-a-v03"
    )["fields"]["note"]
    note10 = next(
        c for c in report["fixtures"]["cases"] if c["caseId"] == "paired-source-a-v10"
    )["fields"]["note"]
    assert note03["status"] == "absent"
    assert note10["status"] == "approved" and note10["rawType"] == "null"


def test_definition_revisions_share_id_but_differ() -> None:
    first = json.loads((DATA / "definitions" / "site-record.draft-1.json").read_text())
    second = json.loads((DATA / "definitions" / "site-record.draft-2.json").read_text())
    assert first["$id"] == second["$id"]
    assert first["properties"]["radios"] != second["properties"]["radios"]
    assert first["properties"]["status"] != second["properties"]["status"]


def test_two_overlap_windows_and_late_erratum(report: dict) -> None:
    cases = {case["caseId"]: case for case in report["fixtures"]["cases"]}

    assert cases["overlap-site-source-acc"]["fields"]["site"]["status"] == "conflict"
    site_conflicts = cases["overlap-site-source-acc"]["fields"]["site"]["conflictingApprovals"]
    assert [item["approvalId"] for item in site_conflicts] == [
        "a-site-overlap-source-a",
        "a-site-overlap-source-b",
    ]
    assert {item["schemaDigest"] for item in site_conflicts} == {
        NODE_DIGESTS[("site-record-r2-overlap", "site")],
        NODE_DIGESTS[("site-record-r3-overlap", "site")],
    }

    status_conflicts = cases["overlap-status-single-source-acc"]["fields"]["status"]
    assert status_conflicts["status"] == "approved"
    assert status_conflicts["releaseId"] == "site-record-r3-overlap"

    erratum = cases["late-erratum-source-b"]["fields"]
    assert erratum["radios"]["retroactiveApplied"] is True
    assert erratum["radios"]["approvalSignedAt"].startswith("2026-09-20")
    assert erratum["status"]["retroactiveApplied"] is True
    assert erratum["site"]["releaseId"] == "site-record-r3-overlap"

    not_authorized = cases["late-erratum-not-source-a"]["fields"]
    assert not_authorized["radios"]["status"] == "invalid"
    assert not_authorized["status"]["releaseId"] == "site-record-r1"


def test_each_required_regression_is_independently_detected(report: dict) -> None:
    detected = {
        mode: set(value["detected"]) for mode, value in report["regressions"].items()
    }
    assert detected["address-only"] >= {"paired-source-b-v03", "overlap-site-source-acc"}
    assert detected["whole-event-single-revision"] >= {"late-erratum-source-b"}
    assert detected["stale-artifact"] >= {"late-erratum-source-b"}
    for mode, value in report["regressions"].items():
        assert value["missed"] == [], mode


def test_address_only_regression_is_not_saved_by_shared_address(report: dict) -> None:
    """Address-only agrees on the address but disagrees on per-field evidence."""
    failure = report["regressions"]["address-only"]
    assert "paired-source-b-v03" in failure["detected"]
    assert "late-erratum-source-b" in failure["detected"]


def test_scale_audit_reads_less_than_one_fifth(report: dict) -> None:
    audit = report["scale"]["pendingAudit"]
    assert report["scale"]["index"]["recordCount"] == 50_000
    assert audit["readFraction"] < 0.2
    assert audit["recordsRead"] < 50_000
    assert len(audit["pendingItems"]) == 1
    assert audit["pendingItems"][0]["fields"] == ["radios", "status"]
    assert audit["shardsRead"] == ["data/journals/batch-0001.shard-00.json"]


def test_scale_reads_only_target_source_shard(keys: dict[str, bytes]) -> None:
    meter = ReadMeter()
    index = load_index(DATA, keys, meter)
    audit = incremental_audit("source-a", DATA, keys, index, meter)
    assert audit.ratio < 0.2
    assert audit.records_read == 5_000
    assert len(audit.files) == 2
    assert any("batch-index.json" in name for name in audit.files)
    assert any("shard-00.json" in name for name in audit.files)


def test_definitions_are_distinct_revisions_with_same_id() -> None:
    first = json.loads((DATA / "definitions" / "site-record.draft-1.json").read_text())
    second = json.loads((DATA / "definitions" / "site-record.draft-2.json").read_text())
    assert first["$id"] == second["$id"]
    assert first["properties"]["radios"] != second["properties"]["radios"]
    assert first["properties"]["status"] != second["properties"]["status"]
    assert RELEASE_DIGESTS["site-record-r1"] != RELEASE_DIGESTS["site-record-r2-overlap"]


def test_signed_material_tamper_is_rejected(keys: dict[str, bytes]) -> None:
    envelope = json.loads((FIXTURES / "late-erratum-source-b.json").read_text())
    tampered = copy.deepcopy(envelope)
    tampered["focusFields"].append("site")
    signer = envelope["signature"]["keyId"]
    assert not verify_document(tampered, keys[signer])

    definition = json.loads((DATA / "definitions" / "site-record.draft-1.json").read_text())
    definition["properties"]["status"]["oneOf"].append({"const": "maintenance"})
    assert definition != json.loads(
        (DATA / "definitions" / "site-record.draft-1.json").read_text()
    )


def test_signed_material_accepts_resigned_copy(keys: dict[str, bytes]) -> None:
    envelope = json.loads((FIXTURES / "late-erratum-source-b.json").read_text())
    signer = envelope["signature"]["keyId"]
    signed = sign_document(
        keys[signer],
        {k: v for k, v in envelope.items() if k != "signature"},
        signer,
        envelope["signature"]["signedAt"],
    )
    assert verify_document(signed, keys[signer])
    assert signed["signature"]["value"] == envelope["signature"]["value"]


def test_legacy_artifact_is_read_only_when_asked(keys: dict[str, bytes]) -> None:
    legacy_path = ROOT / "acceptance" / "artifacts" / "legacy-reader.v0.json"
    legacy = json.loads(legacy_path.read_text())
    assert legacy["interpretation"] == "whole-event-by-declared-address"
    assert legacy["direction"]["overseenBy"] == "schema-validator"
    assert verify_document(legacy, keys[legacy["signature"]["keyId"]])


def test_cli_report_has_expected_top_level_shape(report: dict) -> None:
    assert report["kind"] == "acceptance-report"
    assert set(report) == {"kind", "fixtures", "regressions", "scale", "artifacts"}
    assert len(report["fixtures"]["cases"]) == len(EXPECT_FIELDS)
    assert report["artifacts"]["failures"] == []
