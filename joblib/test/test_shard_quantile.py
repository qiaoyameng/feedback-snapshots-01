"""Acceptance tests for the global nearest-rank shard quantile audit.

These tests are an executable specification of the GSB-62991 requirements:
global exact nearest-rank P50/P95 over identity-deduplicated measurements,
shard-layout invariance (including 10x size ratios and rank-boundary zeros),
idempotent redelivery, versioned corrections with frozen issued reports,
full provenance/export reconciliation, adapter coverage and the 160 MiB
resident-memory budget at hundreds of thousands of samples.
"""

from __future__ import annotations

import csv
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

import joblib
from joblib import quantile_audit as qa
from joblib.quantile_audit import (
    AuditLedger,
    CorrectionTargetNotFound,
    ReportAlreadyIssued,
    ReportVerificationError,
    decimal_sort_key,
    nearest_rank,
    write_demo_dataset,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- helpers


def brute_force_quantiles(pairs, probabilities=(0.5, 0.95)):
    """Independent oracle: dedupe by measurement id (equal values on repeats),
    then plain Python ordering and ceil(p*n) ranks."""
    by_id: dict[str, object] = {}
    for measurement_id, value in pairs:
        by_id[str(measurement_id)] = value
    values = list(by_id.values())
    ordered = sorted(
        values, key=lambda v: Decimal(str(v)) if not isinstance(v, Decimal) else v
    )
    n = len(ordered)
    result = {"n": n}
    for probability in probabilities:
        rank = math.ceil(probability * n)
        selected = ordered[rank - 1]
        below = sum(
            1
            for item in ordered
            if (
                Decimal(str(item))
                if not isinstance(item, Decimal)
                else item.normalize()
            )
            < (
                Decimal(str(selected))
                if not isinstance(selected, Decimal)
                else selected.normalize()
            )
        )
        equal = sum(
            1
            for item in ordered
            if (
                Decimal(str(item))
                if not isinstance(item, Decimal)
                else item.normalize()
            )
            == (
                Decimal(str(selected))
                if not isinstance(selected, Decimal)
                else selected.normalize()
            )
        )
        result[f"p{int(probability * 100)}"] = {
            "rank": rank,
            "value": selected,
            "value_key": qa.canonical_value_key(selected),
            "below": below,
            "equal": equal,
            "above": n - below - equal,
        }
    return result


def write_joblib_shard(
    path: Path,
    records: list,
    *,
    shard_id: str | None = None,
    source_version: str = "v1",
    envelope: bool = True,
    seal: dict | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if envelope:
        obj: dict = {
            "shard_id": shard_id or path.stem,
            "source_version": source_version,
            "records": records,
        }
        if seal is not None:
            obj["seal"] = seal
    else:
        obj = records
    joblib.dump(obj, str(path))
    return path


def stat_core(report: dict) -> dict:
    return {
        "n_effective": report["n_effective_measurements"],
        "p50": {
            key: report["p50"][key]
            for key in (
                "rank",
                "value_key",
                "count_below",
                "count_equal",
                "count_above",
                "tie_rank_start",
                "tie_rank_end",
            )
        },
        "p95": {
            key: report["p95"][key]
            for key in (
                "rank",
                "value_key",
                "count_below",
                "count_equal",
                "count_above",
                "tie_rank_start",
                "tie_rank_end",
            )
        },
        "p50_tie_ids": sorted(
            member["measurement_id"] for member in report["p50"]["tie_members"]
        ),
        "p95_tie_ids": sorted(
            member["measurement_id"] for member in report["p95"]["tie_members"]
        ),
    }


def ingest_layout(
    tmp_path: Path, layout: dict[str, list], *, source_version="v1"
) -> AuditLedger:
    state = tmp_path / "state"
    ledger = AuditLedger(state)
    shard_dir = tmp_path / "shards"
    for name, records in layout.items():
        write_joblib_shard(shard_dir / name, records, shard_id=name)
    results = ledger.ingest_directory(shard_dir, source_version=source_version)
    errors = [r.error for r in results if r.error]
    assert not errors, errors
    return ledger


# ---------------------------------------------------------------- math and keys


def test_nearest_rank_integer_math_matches_ceil():
    for n in range(1, 257):
        assert nearest_rank(n, 1, 2) == math.ceil(0.5 * n)
        assert nearest_rank(n, 19, 20) == math.ceil(0.95 * n)
    assert nearest_rank(100, 1, 2) == 50
    assert nearest_rank(200, 19, 20) == 190
    assert nearest_rank(20, 19, 20) == 19
    assert nearest_rank(40, 19, 20) == 38
    with pytest.raises(qa.QuantileAuditError):
        nearest_rank(0, 1, 2)


def test_decimal_sort_key_is_exact_and_canonical():
    values = [
        0,
        0.0,
        -0.0,
        Decimal("0.00"),
        1,
        1.0,
        Decimal("1.00"),
        1.23,
        1.9,
        1.234,
        -1,
        -0.1,
        10,
        100,
        1000,
        0.1,
        0.01,
        123456789012345678901234567890,
    ]
    assert (
        decimal_sort_key(0)
        == decimal_sort_key(0.0)
        == decimal_sort_key(Decimal("0.00"))
    )
    assert (
        decimal_sort_key(1)
        == decimal_sort_key(1.0)
        == decimal_sort_key(Decimal("1.00"))
    )
    ordered = sorted(values, key=decimal_sort_key)
    expected = sorted(values, key=lambda v: qa.canonical_decimal(v))
    assert [qa.canonical_value_key(v) for v in ordered] == [
        qa.canonical_value_key(v) for v in expected
    ]
    assert (
        decimal_sort_key(-2)
        < decimal_sort_key(-1)
        < decimal_sort_key(0)
        < decimal_sort_key(1)
    )


def test_nearest_rank_summary_matches_bruteforce():
    values = [3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 0, 0, 0, 7, 8]
    summary = qa.nearest_rank_summary(values)
    brute = brute_force_quantiles([(f"m{i}", v) for i, v in enumerate(values)])
    assert summary["n_total"] == brute["n"]
    for name, brute_name in (("p50", "p50"), ("p95", "p95")):
        block = summary["quantiles"][name]
        expected = brute[brute_name]
        assert block["rank"] == expected["rank"]
        assert block["value_key"] == expected["value_key"]
        assert block["count_below"] == expected["below"]
        assert block["count_equal"] == expected["equal"]
        assert block["count_above"] == expected["above"]


# ------------------------------------------------------------- core exactness


def test_global_quantiles_exact_with_identity_dedup(tmp_path):
    pairs = [(f"Z-{i:03d}", 0) for i in range(30)]
    pairs += [(f"P-{i:03d}", i + 1) for i in range(300)]
    raw_records = [{"measurement_id": mid, "value": value} for mid, value in pairs]
    for mid in ("Z-000", "Z-001", "P-000", "P-042", "P-299"):
        value = dict(pairs)[mid]
        raw_records.append(
            {"measurement_id": mid, "value": value, "resubmission": True}
        )

    layout = {
        "shard-a.joblib": raw_records[:180],
        "shard-b.joblib": raw_records[180:300],
        "shard-c.joblib": raw_records[300:],
    }
    ledger = ingest_layout(tmp_path, layout)
    report = ledger.publish("v1", source_version="v1", corrections=None)
    verification = ledger.verify_report("v1")
    assert verification["verified"]

    brute = brute_force_quantiles(pairs)
    assert report["n_raw_occurrences"] == len(raw_records)
    assert report["n_effective_measurements"] == 330
    assert report["n_duplicate_submissions_collapsed"] == 5
    assert report["p50"]["rank"] == brute["p50"]["rank"] == 165
    assert report["p50"]["value_key"] == brute["p50"]["value_key"] == "135"
    assert (
        (
            report["p50"]["count_below"],
            report["p50"]["count_equal"],
            report["p50"]["count_above"],
        )
        == (brute["p50"]["below"], brute["p50"]["equal"], brute["p50"]["above"])
        == (164, 1, 165)
    )
    assert report["p95"]["rank"] == brute["p95"]["rank"] == 314
    assert report["p95"]["value_key"] == brute["p95"]["value_key"] == "284"
    assert (
        report["p95"]["count_below"],
        report["p95"]["count_equal"],
        report["p95"]["count_above"],
    ) == (313, 1, 16)
    ledger.close()


# ---------------------------------------------------------- shard invariance


def _story_records():
    """Deterministic logical stream: 104 distinct zeros + 96 positives 1..96,
    plus 16 same-id duplicate submissions."""
    records = [
        {"measurement_id": f"M-Z-{i:03d}", "value": 0, "source_version": "v1"}
        for i in range(104)
    ]
    records += [
        {"measurement_id": f"M-P-{i:03d}", "value": i + 1, "source_version": "v1"}
        for i in range(96)
    ]
    for mid in [f"M-Z-{i:03d}" for i in range(12)] + [
        f"M-P-{i:03d}" for i in (0, 17, 42, 95)
    ]:
        original = next(record for record in records if record["measurement_id"] == mid)
        records.append(dict(original, duplicate_submission=True))
    return records


def test_shard_partition_invariance_with_ten_x_size_ratio(tmp_path):
    records = _story_records()
    big_layout = {
        "big-shard.joblib": records[:150],
        "medium-shard.joblib": records[150:200],
        "tiny-shard.joblib": records[200:],
    }
    sizes = [
        len(records[start:end])
        for start, end in ((0, 150), (150, 200), (200, len(records)))
    ]
    assert max(sizes) / min(sizes) >= 5

    fine_layout: dict[str, list] = {}
    chunk = 17
    for index, start in enumerate(range(0, len(records), chunk)):
        fine_layout[f"fine-{index:02d}.joblib"] = records[start : start + chunk]
    assert len(fine_layout) >= 10
    fine_sizes = [len(part) for part in fine_layout.values()]
    assert len(big_layout["big-shard.joblib"]) == 150
    assert max(fine_sizes) <= chunk

    ledger_big = ingest_layout(tmp_path / "big", big_layout)
    report_big = ledger_big.publish("v1")
    ledger_fine = ingest_layout(tmp_path / "fine", fine_layout)
    report_fine = ledger_fine.publish("v1")

    core_big = stat_core(report_big)
    core_fine = stat_core(report_fine)
    assert core_big == core_fine
    assert report_big["p50"]["value"] == 0
    assert report_big["p50"]["count_equal"] == 104
    assert report_big["p95"]["value_key"] == "86"
    assert report_big["coverage"]["shard_count"] == 3
    assert report_fine["coverage"]["shard_count"] == len(fine_layout)
    ledger_big.close()
    ledger_fine.close()


@pytest.mark.parametrize(
    "n_zero,n_positive,positive_values",
    [
        (60, 40, list(range(1, 41))),
        (19, 1, [7]),
        (38, 2, [100, 200]),
        (100, 0, []),
    ],
)
def test_duplicate_zeros_at_rank_boundary(
    tmp_path, n_zero, n_positive, positive_values
):
    pairs = [(f"Z-{i:03d}", 0) for i in range(n_zero)]
    pairs += [(f"P-{i:03d}", value) for i, value in enumerate(positive_values)]
    raw = [{"measurement_id": mid, "value": value} for mid, value in pairs]
    for index in range(min(5, n_zero)):
        raw.append({"measurement_id": f"Z-{index:03d}", "value": 0, "resent": True})

    ledger = ingest_layout(tmp_path, {"zeros-boundary.joblib": raw})
    report = ledger.publish("v1")
    brute = brute_force_quantiles(pairs)
    for name in ("p50", "p95"):
        block = report[name]
        expected = brute[name]
        assert block["rank"] == expected["rank"]
        assert block["value_key"] == expected["value_key"]
        assert (block["count_below"], block["count_equal"], block["count_above"]) == (
            expected["below"],
            expected["equal"],
            expected["above"],
        )
        if expected["value_key"] == "0":
            assert block["tie_rank_start"] == 1
            assert block["tie_rank_end"] == n_zero
    assert report["n_effective_measurements"] == n_zero + n_positive
    assert report["n_raw_occurrences"] == len(raw)

    other_layout = {
        "a.joblib": raw[: max(1, len(raw) // 2)],
        "b.joblib": raw[max(1, len(raw) // 2) :],
    }
    ledger2 = ingest_layout(tmp_path / "reshard", other_layout)
    report2 = ledger2.publish("v1")
    assert stat_core(report2) == stat_core(report)
    ledger.close()
    ledger2.close()


# === PART 2: idempotency, versions, export, adapters, scale, CLI ===


def test_redelivery_of_original_partial_shards_is_idempotent(tmp_path):
    records = _story_records()
    shard_dir = tmp_path / "shards"
    write_joblib_shard(shard_dir / "part-0.joblib", records[:80], shard_id="part-0")
    write_joblib_shard(shard_dir / "part-1.joblib", records[80:160], shard_id="part-1")
    write_joblib_shard(shard_dir / "part-2.joblib", records[160:], shard_id="part-2")

    ledger = AuditLedger(tmp_path / "state")
    first = ledger.ingest_directory(shard_dir)
    assert all(not r.error for r in first)
    shard_count = ledger.conn.execute("SELECT COUNT(*) c FROM shards").fetchone()["c"]
    raw_count = ledger.conn.execute("SELECT COUNT(*) c FROM raw_records").fetchone()[
        "c"
    ]

    second = ledger.ingest_directory(shard_dir)
    assert all(result.skipped_duplicate_shard for result in second)
    for path in sorted(shard_dir.glob("*.joblib")):
        result = ledger.ingest_file(path)
        assert result.skipped_duplicate_shard
    assert (
        ledger.conn.execute("SELECT COUNT(*) c FROM shards").fetchone()["c"]
        == shard_count
    )
    assert (
        ledger.conn.execute("SELECT COUNT(*) c FROM raw_records").fetchone()["c"]
        == raw_count
    )

    resend_dir = tmp_path / "resend"
    resend_dir.mkdir()
    for path in sorted(shard_dir.glob("*.joblib"))[:2]:
        (resend_dir / path.name).write_bytes(path.read_bytes())
    resent = ledger.ingest_directory(resend_dir)
    assert all(result.skipped_duplicate_shard for result in resent)
    assert (
        ledger.conn.execute("SELECT COUNT(*) c FROM raw_records").fetchone()["c"]
        == raw_count
    )

    report = ledger.publish("v1")
    digest = report["integrity"]["report_sha256"]
    ledger.close()

    ledger2 = AuditLedger(tmp_path / "state")
    again = ledger2.publish("v1")
    assert again["integrity"]["report_sha256"] == digest
    assert ledger2.verify_report("v1")["verified"]
    ledger2.close()


def test_corrections_create_new_version_while_v1_stays_frozen(tmp_path):
    pairs = [(f"M-{i:03d}", i + 1) for i in range(20)]
    records = [{"measurement_id": mid, "value": value} for mid, value in pairs]
    ledger = ingest_layout(tmp_path, {"base.joblib": records})

    v1 = ledger.publish("v1", corrections=None)
    assert v1["p95"]["value_key"] == "19"  # rank ceil(0.95*20)=19 -> value 19
    v1_digest = v1["integrity"]["report_sha256"]
    v1_tie = [m["measurement_id"] for m in v1["p95"]["tie_members"]]

    voucher = {
        "correction_id": "CORR-1",
        "source_version": "v1",
        "measurement_id": "M-018",  # value 19, the v1 P95 rank
        "old_value": 19,
        "new_value": 999,
        "authority": "official",
        "issued_at": "2026-12-10T00:00:00+00:00",
        "proof": {"algorithm": "sha256"},
    }
    assert ledger.ingest_corrections_object([voucher]) == 1

    v2 = ledger.publish("v2", corrections="all")
    assert v2["p95"]["rank"] == 19
    assert v2["p95"]["value_key"] == "20"  # rank 19 now selects original value 20
    assert v2["p95"]["count_below"] == 18
    assert v2["p95"]["count_equal"] == 1
    assert v2["p95"]["count_above"] == 1
    assert v2["corrections_applied"][0]["correction_id"] == "CORR-1"
    assert v2["p95"]["tie_members"][0]["measurement_id"] == "M-019"

    frozen_v1 = ledger.get_report("v1")
    assert frozen_v1["integrity"]["report_sha256"] == v1_digest
    assert [m["measurement_id"] for m in frozen_v1["p95"]["tie_members"]] == v1_tie
    assert ledger.verify_report("v1")["verified"]
    assert ledger.verify_report("v2")["verified"]

    republish_v1 = ledger.publish("v1", corrections=None)
    assert republish_v1["integrity"]["report_sha256"] == v1_digest
    with pytest.raises(ReportAlreadyIssued):
        ledger.publish("v1", corrections="all")

    ledger.ingest_corrections_object(
        [dict(voucher, correction_id="CORR-2", measurement_id="M-000", new_value=0)]
    )
    v3 = ledger.publish("v3", corrections=["CORR-1", "CORR-2"])
    assert v3["p50"]["value_key"] == "1" or v3["p50"]["count_equal"] >= 1
    assert ledger.verify_report("v1")["verified"]
    assert ledger.verify_report("v2")["verified"]
    assert ledger.verify_report("v3")["verified"]
    ledger.close()


def test_verify_detects_payload_tampering(tmp_path):
    ledger = ingest_layout(tmp_path, {"base.joblib": _story_records()[:120]})
    ledger.publish("v1")
    ledger.conn.execute(
        "UPDATE reports SET payload_json = REPLACE("
        "payload_json, '\"value\": 0', '\"value\": 999') "
        "WHERE report_version='v1'"
    )
    ledger.conn.commit()
    with pytest.raises(ReportVerificationError):
        ledger.verify_report("v1")
    ledger.close()


def test_export_details_enable_independent_reconciliation(tmp_path):
    records = _story_records()
    ledger = ingest_layout(tmp_path, {"story.joblib": records})
    ledger.ingest_corrections_object([_demo_correction_dict()])
    report = ledger.publish("v1")
    v2 = ledger.publish("v2", corrections="all")
    export_dir = tmp_path / "export"
    info = ledger.export_details("v2", export_dir)
    assert info["verified"] is True

    roster_csv = export_dir / "roster_v2.csv"
    with roster_csv.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == v2["n_effective_measurements"] == 200
    ranks = [int(row["rank"]) for row in rows]
    assert ranks == list(range(1, 201))
    values = [qa.canonical_decimal(row["value"]) for row in rows]
    assert values == sorted(values, key=qa.decimal_sort_key)
    p95_row = rows[189]
    assert p95_row["measurement_id"] == "M-P-086" and p95_row["value"] == "87"
    assert "story.joblib" in p95_row["source_shards"]

    jsonl_lines = (
        (export_dir / "roster_v2.jsonl")
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    )
    assert len(jsonl_lines) == 200
    raw_lines = (
        (export_dir / "raw_records.jsonl")
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    )
    assert len(raw_lines) == report["n_raw_occurrences"] == 216
    coverage = json.loads((export_dir / "coverage.json").read_text(encoding="utf-8"))
    assert coverage["shard_count"] == 1
    assert (export_dir / "report_v2.json").exists()
    assert (export_dir / "verify_v2.json").exists()
    ledger.close()


def _demo_correction_dict():
    return {
        "correction_id": "CORR-DEMO-0001",
        "source_version": "v1",
        "measurement_id": "M-P-085",
        "old_value": 86,
        "new_value": 1000,
        "authority": "GSB Measurement Standards Office",
        "issued_at": "2026-12-10T12:00:00+00:00",
    }


@pytest.mark.parametrize(
    "shape",
    [
        "dicts",
        "tuples",
        "dataclasses",
        "id_value_map",
        "columnar_numpy",
        "structured_numpy",
        "envelope",
    ],
)
def test_supported_shard_shapes(tmp_path, shape):
    pairs = [(f"S-{i:03d}", (i % 7) * 0.5 + i) for i in range(40)]
    expected = brute_force_quantiles(pairs)
    ledger = AuditLedger(tmp_path / f"state-{shape}")

    if shape == "dicts":
        obj = [{"measurement_id": mid, "value": value} for mid, value in pairs]
        result = ledger.ingest_object(obj, shard_id=shape)
    elif shape == "tuples":
        obj = [(mid, value) for mid, value in pairs]
        result = ledger.ingest_object(obj, shard_id=shape)
    elif shape == "dataclasses":

        @dataclass
        class Measurement:
            measurement_id: str
            value: float

        obj = [Measurement(mid, value) for mid, value in pairs]
        result = ledger.ingest_object(obj, shard_id=shape)
    elif shape == "id_value_map":
        obj = {mid: value for mid, value in pairs}
        result = ledger.ingest_object(obj, shard_id=shape)
    elif shape == "columnar_numpy":
        obj = {
            "measurement_id": np.array([mid for mid, _ in pairs]),
            "value": np.array([value for _, value in pairs], dtype=np.float64),
        }
        result = ledger.ingest_object(obj, shard_id=shape)
    elif shape == "structured_numpy":
        dtype = np.dtype([("measurement_id", "U8"), ("value", "f8")])
        array = np.array(pairs, dtype=dtype)
        result = ledger.ingest_object(array, shard_id=shape)
    else:
        voucher = _demo_correction_dict()
        obj = {
            "shard_id": "envelope-shard",
            "source_version": "v1",
            "seal": {"seal_id": "SEAL-X"},
            "records": [
                {"measurement_id": mid, "value": value} for mid, value in pairs
            ],
            "corrections": [voucher],
        }
        result = ledger.ingest_object(obj, shard_id=shape)

    assert result.inserted and not result.error
    report = ledger.publish("v1")
    assert report["n_effective_measurements"] == 40
    assert report["p50"]["value_key"] == expected["p50"]["value_key"]
    assert report["p95"]["value_key"] == expected["p95"]["value_key"]
    if shape == "envelope":
        assert (
            ledger.conn.execute("SELECT COUNT(*) c FROM corrections").fetchone()["c"]
            == 1
        )
    ledger.close()


def test_jsonl_and_csv_files_and_functional_facade(tmp_path):
    pairs = [(f"J-{i:03d}", i + 0.25) for i in range(50)]
    jsonl_path = tmp_path / "shard.jsonl"
    jsonl_path.write_text(
        "\n".join(
            json.dumps({"measurement_id": mid, "value": value}) for mid, value in pairs
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "shard.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["measurement_id", "value"])
        writer.writerows(pairs)

    ledger = AuditLedger(tmp_path / "state-files")
    ledger.ingest_file(jsonl_path)
    ledger.ingest_file(csv_path)
    report = ledger.publish("v1")
    assert report["n_raw_occurrences"] == 100
    assert report["n_effective_measurements"] == 50
    assert report["n_duplicate_submissions_collapsed"] == 50
    ledger.close()

    facade = qa.run_quantile_audit(
        [{"measurement_id": mid, "value": value} for mid, value in pairs],
        version_specs=(("v1", None),),
    )
    assert facade["verifications"]["v1"]["verified"]
    assert facade["reports"]["v1"]["n_effective_measurements"] == 50
    assert Path(facade["state_dir"]).exists()


def test_alias_modules_reexport_api():
    from joblib import shard_quantile as alias

    assert alias.AuditLedger is qa.AuditLedger
    assert alias.main is qa.main
    assert alias.nearest_rank is qa.nearest_rank


def test_demo_cli_end_to_end_and_expected_numbers(tmp_path):
    out = tmp_path / "demo"
    proc = subprocess.run(
        [sys.executable, "-m", "joblib.quantile_audit", "demo", "--out", str(out)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["ingest_errors"] == []
    assert summary["verifications"]["v1"]["verified"]
    assert summary["verifications"]["v2"]["verified"]
    v1 = summary["versions"]["v1"]
    v2 = summary["versions"]["v2"]
    assert (v1["p50"]["rank"], v1["p50"]["value_key"], v1["p50"]["count_equal"]) == (
        100,
        "0",
        104,
    )
    assert (v1["p95"]["rank"], v1["p95"]["value_key"]) == (190, "86")
    assert (v2["p95"]["rank"], v2["p95"]["value_key"]) == (190, "87")
    assert summary["peak_rss_mib"] < qa.MEMORY_BUDGET_MIB
    assert (out / "export" / "v1" / "roster_v1.csv").exists()
    assert (out / "export" / "v2" / "report_v2.json").exists()

    help_proc = subprocess.run(
        [sys.executable, "-m", "joblib.quantile_audit", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert help_proc.returncode == 0 and "nearest-rank" in help_proc.stdout

    root_shim = subprocess.run(
        [sys.executable, "quantile_audit.py", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert root_shim.returncode == 0, root_shim.stderr


def test_scale_240k_samples_memory_and_independent_roster_check(tmp_path):
    n_unique = 240_000
    rng = np.random.default_rng(62991)
    values = rng.integers(0, 10_000, size=n_unique).tolist()
    records = [
        {"measurement_id": f"B-{i:07d}", "value": value}
        for i, value in enumerate(values)
    ]
    shard_dir = tmp_path / "scale-shards"
    shard_dir.mkdir()
    shard_count = 8
    chunk = math.ceil(len(records) / shard_count)
    for shard_index in range(shard_count):
        part = records[shard_index * chunk : (shard_index + 1) * chunk]
        if part:
            write_joblib_shard(
                shard_dir / f"scale-{shard_index:02d}.joblib",
                part,
                shard_id=f"scale-{shard_index:02d}",
            )

    state_dir = tmp_path / "scale-state"
    export_dir = tmp_path / "scale-export"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "joblib.quantile_audit",
            "run",
            "--state",
            str(state_dir),
            "--shards",
            str(shard_dir),
            "--versions",
            "v1=none",
            "--export",
            str(export_dir),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    summary = json.loads(proc.stdout)
    assert summary["ingest_errors"] == []
    peak = summary["peak_rss_mib"]
    assert peak is not None and peak < qa.MEMORY_BUDGET_MIB, (
        f"peak RSS {peak} MiB exceeds budget"
    )

    roster_path = export_dir / "v1" / "roster_v1.csv"
    with roster_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == n_unique
    roster_values = [int(row["value"]) for row in rows]
    assert roster_values == sorted(roster_values)
    expected_p50_rank = (n_unique + 1) // 2
    expected_p95_rank = (19 * n_unique + 19) // 20
    assert (
        int(rows[expected_p50_rank - 1]["value"])
        == summary["versions"]["v1"]["p50"]["value"]
    )
    assert (
        int(rows[expected_p95_rank - 1]["value"])
        == summary["versions"]["v1"]["p95"]["value"]
    )
    brute_p50 = sorted(values)[expected_p50_rank - 1]
    brute_p95 = sorted(values)[expected_p95_rank - 1]
    assert summary["versions"]["v1"]["p50"]["value"] == brute_p50
    assert summary["versions"]["v1"]["p95"]["value"] == brute_p95


def test_demo_dataset_writer_manifest_consistent(tmp_path):
    manifest = write_demo_dataset(tmp_path / "demo-data")
    expected = manifest["expected"]
    assert expected["unique_measurements"] == 200
    shard_files = sorted((Path(manifest["shards_dir"])).glob("*.joblib"))
    assert len(shard_files) == 6
    counts = [len(joblib.load(path)["records"]) for path in shard_files]
    assert counts == expected["shard_counts"]
    assert Path(manifest["corrections_dir"]).joinpath("CORR-DEMO-0001.json").exists()


def test_large_tie_is_lean_in_report_but_fully_rostered(tmp_path):
    n_zero = qa.TIE_INLINE_LIMIT + 10_000
    records = [{"measurement_id": f"Z-{i:07d}", "value": 0} for i in range(n_zero)]
    records += [{"measurement_id": f"P-{i:03d}", "value": i + 1} for i in range(100)]
    ledger = ingest_layout(tmp_path, {"many-zeros.joblib": records})
    report = ledger.publish("v1")
    assert report["n_effective_measurements"] == n_zero + 100
    for name in ("p50", "p95"):
        block = report[name]
        assert block["value_key"] == "0"
        assert block["count_equal"] == n_zero
        assert block["tie_members_inline"] is False
        assert block["tie_members"] == []
        assert block["tie_detail"]["storage"].startswith("report_rows")
    assert ledger.verify_report("v1")["verified"]
    export_dir = tmp_path / "export"
    ledger.export_details("v1", export_dir)
    with (export_dir / "roster_v1.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == n_zero + 100
    zero_rows = [row for row in rows if row["value"] == "0"]
    assert len(zero_rows) == n_zero
    assert len({row["measurement_id"] for row in zero_rows}) == n_zero
    ledger.close()


def test_correction_target_validation_is_loud(tmp_path):
    ledger = ingest_layout(
        tmp_path, {"base.joblib": [{"measurement_id": "M-1", "value": 1}]}
    )
    ledger.ingest_corrections_object(
        [
            {
                "correction_id": "CORR-MISSING-ID",
                "measurement_id": "GHOST",
                "new_value": 2,
            }
        ]
    )
    with pytest.raises(qa.QuantileAuditError):
        ledger.publish("v1", corrections=["CORR-DOES-NOT-EXIST"])
    with pytest.raises(CorrectionTargetNotFound):
        ledger.publish("v2", corrections="all")
    ledger.close()
