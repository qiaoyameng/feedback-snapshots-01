"""BatchFlow orchestrator: intake, coverage, assembly, delivery, recovery."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable

from .audit import run_audit
from .journal import EventLog, ResourceLedger
from .legacy import LegacyIntake
from .manifest import Manifest, load_manifest
from .model import (
    SCHEMA_CHECKPOINT,
    SCHEMA_DELIVERY_LIST,
    STATE_COMPLETE,
    STATE_DELIVERED,
    STATE_DISPATCHING,
    STATE_WAITING,
    BatchSpec,
    BatchFlowError,
    CrashSimulated,
    IngestResult,
    PageData,
    RecoveryReport,
    atomic_write_json,
    page_key,
    read_json,
    sha256_bytes,
    utc_now_iso,
)
from .pages import PageStore, extract_page_data
from .receiver import FileReceiver
from .reports import (
    write_coverage_report,
    write_delivery_list_markdown,
    write_status_report,
)

FaultHook = Callable[[str, dict[str, Any]], None]


class BatchFlow:
    """Coordinate page intake, batch coverage, bounded resources and delivery.

    Parameters
    ----------
    workdir:
        Durable working directory for checkpoint, logs, spilled pages, batch
        artifacts and the delivery list.
    inbox:
        Optional intake directory that supplies the manifest and arriving XLS
        pages.
    receiver_dir:
        Root of the downstream receiving station.  Defaults to
        ``<workdir>/receiver``.
    manifest:
        Manifest source (``Manifest``, dict, list or path).  When omitted the
        manifest is auto-discovered in ``inbox``.
    resident_limit:
        Maximum number of complete parsed pages held in the page cache.
    fault_hook:
        Optional callable ``(point, context)`` used by tests/CLI to emulate a
        crash at ``before_receiver_accept`` or ``after_receiver_accept``.
    auto_deliver:
        When true (default), every ingestion pumps newly complete batches.
    """

    def __init__(self, workdir: str | Path, *, inbox: str | Path | None = None,
                 receiver_dir: str | Path | None = None,
                 manifest: Any = None,
                 resident_limit: int = 3,
                 fault_hook: FaultHook | None = None,
                 auto_deliver: bool = True):
        self.workdir = Path(workdir)
        self.inbox = Path(inbox) if inbox is not None else None
        self.receiver_dir = Path(receiver_dir) if receiver_dir is not None else self.workdir / "receiver"
        self.resident_limit = int(resident_limit)
        self.fault_hook = fault_hook
        self.auto_deliver = auto_deliver

        self.state_dir = self.workdir / "state"
        self.logs_dir = self.workdir / "logs"
        self.pages_dir = self.workdir / "pages"
        self.artifacts_dir = self.workdir / "artifacts" / "batches"
        self.outbox_dir = self.workdir / "outbox" / "dispatches"
        self.reports_dir = self.workdir / "reports"
        for directory in (
            self.state_dir, self.logs_dir, self.pages_dir, self.artifacts_dir,
            self.outbox_dir, self.reports_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.events = EventLog(self.logs_dir / "events.jsonl")
        self.resources = ResourceLedger(
            self.logs_dir / "resources.jsonl",
            self.workdir / "resource_report.json",
            resident_limit=self.resident_limit,
        )
        self.pages = PageStore(
            self.pages_dir, resident_limit=self.resident_limit, ledger=self.resources
        )
        self.receiver = FileReceiver(self.receiver_dir)
        self.legacy = LegacyIntake(self.workdir)

        self.checkpoint_path = self.state_dir / "checkpoint.json"
        self.delivery_list_path = self.workdir / "delivery_manifest.json"

        self.manifest: Manifest = self._load_manifest(manifest)
        self.state: dict[str, Any] = self._load_checkpoint()
        self.deliveries: dict[str, dict[str, Any]] = self._load_delivery_list()

        self.events.emit(
            "flow_opened",
            workdir=str(self.workdir),
            receiver=str(self.receiver_dir),
            manifest=self.manifest.source,
            batches=len(self.manifest.specs),
            resident_limit=self.resident_limit,
        )

    # ------------------------------------------------------------------ setup
    def _load_manifest(self, manifest: Any) -> Manifest:
        if isinstance(manifest, Manifest):
            return manifest
        return load_manifest(manifest, inbox=self.inbox)

    def load_manifest(self, source: Any = None) -> Manifest:
        self.manifest = self._load_manifest(source if source is not None else None)
        self.state["manifest"] = {
            "source": self.manifest.source,
            "loaded_at": utc_now_iso(),
            "specs": [spec.to_dict() for spec in self.manifest.specs],
        }
        self._save_state()
        return self.manifest

    def add_batch(self, spec: BatchSpec | dict[str, Any]) -> BatchSpec:
        batch_spec = spec if isinstance(spec, BatchSpec) else BatchSpec.from_dict(spec)
        self.manifest.add(batch_spec)
        self._batch_state(batch_spec.batch_id)
        self._save_state()
        self.events.emit("batch_declared", batch_id=batch_spec.batch_id,
                         pages=batch_spec.pages, resend=batch_spec.resend)
        return batch_spec

    def _default_state(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_CHECKPOINT,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "manifest": {
                "source": self.manifest.source,
                "loaded_at": utc_now_iso(),
                "specs": [spec.to_dict() for spec in self.manifest.specs],
            },
            "pages": {},
            "batches": {},
            "sources": {},
            "legacy": [],
            "counters": {"dispatches": 0},
        }

    def _load_checkpoint(self) -> dict[str, Any]:
        data = read_json(self.checkpoint_path)
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_CHECKPOINT:
            return self._default_state()
        data.setdefault("pages", {})
        data.setdefault("batches", {})
        data.setdefault("sources", {})
        data.setdefault("legacy", [])
        data.setdefault("counters", {"dispatches": 0})
        return data

    def _save_state(self) -> None:
        self.state["updated_at"] = utc_now_iso()
        atomic_write_json(self.checkpoint_path, self.state)

    def _load_delivery_list(self) -> dict[str, dict[str, Any]]:
        data = read_json(self.delivery_list_path, default={})
        deliveries = {}
        if isinstance(data, dict):
            for entry in data.get("deliveries", []):
                if isinstance(entry, dict) and entry.get("batch_id"):
                    deliveries[str(entry["batch_id"])] = entry
        return deliveries

    def _save_delivery_list(self) -> None:
        payload = {
            "schema": SCHEMA_DELIVERY_LIST,
            "updated_at": utc_now_iso(),
            "deliveries": [self.deliveries[bid] for bid in self._delivery_order()],
        }
        atomic_write_json(self.delivery_list_path, payload)

    def _delivery_order(self) -> list[str]:
        ordered = [spec.batch_id for spec in self.manifest.specs if spec.batch_id in self.deliveries]
        for batch_id in self.deliveries:
            if batch_id not in ordered:
                ordered.append(batch_id)
        return ordered

    def _fault(self, point: str, context: dict[str, Any]) -> None:
        if self.fault_hook is None:
            return
        self.fault_hook(point, context)

    # ------------------------------------------------------------- intake API
    def ingest_file(self, source: str | Path, *, page_no: Any = None,
                     batch_id: str | None = None, sidecar: dict[str, Any] | str | Path | None = None,
                     force_legacy: bool = False,
                     source_name: str | None = None) -> IngestResult:
        path = Path(source)
        data = path.read_bytes()
        name = source_name or path.name
        sidecar_data = self._load_sidecar(path, sidecar)
        if page_no is None:
            page_no = self._sidecar_value(sidecar_data, ("page_no", "page_number", "page", "工作页原号", "页号"))
        if batch_id is None:
            batch_id = self._sidecar_value(sidecar_data, ("batch_id", "batch", "批号", "批次号"))

        checksum = sha256_bytes(data)
        resolved = str(path.resolve())
        prior = self.state["sources"].get(resolved)
        if prior is not None and prior.get("sha256") == checksum:
            return IngestResult(
                kind="duplicate", source=name,
                page_key=prior.get("page_key"), page_no=prior.get("page_no"),
                batches=prior.get("batches", []),
                legacy_order_id=prior.get("legacy_order_id"),
                duplicate=True,
                detail={"reason": "source-already-ingested", "source_path": resolved},
            )

        page = extract_page_data(
            data, source_name=name, hint_page_no=page_no, sidecar=sidecar_data
        )
        page.source_path = resolved

        return self._ingest_page_object(
            page, data=data, source_path=resolved, batch_id=batch_id,
            force_legacy=force_legacy,
        )

    def ingest_bytes(self, data: bytes, source_name: str, *, page_no: Any = None,
                      batch_id: str | None = None,
                      sidecar: dict[str, Any] | None = None,
                      force_legacy: bool = False) -> IngestResult:
        page = extract_page_data(
            data, source_name=source_name, hint_page_no=page_no, sidecar=sidecar
        )
        return self._ingest_page_object(
            page, data=data, source_path=None, batch_id=batch_id, force_legacy=force_legacy
        )

    def ingest_rows(self, page_no: Any, rows: list[list[Any]], *,
                    source_name: str | None = None,
                    batch_id: str | None = None,
                    sheet_names: list[str] | None = None) -> IngestResult:
        payload = {"rows": rows}
        checksum = sha256_bytes(__import__("json").dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        page = PageData(
            page_no=page_no,
            page_key=page_key(page_no),
            source_name=source_name or "rows-page-%s.json" % page_key(page_no),
            sha256=checksum,
            size=len(rows),
            rows=rows,
            nrows=len(rows),
            ncols=max((len(row) for row in rows), default=0),
            identity_source="api-rows",
            arrived_at=utc_now_iso(),
            sheet_names=sheet_names or ["ApiPage"],
        )
        return self._ingest_page_object(page, data=None, source_path=None, batch_id=batch_id)

    def scan_inbox(self, inbox: str | Path | None = None) -> list[IngestResult]:
        directory = Path(inbox) if inbox is not None else self.inbox
        if directory is None:
            raise BatchFlowConfigurationError("No inbox directory configured")
        if not directory.is_dir():
            raise FileNotFoundError("Inbox directory does not exist: %s" % directory)
        results: list[IngestResult] = []
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if not path.is_file():
                continue
            if path.suffix.lower() != ".xls":
                continue
            results.append(self.ingest_file(path))
        return results

    def run(self, inbox: str | Path | None = None) -> list[IngestResult]:
        """One collection pass over the inbox (ingest plus auto-delivery)."""
        return self.scan_inbox(inbox)

    def collect(self, inbox: str | Path | None = None) -> dict[str, Any]:
        recovery = self.recover()
        results = self.scan_inbox(inbox)
        recovery_after = self.recover()
        return {
            "ingested": [result.to_dict() for result in results],
            "recovery_before": recovery.to_dict(),
            "recovery_after": recovery_after.to_dict(),
            "status": self.status(),
            "audit": self.audit(),
        }

    @staticmethod
    def _load_sidecar(path: Path, sidecar: Any) -> dict[str, Any]:
        if isinstance(sidecar, dict):
            return sidecar
        if isinstance(sidecar, (str, Path)):
            data = read_json(sidecar, default={})
            return data if isinstance(data, dict) else {}
        for candidate in (path.with_suffix(".json"), Path(str(path) + ".json")):
            if candidate.is_file():
                data = read_json(candidate, default={})
                if isinstance(data, dict):
                    return data
        return {}

    @staticmethod
    def _sidecar_value(sidecar: dict[str, Any], keys: tuple[str, ...]) -> Any:
        folded = {str(key).strip().casefold(): value for key, value in sidecar.items()}
        for key in keys:
            value = folded.get(key.casefold())
            if value is not None and str(value).strip() != "":
                return value
        return None

    def _ingest_page_object(self, page: PageData, *, data: bytes | None,
                            source_path: str | None, batch_id: str | None,
                            force_legacy: bool) -> IngestResult:
        matching = self._resolve_batch_owners(page, batch_id)

        if force_legacy or not matching:
            return self._route_legacy(page, data=data, source_path=source_path,
                                      reason=("forced-legacy" if force_legacy
                                              else "no-manifest-batch-requires-page"))

        if data is not None:
            self.pages.save_original(page.page_key, page.source_name, data)
        self.pages.put(page)
        self.state["pages"][page.page_key] = page.to_dict(include_rows=False)

        affected: list[str] = []
        delivered: list[str] = []
        for owner in matching:
            batch_state = self._batch_state(owner)
            spec = self.manifest.get(owner)
            if spec is not None:
                batch_state["spec"] = spec.to_dict()
            arrivals = batch_state.setdefault("page_arrivals", [])
            arrivals.append({
                "page_key": page.page_key,
                "page_no": page.page_no,
                "source_name": page.source_name,
                "sha256": page.sha256,
                "arrived_at": page.arrived_at,
                "identity_source": page.identity_source,
            })
            coverage = self.coverage(owner)
            batch_state["missing_pages"] = coverage["missing_pages"]
            if batch_state["state"] == STATE_WAITING and coverage["complete"]:
                batch_state["state"] = STATE_COMPLETE
            affected.append(owner)

        intake_receipt = self.pages.write_intake_receipt(
            page, batches=affected, source_path=source_path
        )
        source_key = source_path or "bytes:%s" % page.sha256
        self.state["sources"][source_key] = {
            "sha256": page.sha256,
            "size": page.size,
            "ingested_at": utc_now_iso(),
            "page_key": page.page_key,
            "page_no": page.page_no,
            "kind": "batch-page",
            "batches": affected,
            "source_name": page.source_name,
        }
        self._save_state()
        self.events.emit(
            "page_received",
            page_key=page.page_key,
            page_no=page.page_no,
            source_name=page.source_name,
            sha256=page.sha256,
            identity_source=page.identity_source,
            batches=affected,
            intake_receipt_id=intake_receipt["receipt_id"],
            resident=self.pages.resident_count,
            peak=self.pages.peak_resident,
        )
        self.resources.snapshot(
            event="ingest-snapshot", resident_complete_pages=self.pages.resident_count,
            peak_resident=self.pages.peak_resident, spilled_pages=self.pages.spilled_count,
        )

        if self.auto_deliver:
            outcomes = self.pump()
            delivered = [receipt["batch_id"] for receipt in outcomes if receipt]

        return IngestResult(
            kind="batch-page", source=page.source_name, page_key=page.page_key,
            page_no=page.page_no, batches=affected, delivered=delivered,
            detail={"identity_source": page.identity_source, "rows": page.nrows},
        )

    def _resolve_batch_owners(self, page: PageData, batch_id: str | None) -> list[str]:
        owners: list[str] = []
        if page.page_key:
            owners = list(self.manifest.page_to_batches.get(page.page_key, []))
        if batch_id:
            spec = self.manifest.get(batch_id)
            if spec is not None:
                owners = [batch_id] + [owner for owner in owners if owner != batch_id]
            else:
                self._ensure_ad_hoc_batch(batch_id, page.page_no)
                owners = [batch_id]
        return owners

    def _ensure_ad_hoc_batch(self, batch_id: str, page_no: Any) -> None:
        if batch_id in self.manifest.by_id:
            return
        spec = BatchSpec(batch_id=batch_id, pages=[page_no] if page_no is not None else [],
                         source="ingest-hint")
        self.manifest.add(spec)
        self._batch_state(batch_id)

    def _route_legacy(self, page: PageData, *, data: bytes | None,
                      source_path: str | None, reason: str) -> IngestResult:
        if source_path and Path(source_path).exists():
            legacy_record = self.legacy.receive_file(
                source_path, reason=reason, extracted_rows=page.rows,
                source_sha256=page.sha256,
            )
        elif data is not None:
            upload_dir = self.legacy.legacy_dir / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            upload_path = upload_dir / safe_filename(page.source_name)
            upload_path.write_bytes(data)
            legacy_record = self.legacy.receive_file(
                upload_path, reason=reason, extracted_rows=page.rows,
                source_sha256=page.sha256,
            )
        else:
            legacy_record = self.legacy.receive_page_data(page, reason=reason)
        order_id = legacy_record["order_id"]
        self.state["legacy"].append({
            "order_id": order_id,
            "source_name": page.source_name,
            "sha256": page.sha256,
            "received_at": legacy_record["received_at"],
            "reason": reason,
        })
        self.state["sources"][source_path or "bytes:%s" % page.sha256] = {
            "sha256": page.sha256,
            "size": page.size,
            "ingested_at": utc_now_iso(),
            "kind": "legacy",
            "legacy_order_id": order_id,
            "source_name": page.source_name,
        }
        self._save_state()
        self.events.emit(
            "legacy_intake", order_id=order_id, source_name=page.source_name,
            sha256=page.sha256, reason=reason,
            sheet_names=page.sheet_names,
        )
        self._write_reports()
        return IngestResult(
            kind="legacy", source=page.source_name, page_key=page.page_key or None,
            page_no=page.page_no, legacy_order_id=order_id,
            detail={"reason": reason, "routed_via": "xlrd.open_workbook"},
        )

    # ------------------------------------------------------------- coverage
    def coverage(self, batch_id: str) -> dict[str, Any]:
        batch_state = self.state["batches"].get(batch_id, {})
        spec = self.manifest.get(batch_id)
        if spec is None:
            spec = BatchSpec.from_dict(batch_state.get("spec", {"batch_id": batch_id, "pages": []}))
        pages_view: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        received = 0
        for raw_page, key in zip(spec.pages, spec.page_keys):
            meta = self.state["pages"].get(key)
            if meta is not None:
                received += 1
                pages_view.append({
                    "page_no": raw_page,
                    "page_key": key,
                    "present": True,
                    "source_name": meta.get("source_name"),
                    "sha256": meta.get("sha256"),
                    "identity_source": meta.get("identity_source"),
                    "arrived_at": meta.get("arrived_at"),
                })
            else:
                entry = {"page_no": raw_page, "page_key": key, "present": False}
                pages_view.append(entry)
                missing.append(entry)
        return {
            "batch_id": batch_id,
            "required_pages": list(spec.pages),
            "required_count": len(spec.pages),
            "received_count": received,
            "complete": not missing and bool(spec.pages),
            "pages": pages_view,
            "missing_pages": missing,
            "resend": spec.resend,
            "title": spec.title,
        }

    def missing_pages(self) -> dict[str, list[dict[str, Any]]]:
        return {
            bid: self.coverage(bid)["missing_pages"]
            for bid in self._known_batch_ids()
            if self.coverage(bid)["missing_pages"]
        }

    def answered_batches(self) -> list[str]:
        return [
            bid for bid, entry in self.deliveries.items()
            if (entry.get("receipt") or {}).get("receipt_id")
            or self.receiver.query(bid) is not None
        ]

    def _known_batch_ids(self) -> list[str]:
        ids = list(self.manifest.batch_ids())
        for bid in self.state["batches"]:
            if bid not in ids:
                ids.append(bid)
        return ids

    def _batch_state(self, batch_id: str) -> dict[str, Any]:
        batch_state = self.state["batches"].get(batch_id)
        if batch_state is None:
            spec = self.manifest.get(batch_id)
            batch_state = {
                "batch_id": batch_id,
                "spec": spec.to_dict() if spec is not None else {
                    "batch_id": batch_id, "pages": [], "page_keys": [], "resend": False,
                },
                "state": STATE_WAITING,
                "page_arrivals": [],
                "missing_pages": [],
                "attempts": [],
                "current_dispatch_id": None,
                "artifact_dir": None,
                "digest": None,
                "delivery": None,
                "created_at": utc_now_iso(),
                "updated_at": utc_now_iso(),
            }
            self.state["batches"][batch_id] = batch_state
        return batch_state

    # ------------------------------------------------------------- assembly
    def _artifact_dir(self, batch_id: str) -> Path:
        from .model import safe_name

        return self.artifacts_dir / safe_name(batch_id, "batch")

    def _build_artifact(self, batch_id: str, coverage: dict[str, Any]) -> dict[str, Any]:
        batch_state = self._batch_state(batch_id)
        artifact_dir = self._artifact_dir(batch_id)
        bundle_path = artifact_dir / "bundle.json"
        fingerprint = self._page_fingerprint(coverage)
        cached_digest = batch_state.get("digest")
        if (bundle_path.exists() and cached_digest
                and batch_state.get("page_fingerprint") == fingerprint
                and sha256_file_local(bundle_path) == cached_digest):
            return {"dir": artifact_dir, "bundle": bundle_path, "digest": cached_digest}

        if artifact_dir.exists():
            shutil.rmtree(artifact_dir)
        origin_dir = artifact_dir / "origin"
        origin_dir.mkdir(parents=True, exist_ok=True)

        spec = self.manifest.get(batch_id) or BatchSpec.from_dict(batch_state["spec"])
        envelope = {
            "schema": "batchflow.batch-bundle/1",
            "batch_id": batch_id,
            "title": spec.title,
            "resend": bool(spec.resend),
            "created_at": utc_now_iso(),
            "page_count": coverage["required_count"],
            "required_pages": list(spec.pages),
            "coverage": [
                {
                    "page_no": item["page_no"],
                    "page_key": item["page_key"],
                    "source_name": item.get("source_name"),
                    "sha256": item.get("sha256"),
                }
                for item in coverage["pages"]
            ],
            "pages": [],
            "origin": [],
        }

        import json

        header = {
            "schema": envelope["schema"],
            "batch_id": batch_id,
            "title": spec.title,
            "resend": bool(spec.resend),
            "created_at": envelope["created_at"],
            "page_count": coverage["required_count"],
            "required_pages": list(spec.pages),
            "coverage": envelope["coverage"],
        }
        origins: list[dict[str, Any]] = []
        header_text = json.dumps(header, ensure_ascii=False, indent=2)
        if not header_text.endswith("}"):
            raise BatchFlowError("Failed to serialize batch bundle header")
        with open(bundle_path, "w", encoding="utf-8") as handle:
            handle.write(header_text[:-1])
            handle.write(',\n  "pages": [\n')
            for index, item in enumerate(coverage["pages"]):
                page = self.pages.get(item["page_key"])
                page_dict = page.to_dict()
                if index:
                    handle.write(",\n")
                handle.write("    " + json.dumps(page_dict, ensure_ascii=False))
                meta = self.state["pages"].get(item["page_key"], {})
                origin_artifact = meta.get("origin_artifact") or page.origin_artifact
                if origin_artifact:
                    source_origin = self.pages.origin_dir / origin_artifact
                    if source_origin.exists():
                        target_name = "%02d_%s" % (index + 1, safe_filename(page.source_name))
                        shutil.copyfile(source_origin, origin_dir / target_name)
                        origins.append({
                            "page_key": page.page_key,
                            "source_name": page.source_name,
                            "origin_file": "origin/%s" % target_name,
                            "sha256": page.sha256,
                        })
                self.pages.evict(item["page_key"])
            handle.write("\n  ],\n  \"origin\": ")
            handle.write(json.dumps(origins, ensure_ascii=False, indent=2))
            handle.write("\n}\n")

        digest = sha256_file_local(bundle_path)
        batch_state["artifact_dir"] = str(artifact_dir)
        batch_state["digest"] = digest
        batch_state["page_fingerprint"] = fingerprint
        self._save_state()
        self.events.emit(
            "batch_artifact_built", batch_id=batch_id, digest=digest,
            pages=coverage["required_count"], artifact_dir=str(artifact_dir),
        )
        return {"dir": artifact_dir, "bundle": bundle_path, "digest": digest}

    # ------------------------------------------------------------- delivery
    def pump(self) -> list[dict[str, Any] | None]:
        outcomes: list[dict[str, Any] | None] = []
        for batch_id in self._known_batch_ids():
            batch_state = self.state["batches"].get(batch_id)
            if batch_state is None:
                continue
            state = batch_state.get("state")
            coverage = self.coverage(batch_id)
            if state in (STATE_WAITING, STATE_COMPLETE):
                if coverage["complete"]:
                    if state == STATE_WAITING:
                        batch_state["state"] = STATE_COMPLETE
                        self._save_state()
                    outcomes.append(self._deliver_batch(batch_id))
            elif state == STATE_DELIVERED:
                spec = self.manifest.get(batch_id)
                if spec is not None and spec.resend and self._content_changed_since_delivery(batch_id):
                    outcomes.append(self._deliver_batch(batch_id, resend=True))
        self._write_reports()
        return outcomes

    def _content_changed_since_delivery(self, batch_id: str) -> bool:
        batch_state = self.state["batches"].get(batch_id, {})
        coverage = self.coverage(batch_id)
        return self._page_fingerprint(coverage) != batch_state.get("page_fingerprint")

    @staticmethod
    def _page_fingerprint(coverage: dict[str, Any]) -> dict[str, str]:
        return {
            item["page_key"]: str(item.get("sha256") or "")
            for item in coverage["pages"] if item.get("present")
        }

    def resend_batch(self, batch_id: str) -> dict[str, Any] | None:
        coverage = self.coverage(batch_id)
        if not coverage["complete"]:
            return None
        return self._deliver_batch(batch_id, resend=True)

    def _deliver_batch(self, batch_id: str, *, resend: bool = False) -> dict[str, Any] | None:
        batch_state = self._batch_state(batch_id)
        coverage = self.coverage(batch_id)
        if not coverage["complete"]:
            return None
        if batch_state["state"] == STATE_DELIVERED and not resend:
            return (self.deliveries.get(batch_id) or {}).get("receipt")

        artifact = self._build_artifact(batch_id, coverage)
        attempt_number = len(batch_state.get("attempts", [])) + 1
        dispatch_id = "d-%s-%03d-%s" % (
            safe_filename(batch_id, "batch")[:40], attempt_number, __import__("uuid").uuid4().hex[:8]
        )
        attempt_record = {
            "dispatch_id": dispatch_id,
            "batch_id": batch_id,
            "attempt": attempt_number,
            "started_at": utc_now_iso(),
            "state": STATE_DISPATCHING,
            "digest": artifact["digest"],
            "artifact_dir": str(artifact["dir"]),
            "resend": resend or coverage.get("resend", False),
        }
        batch_state.setdefault("attempts", []).append(attempt_record)
        batch_state["state"] = STATE_DISPATCHING
        batch_state["current_dispatch_id"] = dispatch_id
        batch_state["digest"] = artifact["digest"]
        batch_state["artifact_dir"] = str(artifact["dir"])
        self._write_dispatch_record(attempt_record, "dispatched_unconfirmed")
        self._save_state()
        self.events.emit(
            "dispatch_started", batch_id=batch_id, dispatch_id=dispatch_id,
            attempt=attempt_number, digest=artifact["digest"], resend=attempt_record["resend"],
        )

        self._fault("before_receiver_accept", {
            "batch_id": batch_id, "dispatch_id": dispatch_id, "attempt": attempt_number,
        })

        try:
            receipt = self.receiver.receive(
                artifact["dir"], batch_id=batch_id, digest=artifact["digest"],
                dispatch_id=dispatch_id, resend=attempt_record["resend"],
                page_count=coverage["required_count"],
            )
        except CrashSimulated:
            raise
        except Exception as exc:  # downstream unreachable / malformed package
            attempt_record["state"] = "failed"
            attempt_record["ended_at"] = utc_now_iso()
            attempt_record["error"] = str(exc)
            self._write_dispatch_record(attempt_record, "failed")
            self._save_state()
            self.events.emit("dispatch_failed", batch_id=batch_id,
                            dispatch_id=dispatch_id, error=str(exc))
            return None

        self._fault("after_receiver_accept", {
            "batch_id": batch_id, "dispatch_id": dispatch_id, "attempt": attempt_number,
            "receipt_id": receipt.receipt_id,
        })

        attempt_record["state"] = "accepted"
        attempt_record["ended_at"] = utc_now_iso()
        attempt_record["receipt_id"] = receipt.receipt_id
        self._commit_delivery(batch_id, receipt.to_dict(), attempt_record, adopted=False,
                              coverage=coverage)
        return receipt.to_dict()

    def _commit_delivery(self, batch_id: str, receipt: dict[str, Any],
                         attempt_record: dict[str, Any], *, adopted: bool,
                         coverage: dict[str, Any] | None = None) -> None:
        batch_state = self._batch_state(batch_id)
        now = utc_now_iso()
        existing = self.deliveries.get(batch_id)
        entry = existing or {"batch_id": batch_id, "first_delivered_at": now,
                             "attempt_history": []}
        entry.update({
            "state": STATE_DELIVERED,
            "dispatch_id": attempt_record.get("dispatch_id"),
            "attempts": len(batch_state.get("attempts", [])),
            "digest": receipt.get("digest"),
            "package": receipt.get("package_path") or batch_state.get("artifact_dir"),
            "receipt": receipt,
            "resend": bool(attempt_record.get("resend") or (coverage or {}).get("resend")),
            "last_delivered_at": now,
            "origin_manifest": self.manifest.source,
        })
        entry.setdefault("first_delivered_at", now)
        entry["attempt_history"].append({
            "dispatch_id": attempt_record.get("dispatch_id"),
            "attempt": attempt_record.get("attempt"),
            "at": now,
            "outcome": "adopted-receipt" if adopted else (
                "duplicate-receipt" if receipt.get("duplicate") else "accepted"),
            "receipt_id": receipt.get("receipt_id"),
        })
        if coverage is not None:
            entry["coverage"] = {
                "required_count": coverage["required_count"],
                "received_count": coverage["received_count"],
                "missing_pages": coverage["missing_pages"],
            }
        fingerprint = self._page_fingerprint(coverage) if coverage is not None else \
            batch_state.get("page_fingerprint")
        if fingerprint:
            entry["page_fingerprint"] = fingerprint
            batch_state["page_fingerprint"] = fingerprint
        self.deliveries[batch_id] = entry

        batch_state["state"] = STATE_DELIVERED
        batch_state["delivery"] = {
            "dispatch_id": entry["dispatch_id"],
            "receipt_id": receipt.get("receipt_id"),
            "digest": receipt.get("digest"),
            "delivered_at": now,
            "adopted": adopted,
        }
        self._write_dispatch_record(attempt_record, "accepted" if not adopted else "adopted")
        self._save_delivery_list()
        self._save_state()
        self.events.emit(
            "recovery_adopted" if adopted else "batch_delivered",
            batch_id=batch_id,
            dispatch_id=attempt_record.get("dispatch_id"),
            receipt_id=receipt.get("receipt_id"),
            digest=receipt.get("digest"),
            duplicate=bool(receipt.get("duplicate")),
            attempt=attempt_record.get("attempt"),
        )
        self.resources.snapshot(
            event="delivery-snapshot",
            resident_complete_pages=self.pages.resident_count,
            peak_resident=self.pages.peak_resident,
            spilled_pages=self.pages.spilled_count,
            delivered_batches=len(self.deliveries),
        )
        self._write_reports()

    def _write_dispatch_record(self, attempt_record: dict[str, Any], status: str) -> Path:
        dispatch_id = attempt_record["dispatch_id"]
        record = dict(attempt_record)
        record["status"] = status
        record["updated_at"] = utc_now_iso()
        path = self.outbox_dir / ("%s.json" % dispatch_id)
        atomic_write_json(path, record)
        return path

    # ------------------------------------------------------------- recovery
    def recover(self) -> RecoveryReport:
        report = RecoveryReport()
        self.events.emit("recovery_started", deliveries=len(self.deliveries),
                         batches=len(self.state["batches"]))
        report.pages_recovered = self._rescan_page_store()

        for batch_id in self._known_batch_ids():
            batch_state = self.state["batches"].get(batch_id)
            if batch_state is None:
                continue
            state = batch_state.get("state", STATE_WAITING)
            coverage = self.coverage(batch_id)
            receipt = self.receiver.query(batch_id)

            if state == STATE_DELIVERED:
                if receipt is None:
                    report.missing_receipt.append(batch_id)
                    self.events.emit("recovery_missing_receipt", batch_id=batch_id)
                    batch_state["state"] = STATE_COMPLETE
                    self._save_state()
                    outcome = self._deliver_batch(batch_id, resend=True)
                    if outcome:
                        report.resent.append(batch_id)
                elif self._delivery_row_matches(batch_id, receipt):
                    report.already_delivered.append(batch_id)
                else:
                    self._adopt_receipt(batch_id, receipt)
                    report.listing_repaired.append(batch_id)
                continue

            if state == STATE_DISPATCHING:
                if receipt is not None:
                    self._adopt_receipt(batch_id, receipt)
                    report.adopted.append(batch_id)
                else:
                    report.in_doubt_no_receipt.append(batch_id)
                    batch_state["state"] = STATE_COMPLETE
                    self._save_state()
                    outcome = self._deliver_batch(batch_id)
                    if outcome:
                        report.resent.append(batch_id)
                continue

            if coverage["complete"]:
                batch_state["state"] = STATE_COMPLETE
                self._save_state()
                outcome = self._deliver_batch(batch_id)
                if outcome:
                    report.delivered.append(batch_id)
            else:
                report.still_waiting.append({
                    "batch_id": batch_id,
                    "missing": coverage["missing_pages"],
                    "received_count": coverage["received_count"],
                    "required_count": coverage["required_count"],
                })

        for receipt_data in self.receiver.all_receipts():
            batch_id = receipt_data.get("batch_id")
            if batch_id and batch_id not in self.state["batches"]:
                report.unknown_receipts.append(batch_id)
                self.events.emit("recovery_unknown_receipt", batch_id=batch_id)

        self._save_delivery_list()
        self._save_state()
        self._write_reports()
        atomic_write_json(self.reports_dir / "recovery_report.json",
                          {"generated_at": utc_now_iso(), **report.to_dict()})
        self.events.emit(
            "recovery_completed",
            adopted=report.adopted, resent=report.resent, delivered=report.delivered,
            already_delivered=report.already_delivered,
            listing_repaired=report.listing_repaired,
            still_waiting=len(report.still_waiting),
        )
        return report

    def _rescan_page_store(self) -> list[str]:
        recovered: list[str] = []
        for key in self.pages.all_keys():
            if key in self.state["pages"]:
                continue
            page = PageData.from_dict(read_json(self.pages.data_path(key), default={}))
            if not page.page_key:
                continue
            self.state["pages"][key] = page.to_dict(include_rows=False)
            recovered.append(key)
        if recovered:
            self._save_state()
            self.events.emit("pages_recovered_from_spool", page_keys=recovered)
        return recovered

    def _delivery_row_matches(self, batch_id: str, receipt: dict[str, Any]) -> bool:
        entry = self.deliveries.get(batch_id)
        if entry is None:
            return False
        stored_receipt = entry.get("receipt") or {}
        return (
            stored_receipt.get("receipt_id") == receipt.get("receipt_id")
            and entry.get("digest") == receipt.get("digest")
            and entry.get("state") == STATE_DELIVERED
        )

    def _adopt_receipt(self, batch_id: str, receipt: dict[str, Any]) -> None:
        batch_state = self._batch_state(batch_id)
        attempts = batch_state.get("attempts", [])
        attempt_record = None
        for candidate in reversed(attempts):
            if candidate.get("state") == STATE_DISPATCHING or candidate.get("state") == "in_doubt":
                attempt_record = candidate
                break
        if attempt_record is None and attempts:
            attempt_record = attempts[-1]
        if attempt_record is None:
            attempt_record = {
                "dispatch_id": "adopt-%s" % batch_id,
                "attempt": len(attempts) + 1,
                "started_at": receipt.get("accepted_at", utc_now_iso()),
                "state": STATE_DISPATCHING,
                "digest": receipt.get("digest"),
                "resend": receipt.get("resend", False),
            }
            attempts.append(attempt_record)
        attempt_record["state"] = "adopted"
        attempt_record["ended_at"] = utc_now_iso()
        attempt_record["receipt_id"] = receipt.get("receipt_id")
        coverage = self.coverage(batch_id)
        self._commit_delivery(batch_id, receipt, attempt_record, adopted=True, coverage=coverage)

    # ------------------------------------------------------------- views
    def status(self) -> dict[str, Any]:
        batches = []
        counts = {STATE_WAITING: 0, STATE_COMPLETE: 0, STATE_DISPATCHING: 0, STATE_DELIVERED: 0}
        for batch_id in self._known_batch_ids():
            batch_state = self.state["batches"].get(batch_id, {})
            coverage = self.coverage(batch_id)
            state = batch_state.get("state", STATE_WAITING)
            counts[state] = counts.get(state, 0) + 1
            entry = self.deliveries.get(batch_id) or {}
            receipt = entry.get("receipt") or self.receiver.query(batch_id) or {}
            batches.append({
                "batch_id": batch_id,
                "state": state,
                "required_count": coverage["required_count"],
                "received_count": coverage["received_count"],
                "complete": coverage["complete"],
                "missing_pages": coverage["missing_pages"],
                "resend": coverage["resend"],
                "digest": batch_state.get("digest") or entry.get("digest"),
                "receipt": receipt,
                "dispatch_id": batch_state.get("current_dispatch_id") or entry.get("dispatch_id"),
                "attempts": len(batch_state.get("attempts", [])),
            })
        resources = self.resources.snapshot(
            resident_complete_pages=self.pages.resident_count,
            peak_resident=self.pages.peak_resident,
            spilled_pages=self.pages.spilled_count,
        )
        return {
            "workdir": str(self.workdir),
            "receiver": str(self.receiver_dir),
            "manifest_source": self.manifest.source,
            "batches": batches,
            "answered_batches": self.answered_batches(),
            "missing_pages": self.missing_pages(),
            "totals": {
                "batches": len(batches),
                "waiting": counts.get(STATE_WAITING, 0),
                "complete": counts.get(STATE_COMPLETE, 0),
                "dispatching": counts.get(STATE_DISPATCHING, 0),
                "delivered": counts.get(STATE_DELIVERED, 0),
                "legacy": len(self.legacy.ledger()),
                "pages_spooled": self.pages.spilled_count,
            },
            "resources": resources,
            "delivery_list": list(self.deliveries.values()),
        }

    def write_reports(self) -> None:
        self._write_reports()

    def _write_reports(self) -> None:
        status = self.status()
        write_status_report(self.reports_dir, status)
        write_coverage_report(self.reports_dir, {
            batch_id: self.coverage(batch_id) for batch_id in self._known_batch_ids()
        })
        write_delivery_list_markdown(self.reports_dir, list(self.deliveries.values()))

    def audit(self, *, write: bool = True) -> dict[str, Any]:
        report = run_audit(self)
        if write:
            atomic_write_json(self.reports_dir / "audit_report.json", report)
        return report

    def pause(self, reason: str | None = None) -> dict[str, Any]:
        marker = {"paused_at": utc_now_iso(), "reason": reason}
        atomic_write_json(self.state_dir / "pause.json", marker)
        self._save_state()
        self.events.emit("paused", reason=reason)
        return marker

    def resume(self) -> None:
        marker = self.state_dir / "pause.json"
        if marker.exists():
            marker.unlink()
        self.events.emit("resumed")


class BatchFlowConfigurationError(BatchFlowError):
    pass


def safe_filename(value: Any, fallback: str = "item") -> str:
    from .model import safe_name

    return safe_name(value, fallback)


def sha256_file_local(path: str | Path) -> str:
    from .model import sha256_file

    return sha256_file(path)
