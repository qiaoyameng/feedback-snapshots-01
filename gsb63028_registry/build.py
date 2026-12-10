"""Deterministically build the complete GSB63028 deliverable tree.

Run from the repository root with the project virtualenv::

    .venv/bin/python -m gsb63028_registry build

Outputs (all under ``deliverables/``):

* ``old_site_samples/`` and ``cross_site_samples/`` - reopenable DICOM samples;
* ``current_catalog/`` - UTF-8 JSON/CSV/SQLite catalog plus a standalone CLI;
* ``evidence/`` - master ledger, raw field bytes, hash manifest, traceability
  report and the verification report.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from . import audit, catalog, reporting, spec
from .dicom_store import (
    build_dataset,
    deterministic_sop_uid,
    expected_field_bytes,
    extract_field,
    sha256_file,
    write_dicom,
)
from .verify import render_report, run_checks


def _jsonable(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _prepare_dirs() -> None:
    for directory in (
        spec.CURRENT_CATALOG_DIR,
        spec.OLD_SAMPLES_DIR,
        spec.CROSS_SAMPLES_DIR,
        spec.EVIDENCE_DIR,
        spec.OLD_SAMPLES_DIR / "initial_pair",
        spec.OLD_SAMPLES_DIR / "old_finished",
        spec.OLD_SAMPLES_DIR / "rename",
        spec.OLD_SAMPLES_DIR / "head_migration",
        spec.CROSS_SAMPLES_DIR / "initial_pair",
    ):
        directory.mkdir(parents=True, exist_ok=True)


def build_all() -> dict[str, Any]:
    _prepare_dirs()

    artifact_info: dict[str, dict[str, Any]] = {}
    artifact_sha: dict[str, str] = {}

    # 1) Write every DICOM sample in declared order (predecessors first so the
    #    GEN2 records can hash the preserved GEN1 samples).
    for art in spec.ARTIFACTS:
        path = spec.DELIVERABLES_DIR / art.relative_path
        previous_sha = None
        if art.prev_artifact_id:
            previous_sha = artifact_sha[art.prev_artifact_id]
        ds = build_dataset(art, previous_sha256=previous_sha)
        write_dicom(ds, path)
        digest = sha256_file(path)
        artifact_sha[art.artifact_id] = digest
        artifact_info[art.artifact_id] = {
            "artifact_id": art.artifact_id,
            "relative_path": art.relative_path,
            "title_zh": art.title_zh,
            "station_id": art.station.station_id,
            "site_name_zh": art.station.site_name_zh,
            "scenario_group": art.scenario_group,
            "generation_label": art.generation_label,
            "sop_instance_uid": deterministic_sop_uid(art.sop_suffix),
            "sha256": digest,
            "size_bytes": path.stat().st_size,
            "prev_artifact_id": art.prev_artifact_id,
            "change_reason": art.change_reason,
        }

    # 2) Reopen every sample and extract the actual audited field bytes.
    rows: list[dict[str, Any]] = []
    raw_evidence: dict[str, Any] = {}
    for occ in spec.OCCURRENCES:
        artifact_id = spec.OCCURRENCE_ARTIFACT[occ.occ_id]
        art = spec.ARTIFACT_BY_ID[artifact_id]
        path = spec.DELIVERABLES_DIR / art.relative_path
        evidence = extract_field(path, occ.locator)
        expected = expected_field_bytes(occ.alias_zh, occ.scs_declared)
        raw_matches = evidence.raw_bytes == expected
        decoded_matches = evidence.decoded_alias == occ.alias_zh
        if not raw_matches:
            raise RuntimeError(
                f"{occ.occ_id}: extracted bytes {evidence.raw_hex} != expected "
                f"{expected.hex(' ')} for SCS {occ.scs_declared!r}"
            )
        if not decoded_matches:
            raise RuntimeError(
                f"{occ.occ_id}: decoded {evidence.decoded_alias!r} != spec "
                f"{occ.alias_zh!r}"
            )

        previous_sha = None
        if occ.occ_id == "OCC-05-G1-CW-GEN2-RENAMED":
            previous_sha = artifact_sha["ART-04-RENAME-CW-G1-GEN1"]
        if occ.occ_id == "OCC-08-PKG-X-GEN2-RESENT":
            previous_sha = artifact_sha["ART-06-HEAD-PKG-GEN1"]

        row = {
            "occ_id": occ.occ_id,
            "registration_id": occ.registration_id,
            "record_chain_id": occ.record_chain_id,
            "component_code": occ.component.code,
            "component_name_zh": occ.component.name_zh,
            "alias_zh": occ.alias_zh,
            "alias_utf8": catalog.nfc(occ.alias_zh),
            "alias_en": occ.component.alias_en,
            "station_id": occ.station.station_id,
            "workstation_id": occ.station.station_id,
            "site_code": occ.station.site_code,
            "site_name_zh": occ.station.site_name_zh,
            "bench_name_zh": occ.station.bench_name_zh,
            "station_role_zh": occ.station.role_zh,
            "generation": occ.generation,
            "catalog_status": occ.catalog_status,
            "scs_declared": _jsonable(evidence.declared_scs),
            "scs_spec_value": _jsonable(occ.scs_declared),
            "scs_resolution": evidence.scs_resolution,
            "effective_python_encodings": evidence.effective_python_encodings,
            "raw_field_hex": evidence.raw_hex,
            "raw_field_hex_compact": evidence.raw_bytes.hex(),
            "stored_length": evidence.stored_length,
            "expected_raw_hex": expected.hex(" "),
            "raw_matches_expected": raw_matches,
            "decoded_alias": evidence.decoded_alias,
            "decoded_matches_spec": decoded_matches,
            "artifact_id": artifact_id,
            "artifact_path": art.relative_path,
            "artifact_sha256": artifact_sha[artifact_id],
            "dicom_locator": occ.locator.machine(),
            "dicom_locator_human": occ.locator.human(),
            "scenario_group": occ.scenario_group,
            "summary_zh": occ.summary_zh,
            "parent_dependent": occ.parent_dependent,
            "change_reason": occ.change_reason,
            "previous_artifact_sha256": previous_sha,
        }
        rows.append(row)
        raw_evidence[occ.occ_id] = {
            "artifact_path": art.relative_path,
            "locator": occ.locator.machine(),
            "scs_declared": row["scs_declared"],
            "scs_resolution": evidence.scs_resolution,
            "effective_python_encodings": evidence.effective_python_encodings,
            "raw_field_hex": evidence.raw_hex,
            "expected_raw_hex": row["expected_raw_hex"],
            "decoded_alias": evidence.decoded_alias,
        }

    # 3) Audit analyses.
    scope_result = audit.scope_guard_demonstration()
    migration = audit.parent_migration_analysis(rows)
    misread = audit.prove_old_bytes_misread_under_new_parent(rows)
    demos = catalog.run_query_demos(rows)

    ledger = {
        "schema": "gsb63028-ledger/1",
        "scenario_id": spec.SCENARIO_ID,
        "title_zh": spec.SCENARIO_TITLE_ZH,
        "data_scope": "fictional-device-names-only",
        "fictional_notice_zh": spec.FICTIONAL_NOTICE_ZH,
        "normalization": "DICOM decode per (0008,0005) with sequence inheritance, "
        "then Unicode NFC; current catalog stored as UTF-8",
        "stations": [
            {
                "station_id": s.station_id,
                "site_code": s.site_code,
                "site_name_zh": s.site_name_zh,
                "bench_name_zh": s.bench_name_zh,
                "role_zh": s.role_zh,
            }
            for s in (spec.STATION_CW, spec.STATION_QX)
        ],
        "artifacts": list(artifact_info.values()),
        "occurrences": rows,
        "initial_pair_proof": {
            "shared_display_alias": "曜衡校准",
            "occ_ids": ["OCC-01-HD-CW-INIT", "OCC-02-HD-QX-INIT"],
            "display_equal": rows[0]["decoded_alias"] == rows[1]["decoded_alias"],
            "raw_bytes_differ": rows[0]["raw_field_hex"] != rows[1]["raw_field_hex"],
            "declarations_differ": rows[0]["scs_declared"] != rows[1]["scs_declared"],
            "stations_differ": rows[0]["station_id"] != rows[1]["station_id"],
        },
        "scope_guard": scope_result,
        "parent_migration": migration,
        "misread_proof": misread,
        "query_demos": demos,
    }

    # 4) Evidence files.
    (spec.EVIDENCE_DIR / "ledger.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (spec.EVIDENCE_DIR / "raw_field_bytes.json").write_text(
        json.dumps(raw_evidence, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    reporting.write_sha256_manifest(ledger, spec.EVIDENCE_DIR / "sha256_manifest.txt")
    reporting.write_traceability_markdown(
        ledger, spec.EVIDENCE_DIR / "TRACEABILITY.md"
    )

    # 5) Current UTF-8 catalog + standalone query tool.
    catalog.write_json_catalog(rows, demos, spec.CURRENT_CATALOG_DIR / "aliases_utf8.json")
    catalog.write_csv_catalog(rows, spec.CURRENT_CATALOG_DIR / "aliases.csv")
    catalog.write_sqlite_catalog(rows, spec.CURRENT_CATALOG_DIR / "aliases.sqlite")
    shutil.copyfile(
        Path(__file__).with_name("standalone_search.py"),
        spec.CURRENT_CATALOG_DIR / "search_catalog.py",
    )
    (spec.CURRENT_CATALOG_DIR / "search_demo_results.json").write_text(
        json.dumps(
            {
                "scenario_id": spec.SCENARIO_ID,
                "queries": demos,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # 6) Independent verification against the files on disk.
    checks = run_checks()
    report = render_report(checks)
    (spec.EVIDENCE_DIR / "verification_report.txt").write_text(
        report + "\n", encoding="utf-8"
    )
    failed = [c for c in checks if not c.ok]
    if failed:
        raise RuntimeError(
            f"Verification failed with {len(failed)} failing check(s): "
            + ", ".join(c.check_id for c in failed)
        )

    print(report)
    print(f"\nBuilt {len(artifact_info)} DICOM samples and {len(rows)} alias occurrences.")
    print(f"Deliverables root: {spec.DELIVERABLES_DIR}")
    return ledger


def main() -> int:
    build_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
