"""Pytest output regressions for GSB1109-PERSONAL-63101.

These tests exercise the two report exits against real SQLite databases via
``databases`` + ``aiosqlite``.  Async work is driven with ``asyncio.run`` so
the suite needs no pytest-asyncio plugin (matching the locked local venv).

Run only this file::

    .venv/bin/python -m pytest -q -o addopts= tests/test_settlement_reports.py
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from settlement_reports import (  # noqa: E402
    ReceiptRegistry,
    ReceiptStore,
    create_world,
    run_regression,
)
from settlement_reports.runner import (  # noqa: E402
    RunContext,
    check_alias_dual_exit,
    check_batch_recovery,
    check_cross_version_pages,
    check_duplicate_claim,
    check_mutation_probes,
    check_parallel_receipts,
    check_scenario_a,
    check_scenario_b,
    check_scenario_c,
    check_scalar_contract,
    main,
)


def _context(tmp_path: pathlib.Path, *, with_batch: bool = False) -> RunContext:
    world = create_world(tmp_path / "world", with_batch=with_batch)
    return RunContext(
        world=world,
        store=ReceiptStore(world.receipts_dir),
        registry=ReceiptRegistry(),
    )


def test_package_public_api() -> None:
    import settlement_reports

    assert settlement_reports.__version__ == "1.0.0"
    assert callable(settlement_reports.run_regression)
    assert callable(settlement_reports.OldScalarExit)
    assert callable(settlement_reports.NewStructuredExit)
    assert callable(settlement_reports.StatusReceipt)


def test_scalar_exit_preserves_raw_none_and_zero(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_scalar_contract(ctx))
    raw = evidence["raw_scalar_values"]
    assert raw["A_amount_zero"] == "0"
    assert raw["B_amount_null"] == "None"
    assert raw["C_amount_no_row"] == "None"
    assert raw["C_count_zero"] == "0"
    assert raw["C_sum_empty_null"] == "None"
    assert raw["PE_count_zero"] == "0"
    old_da = evidence["old_reports"]["DA"]
    assert old_da["amount_raw"] == 0
    assert old_da["amount_cell"] == "0"


def test_scenario_a_keeps_explicit_zero_and_reopens(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_scenario_a(ctx))
    group = evidence["group"]
    assert group["status"] == "settled_zero"
    assert group["amount_total"] == 0
    assert group["amount_known"] is True
    assert group["total_state"] == "explicit_zero"
    assert evidence["reopened_zero_detail"]["amount"] == 0
    receipt_path = ctx.store.path_for(evidence["receipt_id"])
    assert receipt_path.exists()


def test_scenario_b_keeps_null_detail_as_unknown(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_scenario_b(ctx))
    group = evidence["group"]
    assert group["status"] == "amount_unknown"
    assert group["amount_total"] is None
    assert group["amount_known"] is False
    assert group["received_detail_count"] == 1
    assert evidence["reopened_unknown_detail"] == {
        "detail_id": evidence["reopened_unknown_detail"]["detail_id"],
        "group_id": "B",
        "amount": None,
        "amount_state": "unknown",
        "signed": True,
    }


def test_scenario_c_distinguishes_no_rows_from_count_zero(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_scenario_c(ctx))
    assert evidence["detail_query_rows"] == 0
    assert evidence["aggregate_query_rows"] == 1
    assert evidence["aggregate"] == {
        "detail_count": 0,
        "non_null_amount_count": 0,
        "amount_total": None,
    }
    presence = evidence["row_presence"]
    assert presence["detail_query_returned_rows"] == 0
    assert presence["aggregate_row_returned"] is True
    assert presence["aggregate_count"] == 0
    assert evidence["group"]["status"] == "empty"
    assert evidence["group"]["details"] == []


def test_same_amount_alias_in_concurrent_exits_keeps_zero(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_alias_dual_exit(ctx))
    bundle = evidence["bundle"]
    scalar = bundle["scalar"]
    structured = bundle["structured"]
    assert scalar["amount_raw"] == 0
    assert scalar["amount_cell"] == "0"
    assert [item["amount"] for item in structured["details"]] == [None, 5]
    assert structured["amount_total"] == 5


def test_cross_version_pages_snapshot_then_next_report_shows_seven(
    tmp_path: pathlib.Path,
) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_cross_version_pages(ctx))
    assert evidence["v1"]["groups"]["PG"]["amount_total"] == 6
    assert [d["amount"] for d in evidence["v1"]["groups"]["PG"]["details"]] == [1, 2, 3]
    assert evidence["v2_amounts"] == [1, 2, 3, 7]
    assert evidence["old_scalar_then_current"] == {
        "PE_count": 0,
        "PE_amount_raw": None,
        "PG_signed_count": 4,
        "PG_sum": 13,
    }
    assert evidence["telemetry_v1"]["max_fragment_rows"] <= 2


def test_mutation_probes_catch_three_named_failures(tmp_path: pathlib.Path) -> None:
    ctx = _context(tmp_path)
    evidence = asyncio.run(check_mutation_probes(ctx))
    by_class = {probe["failure_class"]: probe for probe in evidence["probes"]}
    required = {
        "duplicate_reclaim",
        "empty_aggregate_mistaken_for_signed_detail",
        "cross_version_page_supplementation",
    }
    assert required <= set(by_class)
    for failure_class in required:
        assert by_class[failure_class]["caught"] is True, failure_class
    assert by_class["cross_version_page_supplementation"]["observed_amounts"] == [1, 2, 3, 7]


def test_batch_100k_recovery_claims_and_parallel_receipts(
    tmp_path: pathlib.Path,
) -> None:
    ctx = _context(tmp_path, with_batch=True)
    batch_evidence = asyncio.run(check_batch_recovery(ctx))
    telemetry = batch_evidence["telemetry"]
    assert telemetry["combined_rows"] == 100_002
    assert telemetry["coverage_sum"] == 100_002
    assert telemetry["resume_max_fragment_rows"] == 1_000
    assert telemetry["resume_window_rows"]["BW00"] == 0
    assert telemetry["resume_window_rows"]["BW01"] == 0
    assert telemetry["resume_window_rows"]["BW02"] == 9_002
    summaries = batch_evidence["summaries"]
    assert summaries["BW00"]["detail_count"] == 10_000
    assert summaries["BW02"]["detail_count"] == 10_002
    assert summaries["BW_NULL"]["null_amount_count"] == 1
    assert summaries["BW_NULL"]["detail_count"] == 19_999
    assert summaries["BW_ZERO"]["status"] == "settled_zero"
    assert summaries["BW_ZERO"]["amount_total"] == 0
    assert batch_evidence["source_probe"]["status"] == "ok"
    assert batch_evidence["legacy_signoff"] == {"signed_count": 7, "amount_total": 30}

    claim_evidence = asyncio.run(check_duplicate_claim(ctx))
    assert claim_evidence["claim_rows"] == 1
    assert claim_evidence["replay"]["replayed"] is True
    assert claim_evidence["foreign_receipt_rejected"] is True

    parallel_evidence = asyncio.run(check_parallel_receipts(ctx))
    assert parallel_evidence["receipt_a"]["receipt_id"] != parallel_evidence["receipt_b"]["receipt_id"]
    assert parallel_evidence["identical_group_payload"]["status"] == "settled_zero"


def test_full_runner_orchestration_writes_machine_report(tmp_path: pathlib.Path) -> None:
    outcome = asyncio.run(run_regression(tmp_path / "full"))
    assert outcome.passed, [
        f"{r.check_id}: {r.error}" for r in outcome.results if not r.passed
    ]
    assert len(outcome.results) == 10
    result_json = tmp_path / "full" / "artifacts" / "regression_result.json"
    assert result_json.exists()
    payload = json.loads(result_json.read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload["passed_checks"] == 10
    assert outcome.artifact_files["old_scalar"].endswith("old_scalar_output.json")
    assert outcome.artifact_files["structured"].endswith("structured_settlement_output.json")

    old_artifact = json.loads(
        (tmp_path / "full" / "artifacts" / "old_scalar_output.json").read_text(encoding="utf-8")
    )
    assert old_artifact["exit"] == "scalar"
    assert old_artifact["groups"]["A"]["amount_raw"] == 0
    assert old_artifact["groups"]["A"]["amount_cell"] == "0"
    assert old_artifact["groups"]["C"]["amount_raw"] is None
    assert old_artifact["groups"]["C"]["signed_count_raw"] == 0
    assert old_artifact["legacy_confirmation"]["signed_count"] == 7

    structured_artifact = json.loads(
        (tmp_path / "full" / "artifacts" / "structured_settlement_output.json").read_text(
            encoding="utf-8"
        )
    )
    assert structured_artifact["exit"] == "structured"
    assert structured_artifact["groups"]["A"]["status"] == "settled_zero"
    assert structured_artifact["groups"]["A"]["amount_total"] == 0
    assert structured_artifact["groups"]["B"]["status"] == "amount_unknown"
    assert structured_artifact["groups"]["C"]["status"] == "empty"
    assert structured_artifact["groups"]["C"]["detail_query_returned_rows"] == 0
    assert structured_artifact["groups"]["C"]["aggregate_row_returned"] is True
    assert structured_artifact["batch"]["status"] == "complete"
    assert len(structured_artifact["batch"]["window_summaries"]) == 10


def test_cli_emit_only_scalar_entry(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--emit-only", "scalar", "--workdir", str(tmp_path / "emit")])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Emitted scalar exit artifact" in captured.out
    assert "old_scalar_output.json" in captured.out
    assert (tmp_path / "emit" / "artifacts" / "old_scalar_output.json").exists()
