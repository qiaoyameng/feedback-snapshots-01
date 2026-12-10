"""Archive orchestration: two export sets, checkpoint recovery, one receipt.

The archive processes a manifest of fictional pixel-free device originals:

* publish-scope records get BOTH a new-standard export and a byte-preserving
  legacy export;
* blocked associated-delivery records get new exports (explicit sources plus
  an unfinished status) and standalone per-segment old archives, but no joint
  delivery publication;
* insufficient-license records are never migrated -- they stay queryable with
  their original bytes;
* unrelated records are only indexed, never rewritten.

A success receipt is issued exactly once, and only after every product in both
export sets has been re-parsed and verified from its actual bytes.  State is
checkpointed so an interrupted migration can be resumed and the same single
receipt is produced.
"""

from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .catalog import build_vr_hints
from .model import RecordRole, ScenarioConfig
from .rules import (
    DeliveryGateResult,
    RecordPlan,
    build_record_plan,
    gate_from_decisions,
)
from .source import SourceDocument
from .verify import (
    ProductVerification,
    ReadbackExpectation,
    verify_legacy_product,
    verify_new_product,
)
from .writer import sha256_file, write_legacy_export, write_new_export


class MigrationInterrupted(RuntimeError):
    def __init__(self, phase: str, state_path: Path):
        super().__init__(f"Migration interrupted after phase {phase}; state at {state_path}")
        self.phase = phase
        self.state_path = state_path


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


class ArchiveCoordinator:
    def __init__(
        self,
        root: str | Path,
        config: ScenarioConfig,
        vr_hints: dict[int, str] | None = None,
        expectations: dict[str, list[ReadbackExpectation]] | None = None,
        export_uids: dict[str, str] | None = None,
    ):
        self.root = Path(root)
        self.config = config
        self.vr_hints = vr_hints if vr_hints is not None else build_vr_hints(config)
        self.expectations = expectations or {}
        self.export_uids = export_uids or {}

        self.corpus_dir = self.root / "corpus"
        self.config_dir = self.root / "config"
        self.new_dir = self.root / "exports" / "new"
        self.legacy_dir = self.root / "exports" / "legacy"
        self.standalone_dir = self.root / "exports" / "standalone"
        self.delivery_dir = self.root / "exports" / "deliveries"
        self.archive_dir = self.root / "archive"
        for directory in (
            self.new_dir, self.legacy_dir, self.standalone_dir,
            self.delivery_dir, self.archive_dir, self.config_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.state_path = self.archive_dir / "state.json"
        self.index_path = self.archive_dir / "query_index.json"
        self.receipt_path = self.archive_dir / "receipt.json"
        self.report_path = self.archive_dir / "run_report.json"
        self.state: dict[str, Any] = self._load_state() or self._initial_state()
        self.plans: dict[str, RecordPlan] = {}
        self.gates: dict[str, DeliveryGateResult] = {}
        self.verifications: dict[str, ProductVerification] = {}

    # ------------------------------------------------------------------ state
    def _initial_state(self) -> dict[str, Any]:
        return {
            "batch_id": self.config.batch_id,
            "phase": "INIT",
            "updated_at": _now_iso(),
            "source_hashes": {},
            "products": {},
            "gates": {},
            "receipt_id": None,
            "interruption": None,
        }

    def _load_state(self) -> dict[str, Any] | None:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return None

    def _save_state(self, phase: str) -> None:
        self.state["phase"] = phase
        self.state["updated_at"] = _now_iso()
        self.state["gates"] = {
            gid: self._gate_dict(gate) for gid, gate in self.gates.items()
        }
        self.state_path.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @staticmethod
    def _gate_dict(gate: DeliveryGateResult) -> dict[str, Any]:
        return {
            "delivery_id": gate.delivery_id,
            "linkage": gate.linkage,
            "segment_ids": gate.segment_ids,
            "approved_sets": {k: sorted(v) for k, v in gate.approved_sets.items()},
            "common_codes": sorted(gate.common_codes),
            "publishable_joint": gate.publishable_joint,
            "reason": gate.reason,
            "standalone_allowed": gate.standalone_allowed,
        }

    # ------------------------------------------------------------- ingestion
    def source_path(self, record_id: str) -> Path:
        record = self.config.record(record_id)
        return self.corpus_dir / record.file_name

    def ingest(self) -> dict[str, Any]:
        previous_products: dict[str, dict[str, Any]] = {}
        if self.index_path.exists():
            try:
                previous_index = json.loads(self.index_path.read_text(encoding="utf-8"))
                for entry in previous_index.get("records", []):
                    if entry.get("products"):
                        previous_products[entry["record_id"]] = entry["products"]
            except (json.JSONDecodeError, OSError):
                previous_products = {}

        index_entries: list[dict[str, Any]] = []
        for record in self.config.records:
            source = self.source_path(record.record_id)
            if not source.exists():
                raise FileNotFoundError(f"Missing original for {record.record_id}: {source}")
            digest = sha256_file(source)
            self.state["source_hashes"][record.record_id] = digest
            category = record.role.value
            entry = {
                "record_id": record.record_id,
                "file_name": record.file_name,
                "original_path": _rel(source, self.root),
                "source_sha256": digest,
                "source_bytes": source.stat().st_size,
                "role": category,
                "device_model": record.device_model,
                "manufacturer": record.manufacturer,
                "expected_creators": list(record.expected_creators),
                "license_sufficient": record.license_sufficient,
                "license_reason": record.license_reason,
                "description": record.description,
                "products": dict(previous_products.get(record.record_id, {})),
                "queryable": True,
            }
            index_entries.append(entry)
        self._write_index(index_entries)
        self._save_state("INGESTED")
        return {"records": len(index_entries)}

    def _write_index(self, entries: list[dict[str, Any]] | None = None) -> None:
        if entries is None:
            entries = list(self.state.get("index_entries", []))
        else:
            self.state["index_entries"] = entries
        payload = {
            "batch_id": self.config.batch_id,
            "updated_at": _now_iso(),
            "records": entries,
        }
        self.index_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def query_all(self) -> dict[str, Any]:
        return json.loads(self.index_path.read_text(encoding="utf-8"))

    def query_record(self, record_id: str) -> dict[str, Any]:
        index = self.query_all()
        for entry in index["records"]:
            if entry["record_id"] == record_id:
                return entry
        raise KeyError(f"Unknown record {record_id}")

    # --------------------------------------------------------------- planning
    def _build_plans(self) -> dict[str, RecordPlan]:
        docs: dict[str, SourceDocument] = {}
        decisions_by_segment: dict[str, Any] = {}
        for record in self.config.records:
            docs[record.record_id] = SourceDocument.load(
                self.source_path(record.record_id), self.vr_hints
            )

        # Cross-record delivery gates for associated-exclusive batches.
        associated_delivery_ids = {
            s.delivery_id
            for s in self.config.segments
            if s.delivery_id and s.linkage == "associated_exclusive"
        }
        for delivery_id in associated_delivery_ids:
            for segment in self.config.segments:
                if segment.delivery_id != delivery_id:
                    continue
                doc = docs[segment.record_id]
                mapping = next(
                    (m for m in self.config.mappings_for_record(segment.record_id)
                     if m.locator == segment.locator),
                    None,
                )
                vr = mapping.vr if mapping else "US"
                from .rules import evaluate_segment

                decision = evaluate_segment(segment, doc, self.config, vr)
                decisions_by_segment[segment.segment_id] = decision
            self.gates[delivery_id] = gate_from_decisions(
                self.config, delivery_id, decisions_by_segment
            )

        gate_results = dict(self.gates)
        plans: dict[str, RecordPlan] = {}
        for record in self.config.records:
            plans[record.record_id] = build_record_plan(
                self.config, record, docs[record.record_id],
                gate_results=gate_results,
            )
        self.plans = plans
        self._save_state("PLANNED")
        return plans

    # -------------------------------------------------------------- products
    def _product_key(self, channel: str, record_id: str) -> str:
        return f"{channel}:{record_id}"

    def _store_verification(self, channel: str, record_id: str, verification: ProductVerification) -> None:
        self.verifications[self._product_key(channel, record_id)] = verification
        info = verification.to_dict()
        self.state["products"][self._product_key(channel, record_id)] = {
            "channel": channel,
            "record_id": record_id,
            "path": info["path"],
            "sha256": info["sha256"],
            "ok": info["ok"],
            "checks": info["checks"],
        }

    def _existing_product_ok(self, key: str, expected_sha: str = "") -> bool:
        info = self.state["products"].get(key)
        if not info or not info.get("ok"):
            return False
        path = Path(info["path"])
        if not path.exists():
            return False
        if expected_sha and sha256_file(path) != expected_sha:
            return False
        if sha256_file(path) != info["sha256"]:
            return False
        return True

    def build_new_set(self, force: bool = False) -> dict[str, Any]:
        summary: dict[str, Any] = {"built": [], "verified": []}
        for record in self.config.records:
            plan = self.plans.get(record.record_id)
            if plan is None:
                continue
            if record.role not in (RecordRole.PUBLISH, RecordRole.BLOCKED_DELIVERY):
                continue
            key = self._product_key("new", record.record_id)
            destination = self.new_dir / f"{record.record_id}.new.dcm"
            if not force and self._existing_product_ok(key):
                verification = verify_new_product(
                    record_id=record.record_id,
                    product_path=destination,
                    config=self.config,
                    plan=plan,
                    sha256=self.state["products"][key]["sha256"],
                )
                self._store_verification("new", record.record_id, verification)
                summary["verified"].append(record.record_id)
                if not verification.ok:
                    raise RuntimeError(f"New product verification failed for {record.record_id}")
                continue
            uid = self.export_uids.get(record.record_id)
            if uid is None:
                index = [r.record_id for r in self.config.records].index(record.record_id) + 1
                uid = f"1.3.6.1.4.1.63021.63021.{index}.10"
            info = write_new_export(
                source_path=self.source_path(record.record_id),
                destination=destination,
                config=self.config,
                record_id=record.record_id,
                plan=plan,
                export_sop_uid=uid,
            )
            verification = verify_new_product(
                record_id=record.record_id,
                product_path=destination,
                config=self.config,
                plan=plan,
                sha256=info["sha256"],
            )
            self._store_verification("new", record.record_id, verification)
            summary["built"].append(record.record_id)
            summary["verified"].append(record.record_id)
            if not verification.ok:
                failures = [c.detail for c in verification.failures]
                raise RuntimeError(
                    f"New product verification failed for {record.record_id}: {failures}"
                )
        self._save_state("NEW_SET_COMPLETE")
        return summary

    def build_legacy_set(self, force: bool = False) -> dict[str, Any]:
        summary: dict[str, Any] = {"built": [], "verified": [], "standalone": []}
        for record in self.config.records:
            plan = self.plans.get(record.record_id)
            if plan is None:
                continue
            expectations = self.expectations.get(record.record_id, [])
            if record.role == RecordRole.PUBLISH:
                channel = "legacy"
                destination = self.legacy_dir / f"{record.record_id}.legacy.dcm"
                key = self._product_key("legacy", record.record_id)
            elif record.role == RecordRole.BLOCKED_DELIVERY:
                channel = "standalone"
                destination = self.standalone_dir / f"{record.record_id}.segment.legacy.dcm"
                key = self._product_key("standalone", record.record_id)
            else:
                continue

            if not force and self._existing_product_ok(key):
                verification = verify_legacy_product(
                    channel=channel,
                    record_id=record.record_id,
                    source_path=self.source_path(record.record_id),
                    product_path=destination,
                    plan=plan,
                    vr_hints=self.vr_hints,
                    expectations=expectations,
                    sha256=self.state["products"].get(key, {}).get("sha256", ""),
                )
                self._store_verification(channel, record.record_id, verification)
                summary["verified"].append(record.record_id)
                if not verification.ok:
                    raise RuntimeError(
                        f"Legacy product verification failed for {record.record_id}: "
                        f"{[c.detail for c in verification.failures]}"
                    )
                continue

            info = write_legacy_export(
                source_path=self.source_path(record.record_id),
                destination=destination,
                plan=plan,
                vr_hints=self.vr_hints,
            )
            verification = verify_legacy_product(
                channel=channel,
                record_id=record.record_id,
                source_path=self.source_path(record.record_id),
                product_path=destination,
                plan=plan,
                vr_hints=self.vr_hints,
                expectations=expectations,
                sha256=info["sha256"],
            )
            self._store_verification(channel, record.record_id, verification)
            if channel == "standalone":
                summary["standalone"].append(record.record_id)
            else:
                summary["built"].append(record.record_id)
            summary["verified"].append(record.record_id)
            if not verification.ok:
                raise RuntimeError(
                    f"Legacy product verification failed for {record.record_id}: "
                    f"{[c.detail for c in verification.failures]}"
                )
        self._save_state("LEGACY_SET_COMPLETE")
        return summary

    # --------------------------------------------------------------- receipt
    def _publish_records(self) -> list[RecordSpec]:
        return [r for r in self.config.records if r.role == RecordRole.PUBLISH]

    def _all_products_confirmed(self) -> bool:
        for record in self._publish_records():
            for channel in ("new", "legacy"):
                key = self._product_key(channel, record.record_id)
                info = self.state["products"].get(key)
                if not info or not info.get("ok"):
                    return False
                path = Path(info["path"])
                if not path.exists() or path.stat().st_size < 132:
                    return False
                if sha256_file(path) != info["sha256"]:
                    return False
        return True

    def issue_receipt(self) -> dict[str, Any]:
        if self.receipt_path.exists():
            receipt = json.loads(self.receipt_path.read_text(encoding="utf-8"))
            self.state["receipt_id"] = receipt["receipt_id"]
            self._save_state("RECEIPT_ISSUED")
            return receipt
        if not self._all_products_confirmed():
            raise RuntimeError(
                "Cannot issue success receipt: both export sets are not fully "
                "built and verified"
            )

        publish_ids = [r.record_id for r in self._publish_records()]
        new_products = []
        legacy_products = []
        fingerprint_material = [self.config.batch_id]
        for rid in publish_ids:
            for channel, bucket in (("new", new_products), ("legacy", legacy_products)):
                key = self._product_key(channel, rid)
                info = self.state["products"][key]
                bucket.append({
                    "record_id": rid,
                    "channel": channel,
                    "path": _rel(Path(info["path"]), self.root),
                    "sha256": info["sha256"],
                    "bytes": Path(info["path"]).stat().st_size,
                    "verification_ok": info["ok"],
                })
                fingerprint_material.append(f"{key}:{info['sha256']}")
        receipt_id = "RCP-" + hashlib.sha256(
            "|".join(fingerprint_material).encode("utf-8")
        ).hexdigest()[:16]

        blocked = [
            {
                "delivery_id": gid,
                "reason": gate.reason,
                "publishable_joint": gate.publishable_joint,
                "segment_ids": gate.segment_ids,
                "standalone_archives": [
                    _rel(self.standalone_dir / f"{rid}.segment.legacy.dcm", self.root)
                    for rid in gate.segment_ids
                    if (self.standalone_dir / f"{rid}.segment.legacy.dcm").exists()
                ],
            }
            for gid, gate in self.gates.items()
            if not gate.publishable_joint
        ]
        insufficient = [
            {
                "record_id": r.record_id,
                "reason": r.license_reason,
                "original_path": _rel(self.source_path(r.record_id), self.root),
                "source_sha256": self.state["source_hashes"].get(r.record_id),
            }
            for r in self.config.records
            if r.role == RecordRole.INSUFFICIENT_LICENSE
        ]
        untouched = [
            {
                "record_id": r.record_id,
                "original_path": _rel(self.source_path(r.record_id), self.root),
                "source_sha256": self.state["source_hashes"].get(r.record_id),
            }
            for r in self.config.records
            if r.role == RecordRole.UNTOUCHED
        ]

        receipt = {
            "receipt_id": receipt_id,
            "batch_id": self.config.batch_id,
            "title": self.config.title,
            "issued_at": _now_iso(),
            "status": "SUCCESS",
            "rule": "one receipt only after BOTH export sets of the publish scope are fully verified",
            "export_sets": {
                "new_standard": {"count": len(new_products), "products": new_products},
                "legacy_terminal": {"count": len(legacy_products), "products": legacy_products},
            },
            "certified_record_ids": publish_ids,
            "blocked_deliveries": blocked,
            "insufficient_license_records": insufficient,
            "untouched_records": untouched,
            "single_receipt": True,
        }
        self.receipt_path.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.state["receipt_id"] = receipt_id
        self._write_report(receipt)
        self._update_index_products()
        self._save_state("RECEIPT_ISSUED")
        return receipt

    def _update_index_products(self) -> None:
        index = self.query_all()
        for entry in index["records"]:
            rid = entry["record_id"]
            for key, info in self.state["products"].items():
                if info["record_id"] != rid:
                    continue
                entry.setdefault("products", {})[info["channel"]] = {
                    "path": _rel(Path(info["path"]), self.root),
                    "sha256": info["sha256"],
                    "ok": info["ok"],
                }
        self._write_index(index["records"])

    def _write_report(self, receipt: dict[str, Any]) -> None:
        report = {
            "batch_id": self.config.batch_id,
            "generated_at": _now_iso(),
            "receipt_id": receipt["receipt_id"],
            "gates": [self._gate_dict(g) for g in self.gates.values()],
            "records": [],
            "verifications": [
                v.to_dict() for v in self.verifications.values()
            ],
        }
        for rid, plan in self.plans.items():
            report["records"].append({
                "record_id": rid,
                "role": self.config.record(rid).role.value,
                "status": plan.status,
                "notes": plan.notes,
                "reconciliation": (
                    {
                        "physical_object_id": plan.reconciliation.physical_object_id,
                        "common_codes": sorted(plan.reconciliation.common_codes),
                        "code": plan.reconciliation.code,
                        "rationale": plan.reconciliation.rationale,
                    }
                    if plan.reconciliation else None
                ),
                "decisions": [
                    {
                        "segment_id": d.segment_id,
                        "vendor": d.segment.vendor,
                        "creator": d.segment.creator,
                        "control_read": d.control_read,
                        "approved": sorted(d.approved),
                        "source_code_read": d.source_code_read,
                        "chosen_code": d.chosen_code,
                        "creator_matches_source": d.creator_matches_source,
                        "basis": d.basis,
                        "warnings": d.warnings,
                    }
                    for d in plan.decisions
                ],
                "legacy_edits": [
                    {"path": [
                        s if isinstance(s, int) else [s[0], s[1]] for s in e.path
                    ], "vr": e.vr, "value": e.value, "kind": e.kind, "reason": e.reason}
                    for e in plan.legacy_edits
                ],
            })
        self.report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    # --------------------------------------------------------------- run flow
    def run(self, fault_after: str | None = None) -> dict[str, Any]:
        self.ingest()
        self._build_plans()
        self.build_new_set()
        if fault_after == "new":
            self.state["interruption"] = {
                "after": "new_set",
                "at": _now_iso(),
                "completed_product_keys": list(self.state["products"].keys()),
                "reason": "simulated archive interruption after new export set",
            }
            self._save_state("INTERRUPTED")
            raise MigrationInterrupted("new", self.state_path)
        self.build_legacy_set()
        receipt = self.issue_receipt()
        return receipt

    def resume(self) -> dict[str, Any]:
        """Resume from checkpoint and complete both sets + one receipt."""
        self.ingest()
        self._build_plans()
        self.build_new_set()
        self.build_legacy_set()
        receipt = self.issue_receipt()
        return receipt

    def verify_all_artifacts(self) -> dict[str, Any]:
        """Re-run verification over every product recorded in state/report."""
        self._build_plans()
        results = {"new": [], "legacy": [], "standalone": []}
        for record in self.config.records:
            plan = self.plans.get(record.record_id)
            if plan is None:
                continue
            expectations = self.expectations.get(record.record_id, [])
            if record.role in (RecordRole.PUBLISH, RecordRole.BLOCKED_DELIVERY):
                channel = "new"
                path = self.new_dir / f"{record.record_id}.new.dcm"
                if path.exists():
                    v = verify_new_product(
                        record_id=record.record_id, product_path=path,
                        config=self.config, plan=plan, sha256=sha256_file(path),
                    )
                    results["new"].append(v.to_dict())
            if record.role == RecordRole.PUBLISH:
                path = self.legacy_dir / f"{record.record_id}.legacy.dcm"
                if path.exists():
                    v = verify_legacy_product(
                        channel="legacy", record_id=record.record_id,
                        source_path=self.source_path(record.record_id),
                        product_path=path, plan=plan, vr_hints=self.vr_hints,
                        expectations=expectations, sha256=sha256_file(path),
                    )
                    results["legacy"].append(v.to_dict())
            elif record.role == RecordRole.BLOCKED_DELIVERY:
                path = self.standalone_dir / f"{record.record_id}.segment.legacy.dcm"
                if path.exists():
                    v = verify_legacy_product(
                        channel="standalone", record_id=record.record_id,
                        source_path=self.source_path(record.record_id),
                        product_path=path, plan=plan, vr_hints=self.vr_hints,
                        expectations=expectations, sha256=sha256_file(path),
                    )
                    results["standalone"].append(v.to_dict())
        return results
