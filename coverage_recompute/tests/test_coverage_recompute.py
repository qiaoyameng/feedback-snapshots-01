"""coverage_recompute 的端到端与不变性测试。

运行（仓库根目录）::

    .venv/bin/python -m pytest coverage_recompute/tests -q
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coverage_recompute.cli import main as cli_main  # noqa: E402
from coverage_recompute.dataio import load_dataset  # noqa: E402
from coverage_recompute.engine import (  # noqa: E402
    DEFAULT_MATRIX_CONFIGS,
    DEFAULT_PRIMARY_CONFIG,
    DRILL_APPROVAL_ID,
    DRILL_DAY,
    DRILL_MEMBER_ID,
    DRILL_ONLY_SERVICE_ID,
    BOUNDARY_DAY,
    build_comparison,
    compute_report_serial,
    evaluate_drill,
    run_matrix,
    run_report,
)

JULY_ID = "2025-07-ISSUED"
AUGUST_ID = "2025-08-CORRECTED"


@pytest.fixture(scope="module")
def dataset():
    return load_dataset()


@pytest.fixture(scope="module")
def versions(dataset):
    return {version["version_id"]: version for version in dataset["versions"]}


@pytest.fixture(scope="module")
def serial_reports(dataset, versions):
    return {
        JULY_ID: compute_report_serial(dataset, versions[JULY_ID]),
        AUGUST_ID: compute_report_serial(dataset, versions[AUGUST_ID]),
    }


def _day(report, day):
    return next(row for row in report.daily if row["stat_date"] == day)


def _member(report, day, member_id):
    return next(
        (
            row
            for row in report.member_cells
            if row["stat_date"] == day and row["member_id"] == member_id
        ),
        None,
    )


def test_dataset_contains_drill_facts(dataset):
    regs = dataset["registrations"]
    pair = [
        row
        for row in regs
        if row["member_id"] == DRILL_MEMBER_ID and row["stat_date"] == DRILL_DAY
    ]
    assert {row["station_id"] for row in pair} == {"ST-01", "ST-02"}
    assert all(row["archived_at"] < "2025-08-01" for row in pair)
    services = [
        row
        for row in dataset["service_receipts"]
        if row["member_id"] == DRILL_MEMBER_ID and row["service_date"] == DRILL_DAY
    ]
    assert [row["service_id"] for row in services] == [DRILL_ONLY_SERVICE_ID]
    approval = dataset["approval_records"][0]
    assert approval["effective_date"] == DRILL_DAY
    assert approval["archived_at"] > "2025-08-01"
    late_reg = next(row for row in regs if row["registration_no"] == "REG-0704-1008-B")
    assert late_reg["archived_at"] == "2025-08-03T10:00:00"


def test_july_version_reproduces_original_drill_cell(serial_reports):
    july = serial_reports[JULY_ID]
    cell = _day(july, DRILL_DAY)
    assert (cell["denominator"], cell["numerator"]) == (4, 3)
    assert cell["coverage_rate"] == 0.75
    member = _member(july, DRILL_DAY, DRILL_MEMBER_ID)
    assert member["eligible"] is True
    assert member["in_denominator"] is True
    assert member["in_numerator"] is True
    assert member["stations"] == ["ST-01", "ST-02"]
    assert [ref["registration_no"] for ref in member["registration_refs"]] == [
        "REG-0703-1001-A",
        "REG-0703-1001-B",
    ]
    assert [ref["service_id"] for ref in member["service_refs"]] == [
        DRILL_ONLY_SERVICE_ID
    ]
    assert member["approval_id"] is None


def test_august_corrected_version_removes_member_from_both(serial_reports):
    august = serial_reports[AUGUST_ID]
    cell = _day(august, DRILL_DAY)
    assert (cell["denominator"], cell["numerator"]) == (3, 2)
    assert cell["coverage_rate"] == pytest.approx(2 / 3, abs=1e-6)
    member = _member(august, DRILL_DAY, DRILL_MEMBER_ID)
    assert member["eligible"] is False
    assert member["in_denominator"] is False
    assert member["in_numerator"] is False
    assert member["approval_id"] == DRILL_APPROVAL_ID
    assert member["decision"] == "revoked_by_approval"
    assert DRILL_MEMBER_ID not in cell["denominator_members"]
    assert DRILL_MEMBER_ID not in cell["numerator_members"]


def test_boundary_day_july2_participates_in_both_versions(serial_reports):
    for report in serial_reports.values():
        member = _member(report, BOUNDARY_DAY, DRILL_MEMBER_ID)
        assert member["in_denominator"] is True
        assert member["in_numerator"] is True
    july_day = _day(serial_reports[JULY_ID], BOUNDARY_DAY)
    august_day = _day(serial_reports[AUGUST_ID], BOUNDARY_DAY)
    assert (july_day["denominator"], july_day["numerator"]) == (3, 2)
    assert (august_day["denominator"], august_day["numerator"]) == (3, 2)
    august_boundary = _member(
        serial_reports[AUGUST_ID], BOUNDARY_DAY, DRILL_MEMBER_ID
    )
    assert august_boundary["approval_id"] is None


def test_cutoff_filters_late_registration_and_void_rows(serial_reports):
    july = serial_reports[JULY_ID]
    august = serial_reports[AUGUST_ID]
    assert _member(july, "2025-07-04", "M-1008") is None
    late = _member(august, "2025-07-04", "M-1008")
    assert late["in_denominator"] is True
    assert late["in_numerator"] is False
    # 作废登记 M-1010 在 7月5日 不构成样本
    assert _member(july, "2025-07-05", "M-1010") is None
    assert _member(august, "2025-07-05", "M-1010") is None


def test_dual_station_duplicate_counts_one_person(serial_reports):
    for report in serial_reports.values():
        member = _member(report, "2025-07-01", "M-1002")
        assert member["registration_count"] == 2
        assert member["stations"] == ["ST-01", "ST-02"]
        assert member["in_numerator"] is True
        day = _day(report, "2025-07-01")
        assert day["denominator_members"].count("M-1002") == 1


def test_primary_joblib_parallel_matches_serial_and_is_deterministic(
    dataset, versions, serial_reports
):
    for version_id in (JULY_ID, AUGUST_ID):
        config = dict(DEFAULT_PRIMARY_CONFIG)
        first = run_report(dataset, versions[version_id], config)
        second = run_report(dataset, versions[version_id], config)
        assert first.fingerprints() == serial_reports[version_id].fingerprints()
        assert first.fingerprints() == second.fingerprints()
        placement = first.shard_meta["shard_placement"]
        split_nos = [
            row_no
            for shard in placement
            for row_no in shard["registration_nos"]
            if row_no in ("REG-0703-1001-A", "REG-0703-1001-B")
        ]
        assert sorted(split_nos) == ["REG-0703-1001-A", "REG-0703-1001-B"]
        shard_of = {
            row_no: shard["shard_id"]
            for shard in placement
            for row_no in shard["registration_nos"]
        }
        assert shard_of["REG-0703-1001-A"] != shard_of["REG-0703-1001-B"]


def test_invariance_matrix_all_configs_identical(dataset, versions):
    matrix = run_matrix(dataset, dataset["versions"], DEFAULT_MATRIX_CONFIGS)
    assert matrix["all_consistent"] is True
    for version_id, entry in matrix["versions"].items():
        assert entry["all_consistent"] is True
        reference = entry["reference"]["fingerprints"]
        for run in entry["runs"]:
            assert run["fingerprints"] == reference
            assert run["matches_serial_reference"] is True
            assert run["coverage_snapshot"] == entry["reference"]["coverage_snapshot"]
    july = compute_report_serial(dataset, versions[JULY_ID])
    august = compute_report_serial(dataset, versions[AUGUST_ID])
    comparison = build_comparison(july, august)
    checks = evaluate_drill(july, august, comparison, matrix)
    assert all(check["passed"] for check in checks)
    assert len(checks) == 10


def test_comparison_captures_drill_change(serial_reports):
    comparison = build_comparison(
        serial_reports[JULY_ID], serial_reports[AUGUST_ID]
    )
    by_day = {row["stat_date"]: row for row in comparison["daily_comparison"]}
    cell = by_day[DRILL_DAY]
    assert cell["removed_from_denominator"] == [DRILL_MEMBER_ID]
    assert cell["removed_from_numerator"] == [DRILL_MEMBER_ID]
    assert cell["delta_denominator"] == -1
    assert cell["delta_numerator"] == -1
    change_keys = {(row["stat_date"], row["member_id"]): row["change_type"]
                   for row in comparison["member_changes"]}
    assert (DRILL_DAY, DRILL_MEMBER_ID) in change_keys
    assert (BOUNDARY_DAY, DRILL_MEMBER_ID) not in change_keys


def test_cli_end_to_end_writes_artifacts(tmp_path, monkeypatch):
    output_dir = tmp_path / "output"
    exit_code = cli_main(
        ["--output-dir", str(output_dir), "--n-jobs", "2",
         "--skip-invariance-matrix"]
    )
    assert exit_code == 0
    assert (output_dir / "results.json").exists()
    assert (output_dir / "SUMMARY.md").exists()
    assert (output_dir / "drill_checks.json").exists()
    for version_dir in ("july_issued", "august_corrected"):
        assert (output_dir / version_dir / "coverage_by_day.csv").exists()
        assert (output_dir / version_dir / "members_by_day.csv").exists()
        assert (output_dir / version_dir / "source_records.jsonl").exists()
    assert (output_dir / "comparison" / "version_comparison_by_day.csv").exists()
    assert (output_dir / "comparison" / "member_changes_only.csv").exists()

    checks = json.loads((output_dir / "drill_checks.json").read_text(encoding="utf-8"))
    assert checks["all_passed"] is True
    with (output_dir / "july_issued" / "coverage_by_day.csv").open(
        encoding="utf-8", newline=""
    ) as handle:
        rows = {row["stat_date"]: row for row in csv.DictReader(handle)}
    assert rows[DRILL_DAY]["denominator"] == "4"
    assert rows[DRILL_DAY]["numerator"] == "3"
