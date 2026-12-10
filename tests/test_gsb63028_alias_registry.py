"""End-to-end checks for the GSB1109-PERSONAL-63028 bilingual alias registry.

These tests exercise the delivered artifacts under ``deliverables/`` and the
``gsb63028_registry`` tooling.  They are intentionally scenario-specific and
do not modify the upstream pydicom test suite.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from gsb63028_registry import audit, catalog, spec
from gsb63028_registry.dicom_store import (
    CodePointScopeError,
    assert_in_registered_scope,
)
from gsb63028_registry.verify import render_report, run_checks

REPO_ROOT = Path(__file__).resolve().parent.parent
DELIVERABLES = REPO_ROOT / "deliverables"


@pytest.fixture(scope="module", autouse=True)
def ensure_built() -> None:
    if not (spec.EVIDENCE_DIR / "ledger.json").exists():
        from gsb63028_registry.build import build_all

        build_all()


def _dcm_hashes() -> dict[str, str]:
    return {
        str(path.relative_to(DELIVERABLES)): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in DELIVERABLES.rglob("*.dcm")
    }


def test_all_verification_checks_pass() -> None:
    checks = run_checks()
    failures = [c.line() for c in checks if not c.ok]
    assert not failures, "\n".join([render_report(checks)] + failures)
    assert len(checks) == 10


def test_initial_pair_same_display_distinct_bytes_and_provenance() -> None:
    ledger = __import__("json").loads(
        (spec.EVIDENCE_DIR / "ledger.json").read_text(encoding="utf-8")
    )
    by_id = {row["occ_id"]: row for row in ledger["occurrences"]}
    cw = by_id["OCC-01-HD-CW-INIT"]
    qx = by_id["OCC-02-HD-QX-INIT"]

    assert cw["alias_utf8"] == qx["alias_utf8"] == "曜衡校准"
    assert cw["decoded_alias"] == qx["decoded_alias"] == "曜衡校准"
    assert cw["raw_field_hex"] != qx["raw_field_hex"]
    assert cw["scs_declared"] == ["ISO_IR 6", "ISO 2022 IR 58"]
    assert qx["scs_declared"] == "ISO_IR 192"
    assert cw["workstation_id"] == "CW-LEGACY-01"
    assert qx["workstation_id"] == "QX-UTF8-02"
    assert (DELIVERABLES / cw["artifact_path"]).exists()
    assert (DELIVERABLES / qx["artifact_path"]).exists()
    assert cw["raw_field_hex"] == "1b 24 29 41 ea d7 ba e2 d0 a3 d7 bc"
    assert qx["raw_field_hex"] == "e6 9b 9c e8 a1 a1 e6 a0 a1 e5 87 86"


def test_unchanged_old_samples_byte_stable() -> None:
    before = _dcm_hashes()
    assert len(before) == 7
    # Re-running the auditor reopens every sample; hashes must stay identical.
    checks = run_checks()
    assert all(c.ok for c in checks)
    after = _dcm_hashes()
    assert before == after


def test_deterministic_rebuild_keeps_dicom_bytes() -> None:
    from gsb63028_registry.build import build_all

    before = _dcm_hashes()
    build_all()
    after = _dcm_hashes()
    assert before == after


def test_rename_scope_guard_and_chain() -> None:
    assert_in_registered_scope("导光定标")
    with pytest.raises(CodePointScopeError):
        assert_in_registered_scope(spec.OUT_OF_SCOPE_TEXT)

    result = audit.scope_guard_demonstration()
    assert result["guard_enforces_range"] is True
    assert result["rejected_out_of_scope"] is not None

    ledger = __import__("json").loads(
        (spec.EVIDENCE_DIR / "ledger.json").read_text(encoding="utf-8")
    )
    by_id = {row["occ_id"]: row for row in ledger["occurrences"]}
    gen1 = by_id["OCC-04-G1-CW-GEN1-ORIGINAL"]
    gen2 = by_id["OCC-05-G1-CW-GEN2-RENAMED"]
    assert gen1["registration_id"] == gen2["registration_id"] == "REG-630-G1"
    assert gen1["record_chain_id"] == gen2["record_chain_id"]
    assert gen1["alias_zh"] == "导光校准"
    assert gen2["alias_zh"] == "导光定标"
    assert gen2["previous_artifact_sha256"] == gen1["artifact_sha256"]


def test_parent_migration_resends_only_dependent_item() -> None:
    ledger = __import__("json").loads(
        (spec.EVIDENCE_DIR / "ledger.json").read_text(encoding="utf-8")
    )
    migration = audit.parent_migration_analysis(ledger["occurrences"])
    assert migration["resend_required"] == ["OCC-08-PKG-X-GEN2-RESENT"]
    x, y = migration["items"]
    assert x["depends_on_parent"] is True
    assert x["interpretation_changed"] is True
    assert x["raw_bytes_differ_across_generations"] is True
    assert y["has_own_scs"] is True
    assert y["interpretation_changed"] is False
    assert y["raw_bytes_identical_across_generations"] is True
    assert audit.prove_old_bytes_misread_under_new_parent(ledger["occurrences"])[
        "interpretation_change_proven"
    ]


def test_catalog_demo_queries_match_spec() -> None:
    payload = __import__("json").loads(
        (spec.CURRENT_CATALOG_DIR / "aliases_utf8.json").read_text(encoding="utf-8")
    )
    demos = catalog.run_query_demos(payload["records"])
    assert all(demo["passed"] for demo in demos)
    pair = next(d for d in demos if d["query"] == "曜衡校准")
    assert pair["actual_occ_ids"] == [
        "OCC-01-HD-CW-INIT",
        "OCC-02-HD-QX-INIT",
    ]


def test_standalone_search_cli() -> None:
    script = spec.CURRENT_CATALOG_DIR / "search_catalog.py"
    proc = subprocess.run(
        [sys.executable, str(script), "search", "曜衡校准"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OCC-01-HD-CW-INIT" in proc.stdout
    assert "OCC-02-HD-QX-INIT" in proc.stdout

    history = subprocess.run(
        [sys.executable, str(script), "search", "导光校准", "--include-history"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert history.returncode == 0
    assert "OCC-04-G1-CW-GEN1-ORIGINAL" in history.stdout

    current_only = subprocess.run(
        [sys.executable, str(script), "search", "导光校准"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert current_only.returncode == 1


def test_all_data_uses_fictional_names() -> None:
    ledger_text = (
        (spec.EVIDENCE_DIR / "ledger.json").read_text(encoding="utf-8").upper()
    )
    for token in spec.FORBIDDEN_REAL_VENDOR_TOKENS:
        assert token.upper() not in ledger_text
