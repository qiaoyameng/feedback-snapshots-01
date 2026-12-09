"""Ingestion orchestration and change-scope derivation.

For every uploaded workbook the engine decides whether it is a *full replacement*
or a *detail update* for each ``(supplier, service_day)`` scope, validates the
coverage proof, and derives the four outgoing scopes:

* ``add``       — record present in the new version but absent before;
* ``correct``   — same record id with changed comparable fields (old -> new);
* ``cancel``    — record absent from a proven-complete full replacement within
                   its covered day (e.g. Monday's A);
* ``reject``    — whole batches or rows refused (blank incomplete supplement,
                   tail-total transaction look-alikes, unclassified rows).

A full report only swaps the service days its proof actually covers; other days
(like the original Tuesday C) keep their current edition.  Byte-identical
re-uploads are recognised by fingerprint and never create editions or records.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .coverage import coverage_scope_days
from .model import (
    CANONICAL_FIELD_ORDER,
    canonical_cell_text,
    cell_text,
    jsonable,
    norm_key,
)
from .store import LedgerStore
from .types import ParsedReport, Record
from .xls_reader import parse_report


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Rejection:
    level: str  # batch | row
    target: str
    reason_codes: list[str]
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(asdict(self))


@dataclass
class ScopeItem:
    op: str  # add | correct | cancel | unchanged
    record_id: str
    supplier: str
    service_day: str
    region: str | None = None
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    changed_fields: list[str] = field(default_factory=list)
    source: dict[str, Any] = field(default_factory=dict)
    prior_source: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(asdict(self))


@dataclass
class ScopeResult:
    supplier: str
    service_day: str
    mode: str  # full | detail
    edition_label: str | None
    parent_uid: str | None
    edition_uid: str | None = None
    seq: int | None = None
    items: list[ScopeItem] = field(default_factory=list)
    touched: bool = True
    note: str | None = None

    @property
    def additions(self) -> list[ScopeItem]:
        return [item for item in self.items if item.op == "add"]

    @property
    def corrections(self) -> list[ScopeItem]:
        return [item for item in self.items if item.op == "correct"]

    @property
    def cancellations(self) -> list[ScopeItem]:
        return [item for item in self.items if item.op == "cancel"]

    @property
    def unchanged(self) -> list[ScopeItem]:
        return [item for item in self.items if item.op == "unchanged"]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["additions"] = [item.to_dict() for item in self.additions]
        data["corrections"] = [item.to_dict() for item in self.corrections]
        data["cancellations"] = [item.to_dict() for item in self.cancellations]
        data["unchanged_count"] = len(self.unchanged)
        return jsonable(data)


@dataclass
class BatchOutcome:
    file_name: str
    path: str
    sha256: str
    status: str  # accepted | rejected | duplicate
    supplier: str | None = None
    region: str | None = None
    edition: str | None = None
    batch_id: str | None = None
    report_kind: str = "unknown"
    received_at: str = field(default_factory=utc_now_iso)
    scopes: list[ScopeResult] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    tail_totals: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    duplicate_of: str | None = None
    original_status: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_name": self.file_name,
            "path": self.path,
            "sha256": self.sha256,
            "status": self.status,
            "supplier": self.supplier,
            "region": self.region,
            "edition": self.edition,
            "batch_id": self.batch_id,
            "report_kind": self.report_kind,
            "received_at": self.received_at,
            "scopes": [scope.to_dict() for scope in self.scopes],
            "rejections": [rejection.to_dict() for rejection in self.rejections],
            "coverage": self.coverage,
            "tail_totals": self.tail_totals,
            "warnings": self.warnings,
            "duplicate_of": self.duplicate_of,
            "original_status": self.original_status,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BatchOutcome":
        outcome = cls(
            file_name=data["file_name"], path=data.get("path", ""), sha256=data["sha256"],
            status=data.get("status", "accepted"), supplier=data.get("supplier"),
            region=data.get("region"), edition=data.get("edition"), batch_id=data.get("batch_id"),
            report_kind=data.get("report_kind", "unknown"),
            received_at=data.get("received_at", utc_now_iso()),
            coverage=data.get("coverage", {}), tail_totals=data.get("tail_totals", []),
            warnings=data.get("warnings", []), duplicate_of=data.get("duplicate_of"),
            original_status=data.get("original_status"), error=data.get("error"),
        )
        for scope_data in data.get("scopes", []):
            scope = ScopeResult(
                supplier=scope_data["supplier"], service_day=scope_data["service_day"],
                mode=scope_data["mode"], edition_label=scope_data.get("edition_label"),
                parent_uid=scope_data.get("parent_uid"), edition_uid=scope_data.get("edition_uid"),
                seq=scope_data.get("seq"), touched=scope_data.get("touched", True),
                note=scope_data.get("note"),
            )
            for item_data in scope_data.get("items", []):
                scope.items.append(ScopeItem(**{key: item_data.get(key) for key in (
                    "op", "record_id", "supplier", "service_day", "region", "before", "after",
                    "changed_fields", "source", "prior_source")}))
            outcome.scopes.append(scope)
        for rejection_data in data.get("rejections", []):
            outcome.rejections.append(Rejection(
                level=rejection_data.get("level", "batch"), target=rejection_data.get("target", ""),
                reason_codes=rejection_data.get("reason_codes", []),
                detail=rejection_data.get("detail", ""), evidence=rejection_data.get("evidence", {}),
            ))
        return outcome


@dataclass
class RunReport:
    run_id: str
    started_at: str
    finished_at: str
    state_dir: str
    inbox: str
    outcomes: list[BatchOutcome] = field(default_factory=list)
    published: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, int]:
        accepted = [o for o in self.outcomes if o.status == "accepted"]
        rejected = [o for o in self.outcomes if o.status == "rejected"]
        duplicates = [o for o in self.outcomes if o.status == "duplicate"]
        additions = corrections = cancellations = row_rejections = 0
        for outcome in accepted:
            for scope in outcome.scopes:
                additions += len(scope.additions)
                corrections += len(scope.corrections)
                cancellations += len(scope.cancellations)
            row_rejections += sum(1 for r in outcome.rejections if r.level == "row")
        batch_rejections = len(rejected)
        for outcome in rejected:
            row_rejections += sum(1 for r in outcome.rejections if r.level == "row")
        return {
            "batches_total": len(self.outcomes),
            "batches_accepted": len(accepted),
            "batches_rejected": batch_rejections,
            "batches_duplicate": len(duplicates),
            "additions": additions,
            "corrections": corrections,
            "cancellations": cancellations,
            "batch_rejections": batch_rejections,
            "row_rejections": row_rejections,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "state_dir": self.state_dir,
            "inbox": self.inbox,
            "summary": self.summary(),
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "published": self.published,
        }


def comparable_fields(record: Record) -> dict[str, str]:
    data = {field_name: record.fields.get(field_name) for field_name in CANONICAL_FIELD_ORDER}
    if record.service_day is not None:
        data["service_day"] = record.service_day.isoformat()
    return {field_name: canonical_cell_text(data.get(field_name)) for field_name in CANONICAL_FIELD_ORDER}


def record_source(record: Record) -> dict[str, Any]:
    return {
        "source_file": record.source_file,
        "source_sheet": record.source_sheet,
        "source_row": record.source_row,
        "id_coord": record.coord.label() if record.coord is not None else None,
        "segment_index": record.segment_index,
    }


def stored_source(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_file": row.get("source_file"),
        "source_sheet": row.get("source_sheet"),
        "source_row": row.get("source_row"),
        "id_coord": row.get("id_coord"),
        "segment_index": row.get("segment_index"),
    }


DELETE_OP_TOKENS = {"撤销", "删除", "取消", "作废", "移除", "delete", "cancel", "remove", "tombstone", "void"}


def is_delete_hint(value: Any) -> bool:
    normalized = norm_key(value)
    if normalized in {norm_key(token) for token in DELETE_OP_TOKENS}:
        return True
    return cell_text(value).strip().lower() in DELETE_OP_TOKENS


def tail_row_rejections(report: ParsedReport) -> list[Rejection]:
    rejections: list[Rejection] = []
    for total in report.tail_totals:
        for cell in total.lookalike_cells:
            rejections.append(
                Rejection(
                    level="row",
                    target=cell["coord"],
                    reason_codes=["tail_total_lookalike_string"],
                    detail=(
                        f"尾部总计行 {total.label_coord.label()}（标签“{total.label}”）的 "
                        f"{cell['coord']} 含疑似交易号“{cell['value']}”；该字符串位于总计块，"
                        "按汇总行处理，不得作为实收记录入账。"
                    ),
                    evidence={
                        "tail_label": total.label,
                        "tail_row": total.row_number,
                        "tail_label_coord": total.label_coord.label(),
                        "cell_value": cell["value"],
                        "matches": cell["matches"],
                    },
                )
            )
    for warning in report.warnings:
        rejections.append(
            Rejection(level="row", target="sheet-row", reason_codes=["row_without_record_id"],
                      detail=warning, evidence={})
        )
    return rejections


def coverage_audit(report: ParsedReport) -> dict[str, Any]:
    return jsonable({
        "complete": report.coverage.complete,
        "reasons": report.coverage.reasons,
        "signed": report.coverage.signed,
        "signer": report.coverage.signer,
        "signature_token_present": bool(report.coverage.signature_token),
        "digest_verified": report.coverage.digest_verified,
        "declared_days": report.coverage.declared_days,
        "declared_page_count": report.coverage.declared_page_count,
        "segment_count": report.coverage.segment_count,
        "first_page_blank": report.coverage.first_page_blank,
        "boundary_complete": report.coverage.boundary_complete,
        "segments": [
            {
                "index": segment.index,
                "sheet": segment.sheet,
                "marker_row": segment.marker_row,
                "page_no": segment.page_no,
                "page_count": segment.page_count,
                "declared_days": segment.declared_days,
                "start_row": segment.start_row,
                "end_row": segment.end_row,
                "raw_text": segment.raw_text,
            }
            for segment in report.coverage.segments
        ],
    })


def tail_audit(report: ParsedReport) -> list[dict[str, Any]]:
    return jsonable([
        {
            "sheet": total.sheet,
            "row": total.row_number,
            "label": total.label,
            "label_coord": total.label_coord.label(),
            "totals": total.totals,
            "lookalike_cells": total.lookalike_cells,
        }
        for total in report.tail_totals
    ])


class Pipeline:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.store = LedgerStore(self.state_dir)

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "Pipeline":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------- one file
    def process_file(self, path: str | Path, fault: str | None = None) -> BatchOutcome:
        source_path = Path(path)
        report = parse_report(source_path)

        prior = self.store.get_batch(report.sha256)
        if prior is not None:
            original = BatchOutcome.from_dict(json.loads(prior["outcome_json"]))
            return BatchOutcome(
                file_name=report.file_name, path=report.path, sha256=report.sha256,
                status="duplicate", supplier=report.supplier, region=report.region,
                edition=report.edition, batch_id=report.batch_id,
                report_kind=report.report_kind, duplicate_of=report.sha256,
                original_status=prior["status"],
                scopes=original.scopes if prior["status"] == "accepted" else [],
                rejections=tail_row_rejections(report),
                coverage=coverage_audit(report), tail_totals=tail_audit(report),
                warnings=report.warnings,
            )

        if report.batch_id:
            owner = self.store.get_batch_id_owner(report.batch_id)
            if owner and owner != report.sha256:
                return self._reject(
                    report,
                    reasons=["batch_id_conflict"],
                    detail=f"批次号 {report.batch_id} 已属于另一个文件 {owner}",
                    evidence={"batch_id": report.batch_id, "owner_fingerprint": owner},
                )

        row_rejections = tail_row_rejections(report)

        if not report.parse_ok:
            return self._reject(
                report, reasons=["unreadable_workbook"],
                detail=report.parse_error or "xlrd could not open the workbook",
                row_rejections=row_rejections,
            )

        kind = report.report_kind
        if kind == "full":
            if not report.coverage.complete:
                return self._reject(
                    report, reasons=list(report.coverage.reasons) or ["coverage_incomplete"],
                    detail="全量报告未获完整覆盖证明，不能替换或冲销任何已入账服务日。",
                    evidence={"coverage": coverage_audit(report)},
                    row_rejections=row_rejections,
                )
            days = coverage_scope_days(report)
            if not days:
                return self._reject(report, ["no_coverage_service_days"],
                                    "全量报告缺少可核验的覆盖服务日。", row_rejections=row_rejections)
            plans: list[dict[str, Any]] = []
            for day in days:
                incoming = [record for record in report.records if record.service_day == day]
                if not incoming:
                    return self._reject(
                        report, [f"covered_day_without_records:{day.isoformat()}"],
                        f"声明覆盖 {day.isoformat()} 但该日没有任何记录行，覆盖不完整。",
                        evidence={"day": day.isoformat()}, row_rejections=row_rejections,
                    )
                plans.append(self._plan_full_scope(report, day.isoformat(), incoming))
        elif kind == "detail":
            if not report.coverage.signed:
                return self._reject(report, ["missing_signature"],
                                    "更新明细缺少签署证明，拒绝应用。",
                                    row_rejections=row_rejections)
            days = sorted({record.service_day for record in report.records if record.service_day})
            if not days:
                return self._reject(report, ["detail_rows_without_service_day"],
                                    "更新明细行缺少服务日，无法定位作用范围。",
                                    row_rejections=row_rejections)
            plans = [
                self._plan_detail_scope(
                    report, day.isoformat(),
                    [record for record in report.records if record.service_day == day],
                )
                for day in days
            ]
            for plan in plans:
                for extra in plan.pop("_extra_rejections", []):
                    row_rejections.append(Rejection(**extra))
        else:
            return self._reject(
                report, ["report_kind_undetermined"],
                "无法从报告标识判断是全量替换还是更新明细，拒绝自动入账。",
                evidence={"kind_text": report.meta.get("report_kind", {}).get("value")},
                row_rejections=row_rejections,
            )

        outcome = BatchOutcome(
            file_name=report.file_name, path=report.path, sha256=report.sha256,
            status="accepted", supplier=report.supplier, region=report.region,
            edition=report.edition, batch_id=report.batch_id, report_kind=kind,
            coverage=coverage_audit(report), tail_totals=tail_audit(report),
            warnings=report.warnings, rejections=row_rejections,
        )
        outcome_dict = outcome.to_dict()
        outcome_dict["scopes"] = plans
        self.store.commit_accepted_batch(
            report, outcome_dict, plans, self._report_audit(report), fault=fault
        )
        return BatchOutcome.from_dict(outcome_dict)

    # ------------------------------------------------------------ scope plans
    def _plan_full_scope(self, report: ParsedReport, day: str,
                         incoming: list[Record]) -> dict[str, Any]:
        supplier = report.supplier or ""
        current_rows = self.store.current_records(supplier, day)
        current_by_id = {row["record_id"]: row for row in current_rows}
        parent = self.store.current_edition(supplier, day)
        parent_uid = parent["edition_uid"] if parent else None

        items: list[ScopeItem] = []
        new_records: list[dict[str, Any]] = []
        addition_ids: list[str] = []
        correction_ids: list[str] = []
        cancellation_ids: list[str] = []
        incoming_ids: set[str] = set()

        for record in incoming:
            incoming_ids.add(record.record_id)
            comparable = comparable_fields(record)
            source = record_source(record)
            new_records.append({"record_id": record.record_id, "fields": comparable, **source})
            old_row = current_by_id.get(record.record_id)
            if old_row is None:
                items.append(ScopeItem("add", record.record_id, supplier, day,
                                       region=record.region, after=comparable, source=source))
                addition_ids.append(record.record_id)
                continue
            old_fields = old_row.get("fields", {})
            changed = [field for field in CANONICAL_FIELD_ORDER
                       if old_fields.get(field, "") != comparable.get(field, "")]
            if changed:
                before = {field: old_fields.get(field, "") for field in changed}
                after = {field: comparable.get(field, "") for field in changed}
                items.append(ScopeItem(
                    "correct", record.record_id, supplier, day, region=record.region,
                    before=before, after=after, changed_fields=changed, source=source,
                    prior_source=stored_source(old_row),
                ))
                correction_ids.append(record.record_id)
            else:
                items.append(ScopeItem("unchanged", record.record_id, supplier, day,
                                       region=record.region, before=old_fields, after=comparable,
                                       source=source, prior_source=stored_source(old_row)))

        for record_id, old_row in current_by_id.items():
            if record_id in incoming_ids:
                continue
            items.append(ScopeItem(
                "cancel", record_id, supplier, day,
                region=old_row.get("fields", {}).get("region") or None,
                before=old_row.get("fields", {}), after=None,
                prior_source=stored_source(old_row),
            ))
            cancellation_ids.append(record_id)

        return {
            "supplier": supplier,
            "service_day": day,
            "mode": "full",
            "edition_label": report.edition,
            "parent_uid": parent_uid,
            "items": [item.to_dict() for item in items],
            "new_records": new_records,
            "addition_ids": addition_ids,
            "correction_ids": correction_ids,
            "cancellation_ids": cancellation_ids,
            "edition_uid": None,
            "seq": None,
        }

    def _plan_detail_scope(self, report: ParsedReport, day: str,
                           incoming: list[Record]) -> dict[str, Any]:
        supplier = report.supplier or ""
        current_rows = self.store.current_records(supplier, day)
        merged: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for row in current_rows:
            merged[row["record_id"]] = {
                "record_id": row["record_id"], "fields": row.get("fields", {}),
                **stored_source(row),
            }
            order.append(row["record_id"])
        parent = self.store.current_edition(supplier, day)

        items: list[ScopeItem] = []
        addition_ids: list[str] = []
        correction_ids: list[str] = []
        cancellation_ids: list[str] = []
        extra_rejections: list[Rejection] = []

        for record in incoming:
            comparable = comparable_fields(record)
            source = record_source(record)
            if is_delete_hint(record.fields.get("op")):
                old = merged.get(record.record_id)
                if old is None:
                    extra_rejections.append(Rejection(
                        level="row", target=record.coord.label() if record.coord else record.record_id,
                        reason_codes=["detail_delete_unknown_record"],
                        detail=f"明细要求撤销 {record.record_id}，但该服务日当前账上无此记录。",
                        evidence={"record_id": record.record_id, "service_day": day},
                    ))
                    continue
                items.append(ScopeItem(
                    "cancel", record.record_id, supplier, day,
                    region=old["fields"].get("region") or record.region,
                    before=old["fields"], after=None, source=source,
                    prior_source={key: old.get(key) for key in (
                        "source_file", "source_sheet", "source_row", "id_coord", "segment_index")},
                ))
                cancellation_ids.append(record.record_id)
                del merged[record.record_id]
                order.remove(record.record_id)
                continue

            old = merged.get(record.record_id)
            if old is None:
                merged[record.record_id] = {"record_id": record.record_id,
                                            "fields": comparable, **source}
                order.append(record.record_id)
                items.append(ScopeItem("add", record.record_id, supplier, day,
                                       region=record.region, after=comparable, source=source))
                addition_ids.append(record.record_id)
                continue
            old_fields = old["fields"]
            changed = [field for field in CANONICAL_FIELD_ORDER
                       if old_fields.get(field, "") != comparable.get(field, "")]
            if changed:
                before = {field: old_fields.get(field, "") for field in changed}
                after = {field: comparable.get(field, "") for field in changed}
                items.append(ScopeItem(
                    "correct", record.record_id, supplier, day, region=record.region,
                    before=before, after=after, changed_fields=changed, source=source,
                    prior_source={key: old.get(key) for key in (
                        "source_file", "source_sheet", "source_row", "id_coord", "segment_index")},
                ))
                correction_ids.append(record.record_id)
            else:
                items.append(ScopeItem("unchanged", record.record_id, supplier, day,
                                       region=record.region, before=old_fields, after=comparable,
                                       source=source))
            merged[record.record_id] = {"record_id": record.record_id,
                                        "fields": comparable, **source}

        new_records = [merged[record_id] for record_id in order if record_id in merged]
        plan = {
            "supplier": supplier,
            "service_day": day,
            "mode": "detail",
            "edition_label": report.edition,
            "parent_uid": parent["edition_uid"] if parent else None,
            "items": [item.to_dict() for item in items],
            "new_records": new_records,
            "addition_ids": addition_ids,
            "correction_ids": correction_ids,
            "cancellation_ids": cancellation_ids,
            "edition_uid": None,
            "seq": None,
        }
        plan["_extra_rejections"] = [rejection.to_dict() for rejection in extra_rejections]
        return plan

    # ------------------------------------------------------------- rejection
    def _reject(self, report: ParsedReport, reasons: list[str], detail: str = "",
                evidence: dict[str, Any] | None = None,
                row_rejections: list[Rejection] | None = None) -> BatchOutcome:
        rejections = list(row_rejections or tail_row_rejections(report))
        rejections.insert(0, Rejection(
            level="batch", target=report.file_name, reason_codes=reasons,
            detail=detail or "上传批次被拒绝，未写入任何账册或版次。",
            evidence=evidence or {"coverage": coverage_audit(report)},
        ))
        outcome = BatchOutcome(
            file_name=report.file_name, path=report.path, sha256=report.sha256,
            status="rejected", supplier=report.supplier, region=report.region,
            edition=report.edition, batch_id=report.batch_id, report_kind=report.report_kind,
            rejections=rejections, coverage=coverage_audit(report),
            tail_totals=tail_audit(report), warnings=report.warnings,
        )
        self.store.record_rejected_batch(report, outcome.to_dict(), self._report_audit(report))
        return outcome

    @staticmethod
    def _report_audit(report: ParsedReport) -> dict[str, Any]:
        from dataclasses import asdict

        return jsonable(asdict(report))

    # ------------------------------------------------------------------ inbox
    def run_inbox(self, inbox: str | Path, patterns: tuple[str, ...] = ("*.xls", "*.XLS")) -> RunReport:
        inbox_path = Path(inbox)
        started = utc_now_iso()
        files: list[Path] = []
        for pattern in patterns:
            files.extend(inbox_path.glob(pattern))
        files = [path.resolve() for path in files if path.is_file()]
        files = self._order_inbox_files(inbox_path, files)
        run_id = "run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        report = RunReport(run_id=run_id, started_at=started, finished_at=started,
                           state_dir=str(self.state_dir), inbox=str(inbox_path))
        for file_path in files:
            report.outcomes.append(self.process_file(file_path))
        report.finished_at = utc_now_iso()
        report.published = self._published_snapshot()
        return report

    @staticmethod
    def _order_inbox_files(inbox_path: Path, files: list[Path]) -> list[Path]:
        """Order by ``order.txt`` manifest when present, else by mtime then name."""
        manifest = inbox_path / "order.txt"
        if manifest.exists():
            order_names = [
                line.strip() for line in manifest.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            by_name = {path.name: path for path in files}
            ordered = [by_name[name] for name in order_names if name in by_name]
            ordered_names = {path.name for path in ordered}
            ordered.extend(sorted((path for path in files if path.name not in ordered_names),
                                  key=lambda path: path.name))
            return ordered
        return sorted(files, key=lambda path: (path.stat().st_mtime_ns, path.name))

    def _published_snapshot(self) -> list[dict[str, Any]]:
        rows = self.store.conn.execute(
            "SELECT supplier, service_day FROM pointers ORDER BY supplier, service_day"
        ).fetchall()
        return [self.store.published_view(row["supplier"], row["service_day"]) for row in rows]
