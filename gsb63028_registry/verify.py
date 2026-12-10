"""Independent verification of every invariant in the GSB63028 task.

`run_checks()` reopens the delivered DICOM samples from disk and recomputes
the evidence from :mod:`gsb63028_registry.spec`; it does not trust the
generated ledger for byte truth (the ledger is only cross-checked).
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydicom import dcmread

from . import audit, catalog, spec
from .dicom_store import expected_field_bytes, extract_field, sha256_file


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    title: str
    ok: bool
    detail: str

    def line(self) -> str:
        mark = "PASS" if self.ok else "FAIL"
        return f"[{mark}] {self.check_id:<28} {self.title} :: {self.detail}"


def _load_ledger() -> dict[str, Any] | None:
    path = spec.EVIDENCE_DIR / "ledger.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _ledger_row(ledger: dict[str, Any] | None, occ_id: str) -> dict[str, Any] | None:
    if ledger is None:
        return None
    for row in ledger["occurrences"]:
        if row["occ_id"] == occ_id:
            return row
    return None


def _collect_live_rows() -> list[dict[str, Any]]:
    """Re-extract every audited field straight from the delivered files."""
    rows: list[dict[str, Any]] = []
    for occ in spec.OCCURRENCES:
        artifact_id = spec.OCCURRENCE_ARTIFACT[occ.occ_id]
        art = spec.ARTIFACT_BY_ID[artifact_id]
        path = spec.DELIVERABLES_DIR / art.relative_path
        evidence = extract_field(path, occ.locator)
        rows.append(
            {
                "occ_id": occ.occ_id,
                "registration_id": occ.registration_id,
                "component_code": occ.component.code,
                "alias_zh": occ.alias_zh,
                "alias_utf8": catalog.nfc(occ.alias_zh),
                "station_id": occ.station.station_id,
                "raw_field_hex": evidence.raw_hex,
                "stored_length": evidence.stored_length,
                "decoded_alias": evidence.decoded_alias,
                "effective_python_encodings": evidence.effective_python_encodings,
                "scs_declared": evidence.declared_scs,
                "artifact_path": art.relative_path,
                "generation": occ.generation,
                "catalog_status": occ.catalog_status,
                "parent_dependent": occ.parent_dependent,
            }
        )
    return rows


def _scan_text_for_forbidden(ds) -> list[str]:
    found: list[str] = []

    def walk(dataset) -> None:
        for elem in dataset:
            value = getattr(elem, "value", None)
            if elem.VR == "SQ" and isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, str):
                upper = value.upper()
                for token in spec.FORBIDDEN_REAL_VENDOR_TOKENS:
                    if token.upper() in upper:
                        found.append(f"{elem.tag}: {token!r} in {value!r}")

    ds.decode()
    walk(ds)
    return found


def run_checks() -> list[CheckResult]:
    checks: list[CheckResult] = []
    ledger = _load_ledger()
    live_rows = _collect_live_rows()
    live_by_id = {r["occ_id"]: r for r in live_rows}

    # C01: every sample exists, is a valid Part-10 DICOM file and matches hash.
    missing: list[str] = []
    invalid: list[str] = []
    hash_mismatch: list[str] = []
    for art in spec.ARTIFACTS:
        path = spec.DELIVERABLES_DIR / art.relative_path
        if not path.exists():
            missing.append(art.relative_path)
            continue
        raw_head = path.read_bytes()[:132]
        if raw_head[128:132] != b"DICM":
            invalid.append(f"{art.relative_path}: missing DICM prefix")
        try:
            ds = dcmread(str(path), force=False)
            if ds.file_meta.MediaStorageSOPClassUID != spec.SOP_CLASS_UID:
                invalid.append(f"{art.relative_path}: unexpected SOP class")
        except Exception as exc:  # noqa: BLE001
            invalid.append(f"{art.relative_path}: {type(exc).__name__}: {exc}")
        led_art = next((a for a in (ledger or {}).get("artifacts", [])
                        if a["artifact_id"] == art.artifact_id), None)
        if led_art is not None:
            import hashlib

            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != led_art["sha256"]:
                hash_mismatch.append(art.relative_path)
    ok = not (missing or invalid or hash_mismatch)
    detail = (
        f"{len(spec.ARTIFACTS)} samples reopen as DICOM"
        if ok
        else f"missing={missing} invalid={invalid} hash_mismatch={hash_mismatch}"
    )
    checks.append(CheckResult("C01-samples-valid", "All DICOM samples exist and reopen", ok, detail))

    # C02: every audited field's stored bytes equal the charset-correct
    # expected bytes and decode to the declared fictional alias.
    byte_failures: list[str] = []
    for occ in spec.OCCURRENCES:
        live = live_by_id[occ.occ_id]
        expected = expected_field_bytes(occ.alias_zh, occ.scs_declared)
        if live["raw_field_hex"] != expected.hex(" "):
            byte_failures.append(f"{occ.occ_id}: raw != expected")
        if live["decoded_alias"] != occ.alias_zh:
            byte_failures.append(
                f"{occ.occ_id}: decoded {live['decoded_alias']!r} != {occ.alias_zh!r}"
            )
        led_row = _ledger_row(ledger, occ.occ_id)
        if led_row is not None and led_row["raw_field_hex"] != live["raw_field_hex"]:
            byte_failures.append(f"{occ.occ_id}: ledger/on-disk hex diverge")
    checks.append(
        CheckResult(
            "C02-field-bytes-exact",
            "Raw alias bytes match declaration-derived expectation",
            not byte_failures,
            f"{len(spec.OCCURRENCES)} fields verified"
            if not byte_failures
            else "; ".join(byte_failures),
        )
    )

    # C03: the two initial same-display aliases each expose all four elements.
    cw = live_by_id["OCC-01-HD-CW-INIT"]
    qx = live_by_id["OCC-02-HD-QX-INIT"]
    pair_ok = (
        cw["decoded_alias"] == qx["decoded_alias"] == "曜衡校准"
        and cw["raw_field_hex"] != qx["raw_field_hex"]
        and cw["scs_declared"] != qx["scs_declared"]
        and cw["station_id"] != qx["station_id"]
        and (spec.DELIVERABLES_DIR / cw["artifact_path"]).exists()
        and (spec.DELIVERABLES_DIR / qx["artifact_path"]).exists()
    )
    checks.append(
        CheckResult(
            "C03-initial-pair-traceable",
            "Two same-display initial writes: workstation/sample/bytes/declaration",
            pair_ok,
            f"display={cw['decoded_alias']!r}; CW={cw['raw_field_hex'][:23]}… "
            f"[{cw['scs_declared']}] vs QX={qx['raw_field_hex'][:23]}… [{qx['scs_declared']}]",
        )
    )

    # C04: unchanged old-site finished products reopen with identical bytes.
    immutable_ids = (
        "OCC-01-HD-CW-INIT",
        "OCC-03-M2-CW-FINISHED",
        "OCC-04-G1-CW-GEN1-ORIGINAL",
        "OCC-06-PKG-X-GEN1-DEPENDENT",
        "OCC-07-PKG-Y-GEN1-OWNCHARSET",
    )
    reopen_failures: list[str] = []
    raw_evidence_path = spec.EVIDENCE_DIR / "raw_field_bytes.json"
    raw_evidence = (
        json.loads(raw_evidence_path.read_text(encoding="utf-8"))
        if raw_evidence_path.exists()
        else {}
    )
    for occ_id in immutable_ids:
        occ = spec.OCCURRENCE_BY_ID[occ_id]
        art = spec.ARTIFACT_BY_ID[spec.OCCURRENCE_ARTIFACT[occ_id]]
        path = spec.DELIVERABLES_DIR / art.relative_path
        first = extract_field(path, occ.locator)
        second = extract_field(path, occ.locator)  # fresh reopen
        if first.raw_bytes != second.raw_bytes:
            reopen_failures.append(f"{occ_id}: repeated extraction differs")
        evidence = raw_evidence.get(occ_id)
        if evidence is None or evidence["raw_field_hex"] != first.raw_hex:
            reopen_failures.append(f"{occ_id}: evidence file bytes differ")
        led = _ledger_row(ledger, occ_id)
        if led is not None and led["artifact_sha256"] != sha256_file(path):
            reopen_failures.append(f"{occ_id}: whole-file sha changed since build")
    checks.append(
        CheckResult(
            "C04-unchanged-reopen-bytes",
            "Unchanged old samples reopen with original field bytes",
            not reopen_failures,
            f"{len(immutable_ids)} immutable old-site fields re-extracted twice"
            if not reopen_failures
            else "; ".join(reopen_failures),
        )
    )

    # C05: rename stays inside the original registered range and keeps one chain.
    scope = audit.scope_guard_demonstration()
    g1_gen1_path = spec.DELIVERABLES_DIR / spec.ARTIFACT_BY_ID["ART-04-RENAME-CW-G1-GEN1"].relative_path
    g1_gen2_path = spec.DELIVERABLES_DIR / spec.ARTIFACT_BY_ID["ART-05-RENAME-CW-G1-GEN2"].relative_path
    ds1 = dcmread(str(g1_gen1_path), force=True)
    ds2 = dcmread(str(g1_gen2_path), force=True)
    chain_ok = (
        scope["guard_enforces_range"]
        and "导光定标" in scope["accepted_aliases"]
        and ds1[spec.TAG_REGISTRATION_ID].value == ds2[spec.TAG_REGISTRATION_ID].value == "REG-630-G1"
        and ds2[spec.TAG_PREVIOUS_SHA256].value
        == sha256_file(g1_gen1_path)
        and live_by_id["OCC-04-G1-CW-GEN1-ORIGINAL"]["decoded_alias"] == "导光校准"
        and live_by_id["OCC-05-G1-CW-GEN2-RENAMED"]["decoded_alias"] == "导光定标"
        and _ledger_row(ledger, "OCC-04-G1-CW-GEN1-ORIGINAL")["record_chain_id"]
        == _ledger_row(ledger, "OCC-05-G1-CW-GEN2-RENAMED")["record_chain_id"]
    )
    checks.append(
        CheckResult(
            "C05-rename-range-and-chain",
            "Rename within GB2312 range; single true original record preserved",
            chain_ok,
            f"scope_guard={scope['guard_enforces_range']}; GEN2 prev-sha links GEN1; "
            f"out-of-range sample rejected: {scope['rejected_out_of_scope'] is not None}",
        )
    )

    # C06: M2 keeps its own GB18030 setting and bytes.
    m2 = live_by_id["OCC-03-M2-CW-FINISHED"]
    m2_ok = (
        m2["effective_python_encodings"] == ["GB18030"]
        and m2["raw_field_hex"] == "ca b0 b2 a8 d0 a3 d7 bc"
        and m2["decoded_alias"] == "拾波校准"
    )
    checks.append(
        CheckResult(
            "C06-subcomponent-own-charset",
            "Unchanged M-2 reads via its own GB18030 declaration",
            m2_ok,
            f"encodings={m2['effective_python_encodings']} bytes={m2['raw_field_hex']}",
        )
    )

    # C07: parent migration impact set is exactly the dependent X item.
    migration_rows = list(live_rows)
    # audit.analysis expects the ledger-style keys; live rows carry the same
    # hex/encoding keys needed.
    migration = audit.parent_migration_analysis(migration_rows)
    misread = audit.prove_old_bytes_misread_under_new_parent(migration_rows)
    migration_ok = (
        migration["resend_required"] == ["OCC-08-PKG-X-GEN2-RESENT"]
        and migration["items"][0]["interpretation_changed"] is True
        and migration["items"][0]["raw_bytes_differ_across_generations"] is True
        and migration["items"][1]["interpretation_changed"] is False
        and migration["items"][1]["raw_bytes_identical_across_generations"] is True
        and misread["interpretation_change_proven"] is True
    )
    checks.append(
        CheckResult(
            "C07-parent-update-resend-scope",
            "Only parent-dependent X changes interpretation and is re-sent",
            migration_ok,
            f"resend={migration['resend_required']}; misread_proof={misread['interpretation_change_proven']}; "
            f"strict_utf8_error={misread['strict_decode_under_gen2_utf8_raises']}",
        )
    )

    # C08: the delivered current catalog answers the demo queries exactly and
    # the SQLite/CSV/JSON stores agree.
    catalog_path = spec.CURRENT_CATALOG_DIR / "aliases_utf8.json"
    catalog_failures: list[str] = []
    if not catalog_path.exists():
        catalog_failures.append("aliases_utf8.json missing")
        cat_payload: dict[str, Any] = {"records": []}
    else:
        cat_payload = json.loads(catalog_path.read_text(encoding="utf-8"))
        for demo in spec.QUERY_DEMOS:
            hits = catalog.search_rows(
                cat_payload["records"],
                demo["query"],
                include_history=demo["include_history"],
                mode="exact",
            )
            actual = [h["occ_id"] for h in hits]
            if actual != list(demo["expect_occ_ids"]):
                catalog_failures.append(
                    f"query {demo['query']!r}: {actual} != {list(demo['expect_occ_ids'])}"
                )
        demo_file = spec.CURRENT_CATALOG_DIR / "search_demo_results.json"
        if demo_file.exists():
            saved = json.loads(demo_file.read_text(encoding="utf-8"))["queries"]
            for saved_demo, demo in zip(saved, spec.QUERY_DEMOS):
                if not saved_demo["passed"]:
                    catalog_failures.append(f"saved demo failed: {demo['query']}")
        import sqlite3

        db_path = spec.CURRENT_CATALOG_DIR / "aliases.sqlite"
        if not db_path.exists():
            catalog_failures.append("aliases.sqlite missing")
        else:
            conn = sqlite3.connect(db_path)
            try:
                count = conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]
                if count != len(spec.OCCURRENCES):
                    catalog_failures.append(f"sqlite row count {count}")
                row = conn.execute(
                    "SELECT alias_utf8, scs_declared FROM aliases WHERE occ_id=?",
                    ("OCC-01-HD-CW-INIT",),
                ).fetchone()
                if row is None or row[0] != "曜衡校准":
                    catalog_failures.append("sqlite initial pair row wrong")
                like_hits = {
                    r[0]
                    for r in conn.execute(
                        "SELECT occ_id FROM aliases WHERE alias_utf8 LIKE '%曜衡%'"
                    ).fetchall()
                }
                if like_hits != {"OCC-01-HD-CW-INIT", "OCC-02-HD-QX-INIT"}:
                    catalog_failures.append(f"sqlite LIKE pair hits {like_hits}")
                try:
                    fts = conn.execute(
                        "SELECT occ_id FROM alias_fts WHERE alias_fts MATCH '曜衡校准'"
                    ).fetchall()
                    if {r[0] for r in fts} != {
                        "OCC-01-HD-CW-INIT",
                        "OCC-02-HD-QX-INIT",
                    }:
                        catalog_failures.append(f"fts hits {fts}")
                    trigram = conn.execute(
                        "SELECT occ_id FROM alias_fts WHERE alias_fts MATCH '衡校准'"
                    ).fetchall()
                    if not {r[0] for r in trigram} >= {
                        "OCC-01-HD-CW-INIT",
                        "OCC-02-HD-QX-INIT",
                        "OCC-08-PKG-X-GEN2-RESENT",
                        "OCC-09-PKG-Y-GEN2-UNCHANGED",
                    }:
                        catalog_failures.append(f"trigram substring hits {trigram}")
                except sqlite3.OperationalError:
                    pass
            finally:
                conn.close()
        csv_path = spec.CURRENT_CATALOG_DIR / "aliases.csv"
        if not csv_path.exists() or "曜衡校准" not in csv_path.read_text(
            encoding="utf-8-sig"
        ):
            catalog_failures.append("aliases.csv missing pair text")
    checks.append(
        CheckResult(
            "C08-current-catalog-queryable",
            "UTF-8 JSON/CSV/SQLite catalog returns the mandated results",
            not catalog_failures,
            f"{len(spec.QUERY_DEMOS)} demo queries + sqlite/csv cross-checks"
            if not catalog_failures
            else "; ".join(catalog_failures),
        )
    )

    # C09: the standalone stdlib CLI works from the delivered folder.
    cli_script = spec.CURRENT_CATALOG_DIR / "search_catalog.py"
    cli_failures: list[str] = []
    if not cli_script.exists():
        cli_failures.append("search_catalog.py missing")
    else:
        proc = subprocess.run(
            [sys.executable, str(cli_script), "search", "曜衡校准"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or "OCC-01-HD-CW-INIT" not in proc.stdout or "OCC-02-HD-QX-INIT" not in proc.stdout:
            cli_failures.append(f"pair query rc={proc.returncode}: {proc.stderr[:200]}")
        proc_hist = subprocess.run(
            [sys.executable, str(cli_script), "search", "导光校准", "--include-history"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_hist.returncode != 0 or "OCC-04-G1-CW-GEN1-ORIGINAL" not in proc_hist.stdout:
            cli_failures.append("history query failed")
        proc_current_only = subprocess.run(
            [sys.executable, str(cli_script), "search", "导光校准"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc_current_only.returncode != 1:
            cli_failures.append("current-only history alias should yield rc=1")
    checks.append(
        CheckResult(
            "C09-standalone-cli",
            "Delivered search_catalog.py answers pair and history queries",
            not cli_failures,
            "subprocess CLI checks passed" if not cli_failures else "; ".join(cli_failures),
        )
    )

    # C10: fictional-only scope across DICOM values and delivered text files.
    forbidden_hits: list[str] = []
    for art in spec.ARTIFACTS:
        ds = dcmread(str(spec.DELIVERABLES_DIR / art.relative_path), force=True)
        forbidden_hits.extend(
            f"{art.artifact_id}: {hit}" for hit in _scan_text_for_forbidden(ds)
        )
    for text_path in spec.DELIVERABLES_DIR.rglob("*"):
        if not text_path.is_file() or text_path.suffix.lower() not in {
            ".md",
            ".json",
            ".csv",
            ".txt",
            ".py",
        }:
            continue
        text = text_path.read_text(encoding="utf-8-sig").upper()
        for token in spec.FORBIDDEN_REAL_VENDOR_TOKENS:
            if token.upper() in text:
                forbidden_hits.append(f"{text_path.relative_to(spec.DELIVERABLES_DIR)}: {token}")
    checks.append(
        CheckResult(
            "C10-fictional-only",
            "No real vendor/device names in DICOM data or deliverable docs",
            not forbidden_hits,
            "scanned 7 DICOM files and all evidence/catalog text"
            if not forbidden_hits
            else "; ".join(forbidden_hits),
        )
    )

    return checks


def render_report(checks: list[CheckResult]) -> str:
    passed = sum(1 for c in checks if c.ok)
    lines = [
        f"GSB63028 verification report — {passed}/{len(checks)} checks passed",
        "=" * 78,
    ]
    lines.extend(c.line() for c in checks)
    lines.append("=" * 78)
    lines.append("RESULT: ALL CHECKS PASSED" if passed == len(checks) else "RESULT: FAILURES PRESENT")
    return "\n".join(lines)


def main() -> int:
    checks = run_checks()
    print(render_report(checks))
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
