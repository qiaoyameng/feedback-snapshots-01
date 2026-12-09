"""Tests for the scoped shard audit."""

from __future__ import annotations

import json
import os

import pytest

from scope_audit.core import (
    AuditState,
    Ledger,
    VersionBuilder,
    load_release_spec,
    run_audit,
)
from scope_audit.tests import fixtures


def test_three_scopes_stay_separate(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    result = run_audit(input_dir, os.path.join(str(tmp_path), "out"))

    v1, v2 = result["reports"]
    assert v1["report_version"] == "v1"
    assert v2["report_version"] == "v2"
    assert v1["parent_version"] is None
    assert v2["parent_version"] == "v1"

    # Planned samples: A1, A2, B1, B2, B3 -> five distinct identities.
    assert v1["scopes"]["planned"]["total"] == 5
    assert v2["scopes"]["planned"]["total"] == 5

    # Physical measurements: A1, A2, B1, B2, B3 -> five despite seven
    # occurrences.  Re-reporting does not widen the measured scope.
    assert v1["scopes"]["measured"]["total"] == 5
    assert v1["scopes"]["measured"]["raw_occurrences"] == 7
    assert v1["scopes"]["measured"]["duplicates_collapsed"] == 2
    assert v2["scopes"]["measured"]["total"] == 5

    # Plate A rejected, B only confirms sample 2 -> release denominator 1.
    assert v1["scopes"]["release"]["denominator"] == 1
    assert v1["scopes"]["release"]["qualified"] == 1
    assert v1["scopes"]["release"]["ratio"] == "1/1"

    # Later approval of sample 3, not qualified -> 1/2.
    assert v2["scopes"]["release"]["denominator"] == 2
    assert v2["scopes"]["release"]["qualified"] == 1
    assert v2["scopes"]["release"]["ratio"] == "1/2"


def test_rejected_plate_does_not_fill_denominator(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    result = run_audit(input_dir, os.path.join(str(tmp_path), "out"))
    v1 = result["reports"][0]
    rows = [
        row
        for row in v1["rows"]
        if row["group_id"] == "A" and row["measurement_id"] == "M-A1"
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "rejected"
    assert row["eligible"] is False
    assert row["qualified"] is False


def test_every_version_is_readable(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    out = os.path.join(str(tmp_path), "out")
    run_audit(input_dir, out)

    for version in ("v1", "v2"):
        manifest = json.load(open(os.path.join(out, "manifest.json"), encoding="utf-8"))
        assert version in manifest["versions"]
        report = json.load(
            open(
                os.path.join(out, "export", version, f"report_{version}.json"),
                encoding="utf-8",
            )
        )
        roster = [
            json.loads(line)
            for line in open(
                os.path.join(out, "export", version, f"roster_{version}.jsonl"),
                encoding="utf-8",
            )
        ]
        assert roster == report["rows"]
        assert report["integrity"]["report_sha256"]


def test_duplicate_ticket_does_not_grow_scope(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    licenses = load_release_spec(input_dir)
    ledger = Ledger.from_input(input_dir)
    builder = VersionBuilder(ledger, licenses)
    builder.build("v2")

    # Duplicate the approved decision for B/2 under a new ticket id and
    # rebuild: the denominator must not move.
    duplicated = json.loads(json.dumps(licenses[1].raw))
    duplicated["decisions"].append(
        {
            "ticket_id": "T-B2-COPY",
            "group_id": "B",
            "sample_id": "2",
            "measurement_id": "M-B2",
            "status": "approved",
            "qualified": True,
        }
    )
    from scope_audit.core import License, _normalise_decision

    license = License(
        version="v2",
        source_version="v1",
        parent_version="v1",
        issued_at=duplicated.get("issued_at"),
        decisions=tuple(
            _normalise_decision(raw, "v2") for raw in duplicated["decisions"]
        ),
        raw=duplicated,
    )
    copy_builder = VersionBuilder(ledger, [license])
    copy_report = copy_builder.build("v2")
    assert copy_report["scopes"]["release"]["denominator"] == 2
    assert copy_report["scopes"]["release"]["ratio"] == "1/2"


def test_withdrawal_falls_back_to_previous_ticket(tmp_path):
    input_dir = fixtures.case_withdrawal(str(tmp_path))
    result = run_audit(input_dir, os.path.join(str(tmp_path), "out"))
    v1, v2, v3 = result["reports"]
    assert v1["scopes"]["release"]["ratio"] == "1/1"
    assert v2["scopes"]["release"]["ratio"] == "1/1"
    # The withdrawn later ticket falls outside the release denominator; the
    # earlier ticket is what the issued version still records as adopted.
    assert v3["scopes"]["release"]["ratio"] == "0/0"
    rows = [row for row in v3["rows"] if row["sample_id"] == "1"]
    assert len(rows) == 1
    assert rows[0]["status"] == "withdrawn"
    assert rows[0]["adopted_ticket_id"] == "T2"
    assert rows[0]["eligible"] is False


def test_local_license_change_only_recomputes_affected_group(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    licenses = load_release_spec(input_dir)
    ledger = Ledger.from_input(input_dir)
    state = AuditState(os.path.join(str(tmp_path), "state", "audit.sqlite3"))
    try:
        builder = VersionBuilder(ledger, licenses, state=state)
        builder.build("v1")
        state.put_report(builder.build("v1"))
        v2 = builder.build("v2")
        assert builder.effort_by_version["v2"]["computed_groups"] == ["B"]
        assert builder.effort_by_version["v2"]["reused_groups"] == ["A"]
        assert builder.effort_by_version["v2"]["computed_rows"] > 0
        # v1's group A roster has one row (A/1 rejected); it is reused in v2.
        assert builder.effort_by_version["v2"]["reused_rows"] == 1
        assert v2["scopes"]["release"]["ratio"] == "1/2"
    finally:
        state.close()


def test_recompute_with_other_concurrency_keeps_issued_bytes(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    out1 = os.path.join(str(tmp_path), "out1")
    out2 = os.path.join(str(tmp_path), "out2")
    first = run_audit(input_dir, out1, n_jobs=1)
    second = run_audit(input_dir, out2, n_jobs=2)
    assert first["reports"][0]["integrity"] == second["reports"][0]["integrity"]
    assert first["reports"][1]["integrity"] == second["reports"][1]["integrity"]
    assert first["reports"][0]["rows"] == second["reports"][0]["rows"]
    assert first["reports"][1]["rows"] == second["reports"][1]["rows"]


def test_identical_shard_resend_is_ignored(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    shard = os.path.join(input_dir, "shards", "b-1.joblib")
    resend_dir = os.path.join(input_dir, "shards")
    import shutil

    shutil.copy2(shard, os.path.join(resend_dir, "b-1-resend.joblib"))
    result = run_audit(input_dir, os.path.join(str(tmp_path), "out"))
    measured = result["reports"][0]["scopes"]["measured"]
    assert measured["raw_occurrences"] == 7
    assert measured["total"] == 5


def test_issued_version_cannot_be_rewritten(tmp_path):
    input_dir = fixtures.case_two_plates(str(tmp_path))
    out = os.path.join(str(tmp_path), "out")
    run_audit(input_dir, out)
    state = AuditState(os.path.join(out, "state", "audit.sqlite3"))
    try:
        original = state.get_report("v1")
        changed = json.loads(json.dumps(original))
        changed["scopes"]["release"]["denominator"] = 99
        # Tampering does not recompute the digest; storage must still refuse.
        with pytest.raises(Exception, match="Refusing to overwrite"):
            state.put_report(changed)
    finally:
        state.close()


def test_reference_demo_counts(tmp_path):
    """Cross-check against the batch's sample dataset.

    216 raw occurrences collapse to 200 physical measurements because 16
    submissions repeat a measurement already received.
    """
    import shutil

    demo_dir = os.path.join(str(tmp_path), "demo")
    os.makedirs(demo_dir)
    shutil.copytree(
        os.path.join(os.path.dirname(__file__), "data", "demo"),
        os.path.join(demo_dir, "shards"),
    )
    ledger = Ledger.from_input(demo_dir)
    assert ledger.measured_count == 200
    assert len(ledger.submissions) == 216
    assert len(ledger.submissions) - ledger.measured_count == 16
    assert not any(m.has_conflict for m in ledger.measurements.values())


def test_cli_run_scopes_and_lookup(tmp_path, capsys):
    import subprocess
    import sys

    input_dir = fixtures.case_two_plates(str(tmp_path))
    out = os.path.join(str(tmp_path), "out")

    def run_cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "scope_audit", *args],
            cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    output = run_cli("run", "--input", input_dir, "--output", out)
    assert "v1:" in output and "release=1/1" in output
    assert "v2:" in output and "release=1/2" in output

    scopes = run_cli("scopes", "--output", out, "--version", "v2")
    parsed = json.loads(scopes)
    assert parsed["scopes"]["release"]["denominator"] == 2
    assert parsed["scopes"]["planned"]["total"] == 5
    assert parsed["scopes"]["measured"]["total"] == 5

    lookup = run_cli("lookup", "--output", out, "--version", "v2", "--sample", "B/2")
    row = json.loads(lookup.splitlines()[0])
    assert row["status"] == "qualified"
    assert row["adopted_ticket_id"] == "T-B2"
