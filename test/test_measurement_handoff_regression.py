"""Regression tests for the measurement handoff precision/type-loss audit.

These tests exercise the standalone ``measurement_handoff`` package against the
repository's own ``bson`` implementation.  They do not require a MongoDB server:
all archives are BSON volumes written to ``tmp_path`` and replayed in-process.

The heavy end-to-end gate (``test_acceptance_battery_all_requirements``) runs
the 100,000-row mixed corpus through shard-count / order / re-ingestion
variants and the 64 MiB traced-memory budget via
:func:`measurement_handoff.acceptance.run_checks`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from measurement_handoff.acceptance import run_checks
from measurement_handoff.audit import (
    compare_runs,
    load_collisions,
    load_ledger_index,
    naive_endpoint_groups,
    run_audit,
)
from measurement_handoff.bson_wire import (
    WIRE_DECIMAL128,
    WIRE_DOUBLE,
    WIRE_INT32,
    WIRE_INT64,
    WIRE_NULL,
    find_top_level_type,
)
from measurement_handoff.cli import main as cli_main
from measurement_handoff.corpus import (
    curated_specs,
    write_corpus_dir,
)
from measurement_handoff.model import STAGE_PLAIN_COERCE
from measurement_handoff.policy import numeric_key

REPO_ROOT = Path(__file__).resolve().parent.parent
CURATED_IDS = {item.occurrence_id for item in curated_specs()}


@pytest.fixture(scope="module")
def curated_run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    base = tmp_path_factory.mktemp("curated")
    corpus_dir = base / "corpus"
    results_dir = base / "results"
    write_corpus_dir(curated_specs(), corpus_dir, volumes=2, seed=1)
    summary = run_audit(corpus_dir, results_dir, memory_budget_mib=None, trace_memory=False)
    index = load_ledger_index(results_dir)
    collisions = load_collisions(results_dir)
    return {
        "base": base,
        "results": results_dir,
        "summary": summary,
        "index": index,
        "collisions": collisions,
    }


def _row(curated_run: dict[str, Any], occurrence_id: str) -> dict[str, Any]:
    return curated_run["index"][occurrence_id]


def _group(curated_run: dict[str, Any], path: str, key: str) -> dict[str, Any] | None:
    for group in curated_run["collisions"]["groups"]:
        if group["path"] == path and group["endpoint_numeric_key"] == key:
            return group
    return None


def test_bson_wire_scanner_reads_authoritative_type_bytes() -> None:
    import bson
    from bson.decimal128 import Decimal128
    from bson.int64 import Int64

    documents: dict[str, tuple[dict[str, Any], int | None]] = {
        "i32": ({"reading": 42}, WIRE_INT32),
        "i64": ({"reading": Int64(42)}, WIRE_INT64),
        "double": ({"reading": 42.0}, WIRE_DOUBLE),
        "decimal": ({"reading": Decimal128("42")}, WIRE_DECIMAL128),
        "null": ({"reading": None}, WIRE_NULL),
        "missing": ({"other": 1}, None),
    }
    for name, (document, expected_type) in documents.items():
        raw = bson.encode(document)
        assert find_top_level_type(raw, "reading") == expected_type, name


def test_numeric_key_is_exact_for_high_precision_decimal128() -> None:
    boundary_high = Decimal("100.00000000000000000000000001")
    assert numeric_key(boundary_high) == "100.00000000000000000000000001"
    assert numeric_key(Decimal("42.00")) == "42"
    assert numeric_key(Decimal("-0.0")) == "-0"


def test_curated_corpus_has_one_row_per_occurrence(curated_run: dict[str, Any]) -> None:
    assert curated_run["summary"].total_rows == len(curated_specs()) == 24
    assert len(curated_run["index"]) == 24
    assert CURATED_IDS <= set(curated_run["index"])


def test_boundary_pair_first_loss_is_plain_coerce_stage(curated_run: dict[str, Any]) -> None:
    low = _row(curated_run, "SPEC-BND-LOW")
    high = _row(curated_run, "SPEC-BND-HIGH")
    for row in (low, high):
        plain = row["plain"]
        assert plain["first_loss_stage"] == STAGE_PLAIN_COERCE
        assert plain["first_loss_label_zh"] is not None
        assert plain["loss_kind"] == "precision_and_type"
        assert plain["final_token"] == "100.0"
        assert plain["endpoint_numeric_key"] == "100"
        assert plain["range_basis"] == "float64_nearest_rounding_envelope"
        low_bound, high_bound = Decimal(plain["provable_low"]), Decimal(plain["provable_high"])
        assert low_bound < Decimal(100) < high_bound

    group = _group(curated_run, "plain_json", "100")
    assert group is not None and group["danger"] is True
    assert {"SPEC-BND-LOW", "SPEC-BND-HIGH"} <= set(group["occurrence_ids"])
    assert "precision_collision" in group["tags"]


def test_boundary_pair_eligibility_flip_is_recorded(curated_run: dict[str, Any]) -> None:
    low = _row(curated_run, "SPEC-BND-LOW")
    high = _row(curated_run, "SPEC-BND-HIGH")
    assert low["original_decision"] == "accepted"
    assert high["original_decision"] == "rejected_out_of_range"
    assert low["plain"]["decision"] == "accepted"
    assert high["plain"]["decision"] == "accepted"
    assert high["plain"]["eligibility_changed"] is True
    assert low["plain"]["eligibility_changed"] is False
    group = _group(curated_run, "plain_json", "100")
    assert "eligibility_flip" in group["tags"]
    assert high["canonical"]["decision"] == "rejected_out_of_range"
    assert high["canonical"]["eligibility_changed"] is False


def test_canonical_path_preserves_boundary_values_exactly(curated_run: dict[str, Any]) -> None:
    expectations = {
        "SPEC-BND-LOW": "99.99999999999999999999999999",
        "SPEC-BND-HIGH": "100.00000000000000000000000001",
    }
    for occurrence_id, expected in expectations.items():
        canonical = _row(curated_run, occurrence_id)["canonical"]
        assert canonical["first_loss_stage"] is None
        assert canonical["loss_kind"] == "none"
        assert canonical["final_wire_kind"] == "bson_decimal128"
        assert canonical["final_decimal"] == expected
        assert canonical["provable_low"] == expected
        assert canonical["provable_high"] == expected
        assert canonical["range_basis"] == "canonical_ejson_exact_type_preserved"


def test_same_display_42_keeps_four_original_types(curated_run: dict[str, Any]) -> None:
    expected = {
        "SPEC-T42-I32": "bson_int32",
        "SPEC-T42-I64": "bson_int64",
        "SPEC-T42-DEC": "bson_decimal128",
        "SPEC-T42-DBL": "bson_double",
    }
    for occurrence_id, kind in expected.items():
        row = _row(curated_run, occurrence_id)
        assert row["original_kind"] == kind
        assert row["canonical"]["final_wire_kind"] == kind
        assert row["plain"]["final_wire_kind"] == "bson_double"

    plain_group = _group(curated_run, "plain_json", "42")
    assert plain_group is not None and plain_group["danger"] is True
    assert set(expected) <= set(plain_group["occurrence_ids"])
    canonical_group = _group(curated_run, "canonical_ejson", "42")
    assert canonical_group is not None
    assert canonical_group["danger"] is False
    assert "same_numeric_value_types_preserved" in canonical_group["tags"]
    assert set(canonical_group["original_kinds"]) == set(expected.values())


def test_int64_2p53_collision_first_loss_stage(curated_run: dict[str, Any]) -> None:
    first = _row(curated_run, "SPEC-BIG-I64-A")
    second = _row(curated_run, "SPEC-BIG-I64-B")
    assert first["plain"]["final_token"] == "9007199254740992.0"
    assert second["plain"]["final_token"] == "9007199254740992.0"
    assert second["plain"]["first_loss_stage"] == STAGE_PLAIN_COERCE
    assert second["plain"]["loss_kind"] == "precision_and_type"
    group = _group(curated_run, "plain_json", "9007199254740992")
    assert group is not None and group["danger"] is True
    assert {"SPEC-BIG-I64-A", "SPEC-BIG-I64-B"} <= set(group["occurrence_ids"])
    assert second["canonical"]["final_wire_kind"] == "bson_int64"
    assert second["canonical"]["final_token"] == "9007199254740993"


def test_negative_zero_sign_is_preserved_and_flagged(curated_run: dict[str, Any]) -> None:
    neg_double = _row(curated_run, "SPEC-NEG0-DBL")
    pos_double = _row(curated_run, "SPEC-POS0-DBL")
    neg_decimal = _row(curated_run, "SPEC-NEG0-DEC")
    assert neg_double["negative_zero"] is True
    assert neg_double["plain"]["final_token"] == "-0.0"
    assert neg_double["canonical"]["final_token"] == "-0.0"
    assert neg_double["canonical"]["final_wire_kind"] == "bson_double"
    assert pos_double["negative_zero"] is False
    assert pos_double["plain"]["final_token"] == "0.0"
    assert neg_decimal["negative_zero"] is True
    assert neg_decimal["canonical"]["final_wire_kind"] == "bson_decimal128"
    assert neg_decimal["canonical"]["final_token"] == "-0"
    neg_group = _group(curated_run, "canonical_ejson", "-0")
    assert neg_group is not None
    assert {"SPEC-NEG0-DBL", "SPEC-NEG0-DEC"} <= set(neg_group["occurrence_ids"])


def test_null_explicit_missing_and_receipt_states(curated_run: dict[str, Any]) -> None:
    null_row = _row(curated_run, "SPEC-NULL")
    missing_row = _row(curated_run, "SPEC-MISSING")
    assert null_row["original_kind"] == "bson_null"
    assert null_row["evidence_status"] == "explicit_null"
    assert null_row["original_decision"] == "hold_explicit_null"
    assert null_row["plain"]["decision"] == "hold_explicit_null"
    assert missing_row["original_kind"] == "not_reported"
    assert missing_row["evidence_status"] == "not_reported"
    assert missing_row["canonical"]["decision"] == "hold_not_reported"

    for receipt_id in (
        "SPEC-RECEIPT-OK",
        "SPEC-RECEIPT-BND",
        "SPEC-RECEIPT-NONUM",
        "SPEC-RECEIPT-NEG0",
    ):
        receipt = _row(curated_run, receipt_id)
        assert receipt["original_kind"] == "display_receipt"
        assert receipt["evidence_status"] == "display_receipt_only"
        assert receipt["evidence_verified"] is False
        assert receipt["receipt_text"]
        assert receipt["plain"]["decision"] == "hold_unverified_receipt"
        assert receipt["canonical"]["decision"] == "hold_unverified_receipt"

    assert _row(curated_run, "SPEC-RECEIPT-NONUM")["receipt_claimed_token"] is None
    assert _row(curated_run, "SPEC-RECEIPT-BND")["receipt_claimed_token"] == (
        "99.99999999999999999999999999"
    )
    assert _row(curated_run, "SPEC-RECEIPT-OK")["receipt_claimed_token"] == "98.60"


def test_receipt_with_same_display_value_stays_separate(curated_run: dict[str, Any]) -> None:
    receipt = _row(curated_run, "SPEC-RECEIPT-BND")
    assert receipt["plain"]["endpoint_numeric_key"].startswith("display_claim:")
    assert receipt["canonical"]["endpoint_numeric_key"].startswith("display_claim:")
    boundary_group = _group(curated_run, "plain_json", "100")
    assert "SPEC-RECEIPT-BND" not in boundary_group["occurrence_ids"]
    # Any collision group that does contain the receipt must stay inside the
    # display-claim namespace and never merge it with a BSON numeric endpoint.
    receipt_groups = [
        group
        for group in curated_run["collisions"]["groups"]
        if "SPEC-RECEIPT-BND" in group["occurrence_ids"]
    ]
    for group in receipt_groups:
        assert group["endpoint_numeric_key"].startswith("display_claim:")
        assert all(member["original_kind"] == "display_receipt" for member in group["members"])


def test_every_row_carries_full_stage_chain_and_provable_range(curated_run: dict[str, Any]) -> None:
    for occurrence_id, row in curated_run["index"].items():
        for path_key in ("plain", "canonical"):
            result = row[path_key]
            assert len(result["stages"]) >= 5, (occurrence_id, path_key)
            assert all(
                {"stage", "carrier", "token", "lineage_kind", "loss"} <= set(stage)
                for stage in result["stages"]
            )
            assert "first_loss_stage" in result
            if row["evidence_status"] == "numeric_bson":
                assert result["provable_low"] is not None
                assert result["provable_high"] is not None
                assert Decimal(result["provable_low"]) <= Decimal(result["provable_high"])


def test_endpoint_only_regression_misses_what_lineage_audit_finds(
    curated_run: dict[str, Any],
) -> None:
    naive = naive_endpoint_groups(curated_run["index"], "plain_json")
    naive_100 = [group for group in naive if group["endpoint_numeric_key"] == "100"]
    assert naive_100, "an endpoint-only check still sees the equal endpoints"
    assert {"SPEC-BND-LOW", "SPEC-BND-HIGH"} <= set(naive_100[0]["occurrence_ids"])
    assert set(naive_100[0]) == {"endpoint_numeric_key", "occurrence_ids"}
    dangerous = _group(curated_run, "plain_json", "100")
    assert dangerous["danger"]
    assert "eligibility_flip" in dangerous["tags"]


def test_cli_demo_runs_and_two_runs_compare_identical(tmp_path: Path) -> None:
    first = tmp_path / "demo-a"
    second = tmp_path / "demo-b"
    assert cli_main(["demo", "--out", str(first)]) == 0
    assert cli_main(["demo", "--out", str(second)]) == 0
    comparison = compare_runs(first / "results", second / "results")
    assert comparison["identical"], comparison
    report = (first / "results" / "report.md").read_text(encoding="utf-8")
    assert "SPEC-BND-HIGH" in report and "第一次丢失环节" in report


def test_cli_memory_probe_smoke_small_scale(tmp_path: Path) -> None:
    workdir = tmp_path / "mem-smoke"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "measurement_handoff.cli",
            "memory-probe",
            "--total",
            "2000",
            "--workdir",
            str(workdir),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**__import__("os").environ, "PYTHONPATH": str(REPO_ROOT)},
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["total"] == 2000
    assert payload["within_budget"] is True
    assert payload["tracemalloc_peak_mib"] < 64


def test_acceptance_battery_all_requirements(tmp_path: Path) -> None:
    """Full gate: curated incidents + 100k shard/order invariance + memory."""
    results = run_checks(tmp_path / "acceptance", include_scale=True)
    failures = [result for result in results if not result.ok]
    assert not failures, "\n\n".join(
        f"FAILED {result.name}:\n{result.detail}" for result in failures
    )
    scale_memory = next(
        result for result in results if result.name == "scale.streaming_memory_under_64mib"
    )
    assert "MiB < 64 MiB" in scale_memory.detail
