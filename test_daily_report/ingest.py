"""制品与报告的摄入存储。

负责把外部 JSON（GitLab ``test_report`` 形状、按 job 归档的制品包、
无归属明细、摘要快照）归一化为领域模型，并保证：

* 每个 job 只保留一份当前明细，重复投递不会累加用例；
* 同一 ``(job_id, version)`` 同内容重复投递识别为幂等重复；
* 索引中不存在的 job 与没有 job 归属的条目进入待核，不进入平台统计。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional

from .index import ArtifactIndex
from .model import (
    ArtifactIndexEntry,
    CaseRecord,
    ExecutionRecord,
    IngestResult,
    PendingItem,
    SuiteRecord,
    SummarySnapshot,
    normalize_status,
)


def canonical_fingerprint(suites: list[SuiteRecord]) -> str:
    """对归一化后的套件/用例内容计算稳定指纹。"""
    payload = [
        {
            "suite": suite.name,
            "cases": [
                {
                    "name": case.name,
                    "classname": case.classname or "",
                    "status": normalize_status(case.status),
                }
                for case in sorted(
                    suite.cases, key=lambda item: (item.name, item.classname or "")
                )
            ],
        }
        for suite in sorted(suites, key=lambda item: item.name)
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _case_from_dict(
    raw: dict[str, Any], *, suite_name: str, job_id: Optional[int]
) -> CaseRecord:
    name = (
        raw.get("name")
        or raw.get("case_name")
        or raw.get("caseName")
        or raw.get("title")
    )
    if name is None:
        name = ""
    classname = raw.get("classname") or raw.get("class_name") or raw.get("className")
    status = normalize_status(raw.get("status") or raw.get("result") or "unknown")
    execution_time = raw.get("execution_time") or raw.get("time")
    return CaseRecord(
        suite_name=str(raw.get("suite_name") or raw.get("suite") or suite_name or ""),
        name=str(name),
        status=status,
        classname=str(classname) if classname is not None else None,
        execution_time=float(execution_time)
        if isinstance(execution_time, (int, float))
        else None,
        system_output=raw.get("system_output"),
        stack_trace=raw.get("stack_trace"),
        job_id=job_id,
        source=str(raw.get("source") or "job_archive"),
    )


def _suite_from_dict(raw: dict[str, Any], *, job_id: Optional[int]) -> SuiteRecord:
    name = str(
        raw.get("name") or raw.get("suite_name") or raw.get("suite") or "未命名套件"
    )
    cases_raw = raw.get("test_cases") or raw.get("cases") or []
    cases = [
        _case_from_dict(case, suite_name=name, job_id=job_id)
        for case in cases_raw
        if isinstance(case, dict)
    ]
    total_time = raw.get("total_time")
    return SuiteRecord(
        name=name,
        cases=cases,
        total_time=float(total_time) if isinstance(total_time, (int, float)) else None,
    )


def _iter_report_documents(payload: Any) -> list[dict[str, Any]]:
    """找出载荷中所有包含 test_suites/cases 的报告文档。"""
    documents: list[dict[str, Any]] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("test_suites"), list) or isinstance(
                node.get("suites"), list
            ):
                documents.append(node)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)

    visit(payload)
    return documents


@dataclass
class NormalizedArchive:
    suites: list[SuiteRecord]
    version: Optional[str]
    complete: Optional[bool]
    expected_parts: list[str]
    present_parts: list[str]
    job_status: Optional[str]


def normalize_archive(
    payload: Any, *, job_id: Optional[int] = None
) -> NormalizedArchive:
    """把多种归档形状归一化为套件列表与齐件信号。"""
    if payload is None:
        return NormalizedArchive([], None, None, [], [], None)

    if isinstance(payload, list):
        # 裸套件列表
        list_suites = [
            _suite_from_dict(item, job_id=job_id)
            for item in payload
            if isinstance(item, dict)
        ]
        return NormalizedArchive(list_suites, None, None, [], [], None)

    if not isinstance(payload, dict):
        raise ValueError(f"无法识别的制品载荷类型: {type(payload).__name__}")

    version = (
        payload.get("version")
        or payload.get("artifact_version")
        or payload.get("revision")
    )
    version = str(version) if version is not None else None
    job_status = payload.get("job_status") or payload.get("status")
    job_status = str(job_status) if job_status is not None else None

    expected_raw = (
        payload.get("expected_parts")
        or payload.get("expectedParts")
        or payload.get("expected_reports")
        or []
    )
    if isinstance(expected_raw, str):
        expected_parts = [
            part.strip() for part in expected_raw.split(",") if part.strip()
        ]
    elif isinstance(expected_raw, list):
        expected_parts = [
            str(part).strip() for part in expected_raw if str(part).strip()
        ]
    else:
        expected_parts = []

    present_parts: list[str] = []
    suites: list[SuiteRecord] = []

    # 显式 parts: [{"part": "build", "report": {...}}] 或 [{"part": "build", "test_suites": [...]}]
    parts_raw = payload.get("parts") or payload.get("files")
    if isinstance(parts_raw, list):
        for part in parts_raw:
            if not isinstance(part, dict):
                continue
            part_name = (
                part.get("part")
                or part.get("name")
                or part.get("path")
                or part.get("file")
            )
            if part_name is not None:
                present_parts.append(str(part_name))
            report_doc = (
                part.get("report") if isinstance(part.get("report"), dict) else part
            )
            for doc in _iter_report_documents(report_doc):
                suite_dicts = doc.get("test_suites") or doc.get("suites") or []
                suites.extend(
                    _suite_from_dict(item, job_id=job_id)
                    for item in suite_dicts
                    if isinstance(item, dict)
                )

    # reports: [ <test_report> | {"part": ..., "report": <test_report>} ]
    reports_raw = payload.get("reports")
    if isinstance(reports_raw, list):
        for report in reports_raw:
            if isinstance(report, dict) and isinstance(report.get("report"), dict):
                wrapped = report["report"]
                part_name = report.get("part") or report.get("name")
                if part_name is not None:
                    present_parts.append(str(part_name))
                docs = _iter_report_documents(wrapped)
            else:
                docs = _iter_report_documents(report)
            for doc in docs:
                suite_dicts = doc.get("test_suites") or doc.get("suites") or []
                suites.extend(
                    _suite_from_dict(item, job_id=job_id)
                    for item in suite_dicts
                    if isinstance(item, dict)
                )

    # 常规 GitLab test_report 本体（或 {"test_report": {...}} 包裹）
    direct_docs = _iter_report_documents(
        payload.get("test_report")
        if isinstance(payload.get("test_report"), dict)
        else payload
    )
    for doc in direct_docs:
        suite_dicts = doc.get("test_suites") or doc.get("suites") or []
        suites.extend(
            _suite_from_dict(item, job_id=job_id)
            for item in suite_dicts
            if isinstance(item, dict)
        )

    # 去重完全相同的套件（同一报告被多个容器重复引用时）。
    deduped: list[SuiteRecord] = []
    seen_suite_keys: set[tuple[str, tuple[tuple[str, str, str], ...]]] = set()
    for suite in suites:
        case_keys = tuple(sorted(case.identity() for case in suite.cases))
        key = (suite.name, case_keys)
        if key in seen_suite_keys:
            continue
        seen_suite_keys.add(key)
        deduped.append(suite)
    suites = deduped

    complete_flag = payload.get("complete")
    complete: Optional[bool]
    if isinstance(complete_flag, bool):
        complete = complete_flag
    elif expected_parts:
        complete = (
            all(expected in present_parts for expected in expected_parts)
            if present_parts
            else False
        )
    else:
        complete = None

    return NormalizedArchive(
        suites=suites,
        version=version,
        complete=complete,
        expected_parts=expected_parts,
        present_parts=present_parts,
        job_status=job_status,
    )


class ReportStore:
    """汇聚索引、各 job 制品、摘要与待核条目的内存状态。"""

    def __init__(self, index: Optional[ArtifactIndex] = None) -> None:
        self.index: ArtifactIndex = index or ArtifactIndex()
        self.executions: dict[int, ExecutionRecord] = {}
        self.delivery_events: list[dict[str, Any]] = []
        self.summaries: list[SummarySnapshot] = []
        self.pending: list[PendingItem] = []
        self.warnings: list[str] = []
        self._event_seq = 0

    def _next_seq(self) -> int:
        self._event_seq += 1
        return self._event_seq

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def upsert_index_entry(
        self, raw: Any, *, fallback_job_id: Optional[int] = None
    ) -> ArtifactIndexEntry:
        return self.index.upsert_raw(raw, fallback_job_id=fallback_job_id)

    def set_index(self, index: ArtifactIndex) -> None:
        self.index = index

    def ingest_summary(
        self, payload: dict[str, Any], *, published_at: Optional[str] = None
    ) -> SummarySnapshot:
        # sequence 是摘要快照自身的发布序号（1 起），与摄入事件全局序号无关；
        # 摘要之间的先后由 store.summaries 的列表顺序保留。
        snapshot = SummarySnapshot(
            sequence=len(self.summaries) + 1, payload=payload, published_at=published_at
        )
        self.summaries.append(snapshot)
        return snapshot

    def add_pending(self, item: PendingItem) -> PendingItem:
        self.pending.append(item)
        return item

    def ingest_unattributed_item(self, raw: dict[str, Any]) -> PendingItem:
        """登记一条只有套件名/用例名、没有 job 归属的明细。"""
        suite_name = raw.get("suite_name") or raw.get("suite") or raw.get("suiteName")
        case_name = (
            raw.get("case_name")
            or raw.get("name")
            or raw.get("caseName")
            or raw.get("title")
        )
        item = PendingItem(
            kind="missing_job_attribution",
            reason="条目仅包含套件名与用例名，缺少 job ID / 制品索引归属，不能计入平台",
            suite_name=str(suite_name) if suite_name is not None else None,
            case_name=str(case_name) if case_name is not None else None,
            status=normalize_status(raw.get("status") or raw.get("result"))
            if raw.get("status") or raw.get("result")
            else None,
            classname=str(raw.get("classname"))
            if raw.get("classname") is not None
            else None,
            raw=dict(raw),
        )
        return self.add_pending(item)

    def ingest_job_report(
        self,
        job_id: int,
        payload: Any,
        *,
        version: Optional[str] = None,
        complete: Optional[bool] = None,
        job_status: Optional[str] = None,
    ) -> IngestResult:
        """摄入某个 job 的归档明细；同版同内容重复投递为幂等重复。"""
        delivery_seq = self._next_seq()
        entry = self.index.get(job_id)
        if entry is None:
            self.add_pending(
                PendingItem(
                    kind="unindexed_job",
                    reason=f"job {job_id} 不在制品索引中，无法确定平台与逻辑运行，明细暂存待核",
                    job_id=job_id,
                    raw={"job_id": job_id, "payload_type": type(payload).__name__},
                )
            )
            self.warn(f"收到 job {job_id} 的制品但索引中无归档记录，已转入待核")
            self.delivery_events.append(
                {
                    "seq": delivery_seq,
                    "job_id": job_id,
                    "duplicate": False,
                    "accepted": False,
                    "reason": "index_missing_job",
                }
            )
            return IngestResult(
                accepted=False,
                job_id=job_id,
                reason="index_missing_job",
                delivery_seq=delivery_seq,
            )

        archive = normalize_archive(payload, job_id=entry.job_id)
        for suite in archive.suites:
            for case in suite.cases:
                case.job_id = entry.job_id

        fingerprint = canonical_fingerprint(archive.suites)
        resolved_version = version or archive.version or f"content-{fingerprint[:12]}"
        if complete is not None:
            resolved_complete = complete
        elif archive.complete is not None:
            resolved_complete = archive.complete
        elif archive.present_parts and entry.expected_parts:
            # 分段归档但载荷未自带齐件标志/清单时，用索引登记的期望部分核对。
            resolved_complete = all(
                part in archive.present_parts for part in entry.expected_parts
            )
        else:
            # 单一报告文档（可含多个套件）或无分段清单的归档，收到即视为齐件；
            # “半份/未齐”必须由制品载荷自身的 complete 标志或分段清单表达。
            resolved_complete = True

        previous = self.executions.get(entry.job_id)
        if (
            previous is not None
            and previous.version == resolved_version
            and previous.fingerprint == fingerprint
        ):
            previous.delivery_count += 1
            self.delivery_events.append(
                {
                    "seq": delivery_seq,
                    "job_id": entry.job_id,
                    "version": resolved_version,
                    "duplicate": True,
                    "accepted": True,
                }
            )
            return IngestResult(
                accepted=True,
                duplicate=True,
                job_id=entry.job_id,
                version=resolved_version,
                delivery_seq=delivery_seq,
            )

        if (
            previous is not None
            and previous.version == resolved_version
            and previous.fingerprint != fingerprint
        ):
            self.warn(
                f"job {entry.job_id} 的版本 {resolved_version} 内容与首次投递不一致，按最新内容覆盖"
            )

        record = ExecutionRecord(
            job_id=entry.job_id,
            platform=entry.platform,
            logical_run=entry.logical_run,
            replaces=entry.replaces,
            version=resolved_version,
            complete=resolved_complete,
            received_seq=delivery_seq,
            suites=archive.suites,
            job_status=job_status or archive.job_status,
            fingerprint=fingerprint,
            delivery_count=1,
            present_parts=archive.present_parts,
        )
        self.executions[entry.job_id] = record
        self.delivery_events.append(
            {
                "seq": delivery_seq,
                "job_id": entry.job_id,
                "version": resolved_version,
                "complete": resolved_complete,
                "duplicate": False,
                "accepted": True,
                "case_count": record.counts().total,
            }
        )
        return IngestResult(
            accepted=True,
            duplicate=False,
            job_id=entry.job_id,
            version=resolved_version,
            delivery_seq=delivery_seq,
        )
