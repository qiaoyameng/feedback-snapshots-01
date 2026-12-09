"""Rehearsal tests: constants are reproducible from the checked-in BSON files."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import bson
import pytest
from bson.binary import Binary

from device_migration.decode_matrix import decode_matrix, decode_with_c, decode_with_python
from device_migration.fixtures import (
    BATCH_FACTORIES,
    BUILD_SPECS,
    CONFLICT_CARDS,
    SUPERVISOR_REPRESENTATION,
    build_samples,
    load_batch,
)
from device_migration.model import payload_to_uuid, uuid_to_payload
from device_migration.queries import filter_document, filter_matches
from device_migration.report import ARTIFACT_ROOT, build_report

pytestmark = pytest.mark.default


@pytest.fixture(scope="module")
def artifacts() -> Path:
    build_samples(ARTIFACT_ROOT)
    return ARTIFACT_ROOT


@pytest.fixture(scope="module")
def report(artifacts: Path) -> dict[str, object]:
    return build_report()


def test_originals_are_real_bson(artifacts: Path) -> None:
    """Every stored original is a valid BSON document that decodes."""
    for name in BATCH_FACTORIES:
        batch = load_batch(name, artifacts)
        for ref_id in batch.refs:
            raw = (artifacts / "originals" / f"{name}__ref__{ref_id}.bson").read_bytes()
            assert bson.is_valid(raw)
            doc = bson.decode(raw)
            assert doc["_id"] == ref_id
            assert isinstance(doc["origin"], (Binary, bytes))


def test_originals_roundtrip_byte_for_byte(artifacts: Path) -> None:
    """Decoding then re-encoding an original must preserve type and bytes."""
    from bson import json_util

    for name in BATCH_FACTORIES:
        batch = load_batch(name, artifacts)
        for ref_id in batch.refs:
            raw = (artifacts / "originals" / f"{name}__ref__{ref_id}.bson").read_bytes()
            doc = bson.decode(raw)
            assert bson.encode(doc) == raw
            ext = json.loads(json_util.dumps(doc))["origin"]
            subtype = getattr(doc["origin"], "subtype", 0)
            assert int(ext["$binary"]["subType"], 16) == subtype
            back = json_util.loads(json_util.dumps(doc))["origin"]
            assert bytes(back) == bytes(doc["origin"])
            assert getattr(back, "subtype", 0) == subtype


def test_default_decode_keeps_binary_and_plain_types(artifacts: Path) -> None:
    ambiguous = load_batch("ambiguous_no_java_record", artifacts)
    for ref_id in ambiguous.refs:
        value = ambiguous.read_origin(ref_id)
        assert isinstance(value, Binary)
        assert value.subtype == 3

    plain = load_batch("plain_binary_same_bytes", artifacts)
    assert isinstance(plain.read_origin("R3"), bytes)
    assert not isinstance(plain.read_origin("R3"), Binary)


def test_decode_matrix_has_no_disagreements(artifacts: Path) -> None:
    ambiguous = load_batch("ambiguous_no_java_record", artifacts)
    for ref in ambiguous.refs.values():
        for row in decode_matrix(ref.origin):
            assert row["agree"], row
            assert row["c_extension"] == row["pure_python"]


def test_python_reference_path_is_independent_of_c(artifacts: Path) -> None:
    """The reference decoder must produce the same answer even if C is unusable."""
    batch = load_batch("ambiguous_no_java_record", artifacts)
    for ref in batch.refs.values():
        for representation in ("UNSPECIFIED", "JAVA_LEGACY", "CSHARP_LEGACY", "STANDARD"):
            assert decode_with_c(ref.origin, representation) == decode_with_python(
                ref.origin, representation
            )


def test_two_legal_indexes_differ_on_one_device(report: dict[str, object]) -> None:
    ambiguous = report["ambiguous"]
    assert ambiguous["legal_index_count"] == 2
    first, second = ambiguous["legal_indexes"]
    assert first["R1"] != second["R1"]
    assert first["R2"] != second["R2"]
    assert first == {"R1": "D1", "R2": "D2"}
    assert second == {"R1": "D2", "R2": "D3"}


def test_every_legal_index_is_one_to_one(report: dict[str, object]) -> None:
    for index in report["ambiguous"]["legal_indexes"]:
        assert len(set(index.values())) == len(index)


def test_shared_candidate_is_real_not_coincidental(artifacts: Path) -> None:
    """R1's C# preimage is the same UUID as R2's Java preimage (both D2)."""
    batch = load_batch("ambiguous_no_java_record", artifacts)
    assert payload_to_uuid(batch.refs["R1"].origin, "CSHARP_LEGACY") == payload_to_uuid(
        batch.refs["R2"].origin, "JAVA_LEGACY"
    )
    assert payload_to_uuid(batch.refs["R1"].origin, "CSHARP_LEGACY") == batch.devices[
        "D2"
    ].identity


def test_rejected_cross_branch_collides(artifacts: Path) -> None:
    """Java for R1 and C# for R2 forces both refs onto D2."""
    batch = load_batch("ambiguous_no_java_record", artifacts)
    java_r1 = payload_to_uuid(batch.refs["R1"].origin, "JAVA_LEGACY")
    csharp_r2 = payload_to_uuid(batch.refs["R2"].origin, "CSHARP_LEGACY")
    assert java_r1 != csharp_r2
    # The cross combination is D2 / D2, i.e. the same device twice.
    assert payload_to_uuid(batch.refs["R1"].origin, "JAVA_LEGACY") == uuid.UUID(
        "00112233-4455-6677-8899-aabbccddeeff"
    )
    assert payload_to_uuid(batch.refs["R2"].origin, "JAVA_LEGACY") == uuid.UUID(
        "44556677-2233-0011-ffee-ddccbbaa9988"
    )
    assert payload_to_uuid(batch.refs["R1"].origin, "CSHARP_LEGACY") == uuid.UUID(
        "44556677-2233-0011-ffee-ddccbbaa9988"
    )


def test_standard_uuid_ignores_legacy_representation(artifacts: Path) -> None:
    batch = load_batch("standard_uuid", artifacts)
    origin = batch.read_origin("R6")
    assert isinstance(origin, Binary) and origin.subtype == 4
    confirmed = batch.confirmed(source_representation="JAVA_LEGACY")
    assert confirmed.index == {"R6": "D1"}
    assert confirmed.support[0].representation == "STANDARD"


def test_plain_binary_is_never_promoted(report: dict[str, object]) -> None:
    plain = report["plain_binary"]
    assert plain["origin_reading"]["python_type"] == "bytes"
    assert plain["uuid_index"] == {}
    assert plain["is_unresolved"] is False
    assert plain["retained_as_stored"]
    rows = plain["query_rows"]
    assert any(row["origin_query"] == "match" for row in rows)
    assert all(row["typed_query"] != "match" for row in rows)
    assert plain["divergence"]


def test_same_bytes_legacy_and_plain_are_distinct(artifacts: Path) -> None:
    batch = load_batch("same_bytes_legacy_and_plain", artifacts)
    r4 = batch.read_origin("R4")
    r5 = batch.read_origin("R5")
    assert bytes(r4) == bytes(r5)
    assert r4.subtype == 3
    assert isinstance(r5, bytes)
    # R5 is retained, R4 remains ambiguous between two devices.
    assert len(batch.indices()) == 2
    assert batch.enumerate()[0].retained == ("R5",)


def test_evidence_cannot_promote_plain_binary(artifacts: Path) -> None:
    """A card that claims plain Binary maps to a UUID device is rejected."""
    batch = load_batch("plain_binary_same_bytes", artifacts)
    attempts = batch.enumerate(
        source_representation="CSHARP_LEGACY", evidence={"R3": "D4"}
    )
    assert len(attempts) == 1
    assert attempts[0].index == {}
    assert attempts[0].retained == ("R3",)
    assert any(item["ref_id"] == "R3" for item in attempts[0].rejected)


def test_evidence_cannot_invent_a_device(artifacts: Path) -> None:
    batch = load_batch("ambiguous_no_java_record", artifacts)
    attempts = batch.enumerate(
        source_representation="JAVA_LEGACY", evidence={"R1": "D3"}
    )
    assert len(attempts) == 1
    assert attempts[0].index == {"R1": "D1", "R2": "D2"}
    assert any(item["ref_id"] == "R1" for item in attempts[0].rejected)


def test_supervisor_evidence_reduces_to_single_index(report: dict[str, object]) -> None:
    supervisor = report["supervisor"]
    assert supervisor["indexes_before_count"] == 2
    assert supervisor["remaining_index_count"] == 1
    assert supervisor["confirmed_index"] == {"R1": "D2", "R2": "D3"}
    assert supervisor["eliminated"]


def test_source_representation_alone_still_leaves_one_choice(artifacts: Path) -> None:
    """Java vs C# is settled by the supervisor note but not a mapping."""
    batch = load_batch("supervisor_evidence", artifacts)
    assert batch.indices(source_representation=SUPERVISOR_REPRESENTATION) == [
        {"R1": "D2", "R2": "D3"}
    ]


def test_conflicting_cards_preserve_original_query(report: dict[str, object]) -> None:
    conflict = report["conflict"]
    assert conflict["original_query_still_valid"]
    assert conflict["pairwise_conflict"] == [
        card.evidence_id for card in CONFLICT_CARDS
    ]
    assert conflict["computed"][0]["index"] == {"R1": "D2", "R2": "D3"}
    assert any(
        item["ref_id"] == "R2" for item in conflict["computed"][0]["rejected"]
    )


def test_conflict_validity_is_derived_from_natural_index(report: dict[str, object]) -> None:
    conflict = report["conflict"]
    assert conflict["natural_index_without_cards"] == {"R1": "D2", "R2": "D3"}
    assert conflict["conflicting_refs"] == ["R2"]
    assert conflict["computed"][0]["index"] == conflict["natural_index_without_cards"]


def test_conflict_detected_by_two_actual_queries(report: dict[str, object]) -> None:
    queries = report["conflict"]["original_queries"]
    assert queries[0]["new_typed_query"] == "match"
    assert queries[1]["new_typed_query"] == "no-match"
    assert queries[0]["claimed_device"] == queries[1]["claimed_device"]


def test_replay_never_changes_ownership(report: dict[str, object]) -> None:
    replay = report["replay"]
    assert replay["stable"]
    assert replay["first_digest"] == replay["second_digest"]
    assert replay["first_index"] == replay["second_index"]


def test_typed_filter_carries_subtype() -> None:
    value = Binary(bytes.fromhex("00112233445566778899aabbccddeeff"), 4)
    doc = filter_document(value)
    assert doc["$binary"]["subType"] == "04"
    assert doc["$binary"]["base64"] == "ABEiM0RVZneImaq7zN3u/w=="


def test_filter_roundtrip_preserves_type_and_subtype() -> None:
    """The real $binary filter must not match subtype-0 bytes as a UUID."""
    from device_migration.queries import filter_matches

    payload = bytes.fromhex("11003322776655448899aabbccddeeff")
    candidate = Binary(payload, 4)
    assert filter_matches(candidate, candidate)
    assert not filter_matches(payload, candidate)
    assert not filter_matches(Binary(payload, 3), candidate)


def test_build_uses_this_checkouts_bson() -> None:
    assert "bson" in BUILD_SPECS["bson_file"]
    assert BUILD_SPECS["has_c"] is True


def test_manifest_matches_generated_files(artifacts: Path) -> None:
    manifest = json.loads((artifacts / "manifest.json").read_text())
    for name, batch_info in manifest["batches"].items():
        for relative in batch_info["files"].values():
            assert (artifacts / relative).exists()


def test_uuid_roundtrip_for_all_representations() -> None:
    value = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
    for representation in ("PYTHON_LEGACY", "JAVA_LEGACY", "CSHARP_LEGACY", "STANDARD"):
        payload = uuid_to_payload(value, representation)
        assert payload_to_uuid(payload, representation) == value
