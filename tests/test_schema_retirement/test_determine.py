"""End-to-end tests over the generated drill archive.

These tests assert the deliverables the handover depends on:

* at least 20 consumers and 1,000 sealed local volumes;
* old volumes whose epochs fall outside signed coverage are still cold-read;
* a late cancellation removes exactly its range;
* a damaged cold volume blocks only its own epoch;
* a hidden replay dependency withdraws the referring consumer's epoch;
* an incremental run after one appended receipt reads under 10% of all
  archive bytes and reaches the same verdicts as a full run;
* a process killed mid-run resumes to the same verdicts.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from schema_retirement import scenario
from schema_retirement.determine import determine
from schema_retirement.scenario import generate


@pytest.fixture(scope="module")
def archive(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("full") / "archive"
    generate(root)
    return root


@pytest.fixture()
def writable_archive(tmp_path) -> Path:
    """A fresh archive for tests that append receipts or remove files."""

    root = tmp_path / "archive"
    generate(root)
    return root


def _consumer(report: dict, name: str) -> dict:
    return next(row for row in report["consumers"] if row["consumer"] == name)


def test_archive_scale_and_consumer_count(archive: Path):
    catalog = json.loads((archive / "catalog.json").read_text())
    assert len(catalog["consumers"]) >= 20
    assert len(catalog["volumes"]) >= 1000
    assert sum(1 for v in catalog["volumes"] if v["lane"] == "cold") >= 500


def test_full_run_cold_reads_every_old_volume_including_uncovered_epochs(archive: Path):
    report = determine(archive, checkpoint=archive / "checkpoints" / "full.jsonl",
                       refresh=True)
    catalog = json.loads((archive / "catalog.json").read_text())
    cold_total = sum(1 for v in catalog["volumes"] if v["lane"] == "cold")
    assert report["summary"]["cold_volumes"] == cold_total
    # 24 consumers x 30 cold volumes; every one must have been cold-read,
    # including the 258 whose epochs sit outside a partial receipt.
    cold = [row for row in report["volumes"] if row["lane"] == "cold"]
    # All but the two deliberately truncated volumes parse end to end.
    assert sum(1 for row in cold if row["cold_read"]) == cold_total - 2
    assert report["summary"]["cold_verified"] == cold_total - 2
    assert report["summary"]["cold_blocked"] == 2


def test_late_cancellation_removes_only_its_range(archive: Path):
    report = determine(archive, checkpoint=archive / "checkpoints" / "late.jsonl",
                       refresh=True)
    row = _consumer(report, "C011")
    assert row["approved_ranges"] == [{"from": "2025-01-01", "until": "2025-06-30"}]
    assert row["revoked_segments"] == [{"from": "2025-05-01", "until": "2025-05-31"}]
    assert row["retirable_scope"] == [
        {"from": "2025-01-01", "until": "2025-04-30"},
        {"from": "2025-06-01", "until": "2025-06-30"},
    ]
    assert row["verdict"] == "partial"


def test_partial_receipt_exposes_uncovered_tail_as_insufficient(archive: Path):
    report = determine(archive, checkpoint=archive / "checkpoints" / "gap.jsonl",
                       refresh=True)
    row = _consumer(report, "C007")
    assert row["retirable_scope"] == [{"from": "2025-01-01", "until": "2025-03-15"}]
    assert row["never_approved"] == [{"from": "2025-03-16", "until": "2025-06-30"}]
    assert row["verdict"] == "insufficient"


def test_truncated_cold_volume_blocks_exactly_its_epoch(archive: Path):
    report = determine(archive, checkpoint=archive / "checkpoints" / "corrupt.jsonl",
                       refresh=True)
    row = _consumer(report, "C023")
    assert row["blocked_segments"][0]["volume"] == "c023-cold-0024"
    assert row["blocked_segments"][0]["reason"] == "stored bytes do not match catalog seal"
    assert row["verdict"] == "partial"
    assert row["retirable_scope"] == [
        {"from": "2025-01-01", "until": "2025-05-24"},
        {"from": "2025-05-26", "until": "2025-06-30"},
    ]


def test_reapproval_after_cancellation_restores_the_range(archive: Path, tmp_path):
    report = determine(archive, checkpoint=tmp_path / "recovered.jsonl", refresh=True)
    row = _consumer(report, "C025")
    assert row["revocation_history"] == [{"from": "2025-05-01", "until": "2025-05-31"}]
    assert row["revoked_segments"] == []
    assert row["retirable_scope"] == [{"from": "2025-01-01", "until": "2025-06-30"}]
    assert row["verdict"] == "retire"


def test_hidden_replay_dependency_withdraws_the_referring_epoch(archive: Path):
    report = determine(archive, checkpoint=archive / "checkpoints" / "hidden.jsonl",
                       refresh=True)
    row = _consumer(report, "C019")
    assert row["blocked_segments"] == [
        {
            "volume": "c019-cold-0018",
            "epoch": "2025-04-19",
            "reason": "hidden replay dependency 'c019-cold-0018-hidden' is not cataloged",
            "kind": "hidden-dependency",
        }
    ]
    assert interest_gap(row) is True


def interest_gap(row: dict) -> bool:
    spans = [(s["from"], s["until"]) for s in row["retirable_scope"]]
    return spans == [
        ("2025-01-01", "2025-04-18"),
        ("2025-04-20", "2025-06-30"),
    ]


def test_incremental_run_after_one_receipt_reads_under_a_tenth(
    writable_archive: Path, tmp_path
):
    archive = writable_archive
    checkpoint = tmp_path / "ck.jsonl"
    full = determine(archive, checkpoint=checkpoint, refresh=True)
    baseline = full["summary"]["bytes_read"]

    def append_receipt():
        from datetime import datetime, timezone

        from cloudevents.core.formats.json import JSONFormat
        from cloudevents.core.v1.event import CloudEvent

        fmt = JSONFormat()
        attrs = {
            "specversion": "1.0",
            "id": "rc-c001-extra",
            "source": "urn:governance:coverage",
            "type": "com.example.coverage.approve",
            "time": datetime(2025, 7, 1, tzinfo=timezone.utc),
            "subject": "C001",
            "dataschema": "https://current.example/schemas/c001/orders.v2.json",
            "consumer": "C001",
            "site": "*",
        }
        data = {
            "kind": "approve",
            "range_start": "2025-01-01",
            "range_end": "2025-06-30",
            "recorded_at": "2025-06-30T00:00:00Z",
            "schema_version": "1.0",
        }
        with (archive / "receipts.jsonl").open("ab") as handle:
            handle.write(fmt.write(CloudEvent(attrs, data)) + b"\n")
        with (archive / "receipt-provenance.jsonl").open("a") as handle:
            handle.write(
                json.dumps(
                    {
                        "receipt_id": "rc-c001-extra",
                        "signer": "urn:governance:coverage",
                        "signature": "sig",
                        "signed_at": "2025-06-29T00:00:00Z",
                        "observed_at": "2025-06-30T00:00:00Z",
                        "source_system": "receipt-ledger",
                        "schema_version": "1.0",
                    }
                )
                + "\n"
            )

    append_receipt()
    incremental = determine(archive, checkpoint=checkpoint)
    catalog = json.loads((archive / "catalog.json").read_text())
    assert incremental["summary"]["reused_volumes"] == len(catalog["volumes"])
    assert incremental["summary"]["bytes_read"] < baseline / 10
    assert incremental["consumers"] == full["consumers"]


def test_killed_process_resumes_to_same_verdicts(archive: Path, tmp_path, repo_root):
    checkpoint = tmp_path / "kill.jsonl"
    out = tmp_path / "kill.json"
    cmd = [
        sys.executable,
        "-m",
        "schema_retirement",
        "determine",
        "--root",
        str(archive),
        "--out",
        str(out),
        "--checkpoint",
        str(checkpoint),
        "--refresh",
    ]
    proc = subprocess.Popen(cmd, cwd=repo_root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 0.4
    while time.time() < deadline and proc.poll() is None:
        time.sleep(0.02)
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    lines_before = sum(1 for _ in checkpoint.open()) if checkpoint.exists() else 0
    assert lines_before > 0

    resume_cmd = [arg for arg in cmd if arg != "--refresh"]
    result = subprocess.run(resume_cmd, cwd=repo_root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    resumed = json.loads(out.read_text())
    reference = determine(archive, checkpoint=tmp_path / "reference.jsonl", refresh=True)
    assert resumed["consumers"] == reference["consumers"]
    assert resumed["summary"]["bytes_read"] < reference["summary"]["bytes_read"]


def test_migrated_export_view_does_not_rewrite_stored_old_schema(archive: Path, tmp_path):
    report = determine(archive, checkpoint=tmp_path / "migrated.jsonl", refresh=True)
    row = _consumer(report, "C015")
    assert row["verdict"] == "retire"
    exported = [
        volume for volume in report["volumes"]
        if volume["name"].startswith("c015-cold-") and volume["dependencies"] == []
    ]
    assert exported
    for volume in report["volumes"]:
        if volume["name"].startswith("c015-cold-") and volume["cold_read"]:
            assert volume["schemas"] == [
                "https://legacy.example/schemas/c015/orders.v1.json"
            ]


def test_generated_archive_is_byte_reproducible(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    generate(first)
    generate(second)
    for name in ("catalog.json", "receipts.jsonl"):
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_missing_hidden_dependency_still_withdraws_the_referring_epoch(
    writable_archive: Path, tmp_path: Path
):
    """The permission follows evidence, not the presence of the hidden file."""

    archive = writable_archive
    hidden = archive / "volumes" / "c019-cold-0018-hidden.jsonl.gz"
    assert hidden.exists()
    hidden.unlink()
    report = determine(archive, checkpoint=tmp_path / "missing-hidden.jsonl", refresh=True)
    row = _consumer(report, "C019")
    assert any(
        block["kind"] == "hidden-dependency" and block["epoch"] == "2025-04-19"
        for block in row["blocked_segments"]
    )
    assert interest_gap(row) is True
