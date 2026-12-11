"""追加式交接台账与重放查询。

``events.jsonl`` 是唯一真相源：每一行是一条不可变事件（JSON）。
写入方（:class:`HandoffLedger`）只追加；查询方（:class:`HandoffStore`）
通过重放事件聚合出运行、成品、回执、发布与拒收视图。

因为所有区别都落在事件与磁盘产物上，调整返回顺序或重新打开台账，
核对结果保持一致。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .clock import Clock
from .constants import EventKind, ReceiptType, RunStatus, StopPoint
from .errors import AmbiguousReportError, UnknownRunError
from .records import (
    ArtifactView,
    PublicationView,
    ReceiptView,
    RejectionView,
    ReportDocument,
    RunView,
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    with path.open('r', encoding='utf-8') as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            events.append(json.loads(line))
    events.sort(key=lambda row: row.get('seq', 0))
    return events


class HandoffStore:
    """从事件列表重放得到的只读交接查询入口。"""

    def __init__(self, state_dir: str | Path,
                 events: list[dict[str, Any]] | None = None):
        self.root = Path(state_dir)
        self.events: list[dict[str, Any]] = (
            events if events is not None else _read_jsonl(self.events_path))

    @classmethod
    def open(cls, state_dir: str | Path) -> 'HandoffStore':
        return cls(state_dir)

    @property
    def events_path(self) -> Path:
        return self.root / 'events.jsonl'

    # ------------------------------------------------------------------
    # 基础动作查询
    # ------------------------------------------------------------------
    def actions(self, run_id: str | None = None, trigger: str | None = None,
                logical_date: str | None = None, issue_no: str | None = None,
                event: str | None = None, kind: str | None = None,
                task_id: str | None = None) -> list[dict[str, Any]]:
        """按条件返回真实任务动作/阶段事件，始终按追加序号稳定排序。"""
        rows = self.events
        if run_id is not None:
            rows = [row for row in rows if row.get('run_id') == run_id]
        if task_id is not None:
            rows = [row for row in rows
                    if row.get('run_id') == task_id
                    or row.get('task_id') == task_id]
        if trigger is not None:
            rows = [row for row in rows if row.get('trigger') == trigger]
        if logical_date is not None:
            rows = [row for row in rows
                    if row.get('logical_date') == logical_date]
        if issue_no is not None:
            rows = [row for row in rows if row.get('issue_no') == issue_no]
        if event is not None:
            rows = [row for row in rows if row.get('event') == event]
        if kind is not None:
            rows = [row for row in rows if row.get('kind') == kind]
        return sorted(rows, key=lambda row: row.get('seq', 0))

    def real_task_actions(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """只返回 Huey 真实信号动作（入队/执行/完成/报错）。"""
        return self.actions(run_id=run_id, kind=EventKind.HUEY_SIGNAL)

    # ------------------------------------------------------------------
    # 聚合视图
    # ------------------------------------------------------------------
    def _business_ctx(self, row: dict[str, Any]) -> dict[str, Any]:
        keys = ('trigger', 'batch_name', 'batch_source', 'logical_date',
                'issue_no', 'attempt_no', 'task_name')
        return {key: row.get(key) for key in keys if row.get(key) is not None}

    def runs(self, trigger: str | None = None,
             logical_date: str | None = None,
             issue_no: str | None = None) -> list[RunView]:
        """聚合所有运行，按逻辑日期/尝试号/首次出现顺序稳定排列。"""
        grouped: dict[str, list[dict[str, Any]]] = {}
        order: list[str] = []
        for row in self.events:
            run_id = row.get('run_id')
            if not run_id:
                continue
            if run_id not in grouped:
                grouped[run_id] = []
                order.append(run_id)
            grouped[run_id].append(row)

        views: list[RunView] = []
        for run_id in order:
            rows = grouped[run_id]
            first, last = rows[0], rows[-1]
            ctx: dict[str, Any] = {}
            for row in rows:
                for key, value in self._business_ctx(row).items():
                    ctx.setdefault(key, value)

            artifact = self._artifact_from_events(rows)
            source_receipt = self._receipt_from_events(rows, ReceiptType.SOURCE)
            failure_receipt = self._receipt_from_events(
                rows, ReceiptType.FAILURE)
            publication = self._publication_from_events(rows)
            duplicate_seqs = [
                row['seq'] for row in rows
                if row.get('event') == 'run.duplicate_delivery'
            ]
            directives = {}
            for row in rows:
                if row.get('directives'):
                    directives.update(row['directives'])

            status, stop_point, stop_reason = self._terminal_status(
                rows, publication is not None)

            view = RunView(
                run_id=run_id,
                task_name=ctx.get('task_name'),
                trigger=ctx.get('trigger'),
                batch_name=ctx.get('batch_name'),
                batch_source=ctx.get('batch_source'),
                logical_date=ctx.get('logical_date'),
                issue_no=ctx.get('issue_no'),
                attempt_no=ctx.get('attempt_no'),
                status=status,
                stop_point=stop_point,
                stop_reason=stop_reason,
                started_at=first.get('ts'),
                updated_at=last.get('ts'),
                action_seqs=[row.get('seq') for row in rows],
                artifact=artifact,
                receipt=source_receipt,
                failure_receipt=failure_receipt,
                publication=publication,
                duplicate_delivery_count=len(duplicate_seqs),
                directives=directives,
            )
            views.append(view)

        if trigger is not None:
            views = [v for v in views if v.trigger == trigger]
        if logical_date is not None:
            views = [v for v in views if v.logical_date == logical_date]
        if issue_no is not None:
            views = [v for v in views if v.issue_no == issue_no]

        views.sort(key=lambda v: (
            v.logical_date or '',
            v.attempt_no if isinstance(v.attempt_no, int) else 0,
            v.started_at or '',
        ))
        return views

    def run(self, run_id: str) -> RunView:
        for view in self.runs():
            if view.run_id == run_id:
                return view
        raise UnknownRunError(run_id)

    @staticmethod
    def _terminal_status(rows: list[dict[str, Any]],
                          has_publication: bool):
        stop_point = None
        stop_reason = None
        status = RunStatus.PUBLISHED if has_publication else None

        for row in rows:
            event = row.get('event')
            payload = row.get('detail') or {}
            if event == 'run.stopped':
                stop_point = row.get('stop_point') or payload.get('stop_point')
                stop_reason = row.get('reason') or payload.get('reason')
                status = RunStatus.STOPPED
            elif event == 'registry.signoff_missing':
                stop_point = StopPoint.AFTER_WRITE_NO_SIGNOFF
                stop_reason = row.get('reason') or payload.get('reason')
                status = RunStatus.UNACKNOWLEDGED
            elif event == 'submission.rejected':
                status = RunStatus.REJECTED
                stop_point = StopPoint.BLANK_BATCH_REJECTED
        return status or RunStatus.RUNNING, stop_point, stop_reason

    def _artifact_from_events(
            self, rows: list[dict[str, Any]]) -> ArtifactView | None:
        for row in reversed(rows):
            if row.get('event') == 'artifact.written' and row.get('artifact'):
                return ArtifactView(**row['artifact'])
        return None

    def _receipt_from_events(
            self, rows: list[dict[str, Any]],
            receipt_type: str) -> ReceiptView | None:
        for row in reversed(rows):
            if row.get('event') != 'receipt.source_issued' and \
                    row.get('event') != 'receipt.failure_issued':
                continue
            receipt = row.get('receipt') or {}
            if receipt.get('receipt_type') != receipt_type:
                continue
            return ReceiptView(**receipt)
        return None

    def _publication_from_events(
            self, rows: list[dict[str, Any]]) -> PublicationView | None:
        for row in reversed(rows):
            if row.get('event') == 'publication.recorded' and row.get('publication'):
                return PublicationView(**row['publication'])
        return None

    # ------------------------------------------------------------------
    # 成品 / 回执 / 发布 / 拒收
    # ------------------------------------------------------------------
    def artifacts(self, issue_no: str | None = None,
                  run_id: str | None = None) -> list[ArtifactView]:
        result = []
        for row in self.events:
            if row.get('event') != 'artifact.written':
                continue
            artifact = ArtifactView(**row['artifact'])
            if issue_no is not None and artifact.issue_no != issue_no:
                continue
            if run_id is not None and artifact.run_id != run_id:
                continue
            result.append(artifact)
        return result

    def receipts(self, receipt_type: str | None = None,
                 issue_no: str | None = None) -> list[ReceiptView]:
        result = []
        wanted_event = {
            ReceiptType.SOURCE: 'receipt.source_issued',
            ReceiptType.FAILURE: 'receipt.failure_issued',
        }.get(receipt_type) if receipt_type else None
        for row in self.events:
            if wanted_event is not None and row.get('event') != wanted_event:
                continue
            if row.get('event') not in (
                    'receipt.source_issued', 'receipt.failure_issued'):
                continue
            receipt = ReceiptView(**row['receipt'])
            if issue_no is not None and receipt.issue_no != issue_no:
                continue
            result.append(receipt)
        result.sort(key=lambda r: r.created_at)
        return result

    def publications(self, issue_no: str | None = None) -> list[PublicationView]:
        result = []
        for row in self.events:
            if row.get('event') != 'publication.recorded':
                continue
            publication = PublicationView(**row['publication'])
            if issue_no is not None and publication.issue_no != issue_no:
                continue
            result.append(publication)
        result.sort(key=lambda p: p.published_at)
        return result

    def rejections(self) -> list[RejectionView]:
        result = []
        for row in self.events:
            if row.get('event') != 'submission.rejected':
                continue
            rejection = row.get('rejection') or {}
            result.append(RejectionView(**rejection))
        result.sort(key=lambda r: r.ts)
        return result

    # ------------------------------------------------------------------
    # 交接入口：真实来源清单（修正网页误列）
    # ------------------------------------------------------------------
    def source_entries(self, issue_no: str | None = None) -> list[dict[str, Any]]:
        """严格的「成品来源」清单。

        一条来源必须同时具备：真实落盘且校验一致的成品、来源回执、
        发布记录，且三者指向同一个运行。只凭批名相同或任务执行过
        不能成为来源——写盘前停止的周期任务因此被排除。
        """
        entries: list[dict[str, Any]] = []
        for publication in self.publications(issue_no=issue_no):
            run = self.run(publication.run_id)
            receipt = run.receipt
            artifact = run.artifact
            if receipt is None or artifact is None:
                continue
            artifact_path = self.root / artifact.relpath
            checksum_ok = artifact_path.exists() and sha256_file(
                artifact_path) == artifact.sha256
            entries.append({
                'source_id': receipt.receipt_id,
                'receipt_id': receipt.receipt_id,
                'publication_id': publication.publication_id,
                'run_id': run.run_id,
                'task_id': run.run_id,
                'task_name': run.task_name,
                'trigger': run.trigger,
                'trigger_label': _trigger_label(run.trigger),
                'batch_name': run.batch_name,
                'batch_source': run.batch_source,
                'batch_source_label': _batch_source_label(run.batch_source),
                'logical_date': run.logical_date,
                'attempt_no': run.attempt_no,
                'issue_no': run.issue_no,
                'published_at': publication.published_at,
                'original_params': dict(receipt.original_params or {}),
                'artifact': artifact.to_dict(),
                'artifact_checksum_ok': checksum_ok,
                'receipt': receipt.to_dict(),
            })
        entries.sort(key=lambda item: (item['published_at'], item['run_id']))
        return entries

    def naive_name_based_sources(self) -> list[dict[str, Any]]:
        """复现旧网页的错误口径：只要任务带着批名跑过就列为来源。

        仅用于回归对照与诊断，证明交接入口的严格口径把写盘前停止
        的周期任务剔除了；业务页面与 API 不使用该口径。
        """
        entries = []
        for run in self.runs():
            if run.batch_name and run.status != RunStatus.REJECTED:
                entries.append({
                    'run_id': run.run_id,
                    'batch_name': run.batch_name,
                    'trigger': run.trigger,
                    'logical_date': run.logical_date,
                    'attempt_no': run.attempt_no,
                    'status': run.status,
                    'listed_as_source_by_legacy_page': True,
                })
        return entries

    def source_audit(self) -> dict[str, Any]:
        """返回严格来源与被排除运行及原因，供网页/CLI 交接核对。"""
        sources = self.source_entries()
        source_run_ids = {item['run_id'] for item in sources}
        excluded = []
        for run in self.runs():
            if run.run_id in source_run_ids or run.status == RunStatus.REJECTED:
                continue
            excluded.append({
                'run_id': run.run_id,
                'task_name': run.task_name,
                'trigger': run.trigger,
                'batch_name': run.batch_name,
                'batch_source': run.batch_source,
                'logical_date': run.logical_date,
                'attempt_no': run.attempt_no,
                'status': run.status,
                'stop_point': run.stop_point,
                'stop_point_label': _stop_label(run.stop_point),
                'stop_reason': run.stop_reason,
                'has_artifact': run.artifact is not None,
                'has_publish_relation': run.publication is not None,
                'reason': _exclude_reason(run),
            })
        return {'sources': sources, 'excluded_runs': excluded}

    # ------------------------------------------------------------------
    # 可读日报
    # ------------------------------------------------------------------
    def report_documents(self, issue_no: str | None = None,
                         run_id: str | None = None,
                         logical_date: str | None = None,
                         attempt_no: int | None = None) -> list[ReportDocument]:
        documents = []
        for artifact in self.artifacts(issue_no=issue_no, run_id=run_id):
            if logical_date is not None and artifact.logical_date != logical_date:
                continue
            if attempt_no is not None and artifact.attempt_no != attempt_no:
                continue
            path = self.root / artifact.relpath
            text = path.read_text(encoding='utf-8') if path.exists() else ''
            documents.append(ReportDocument(
                artifact=artifact, path=str(path), text=text))
        documents.sort(key=lambda doc: doc.artifact.written_at)
        return documents

    def read_report(self, issue_no: str | None = None,
                    run_id: str | None = None,
                    logical_date: str | None = None,
                    attempt_no: int | None = None) -> ReportDocument:
        """读取唯一一份日报；同号多份时要求用 run_id/日期/尝试号定位。"""
        documents = self.report_documents(
            issue_no=issue_no, run_id=run_id,
            logical_date=logical_date, attempt_no=attempt_no)
        if len(documents) == 1:
            return documents[0]
        if not documents:
            raise FileNotFoundError(
                '找不到日报成品：issue_no=%s run_id=%s date=%s attempt=%s'
                % (issue_no, run_id, logical_date, attempt_no))
        matches = [
            {'run_id': doc.artifact.run_id,
             'logical_date': doc.artifact.logical_date,
             'attempt_no': doc.artifact.attempt_no,
             'filename': doc.artifact.filename}
            for doc in documents
        ]
        raise AmbiguousReportError(issue_no or '', matches)

    def handoff_context(self) -> dict[str, Any]:
        audit = self.source_audit()
        return {
            'state_dir': str(self.root),
            'events': self.events,
            'actions': self.actions(),
            'real_task_actions': self.real_task_actions(),
            'runs': [run.to_dict() for run in self.runs()],
            'artifacts': [a.to_dict() for a in self.artifacts()],
            'receipts': [r.to_dict() for r in self.receipts()],
            'publications': [p.to_dict() for p in self.publications()],
            'rejections': [r.to_dict() for r in self.rejections()],
            'sources': audit['sources'],
            'excluded_runs': audit['excluded_runs'],
            'legacy_name_based_listing': self.naive_name_based_sources(),
        }


class HandoffLedger(HandoffStore):
    """只追加的台账写入端，同时继承全部查询能力。"""

    def __init__(self, state_dir: str | Path, clock: Clock | None = None):
        self.root = Path(state_dir)
        (self.root / 'reports').mkdir(parents=True, exist_ok=True)
        (self.root / 'receipts').mkdir(parents=True, exist_ok=True)
        (self.root / 'registry').mkdir(parents=True, exist_ok=True)
        self.clock = clock or Clock()
        events = _read_jsonl(self.events_path)
        super().__init__(self.root, events)
        self._seq = max((row.get('seq', 0) for row in events), default=0)
        self._id_counters: dict[str, int] = {}

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def new_id(self, prefix: str, width: int = 4) -> str:
        counter = self._id_counters.get(prefix, 0) + 1
        self._id_counters[prefix] = counter
        return '%s-%s' % (prefix, str(counter).zfill(width))

    def append(self, event: str, kind: str = EventKind.STAGE,
               **fields: Any) -> dict[str, Any]:
        row = {
            'seq': self.next_seq(),
            'ts': self.clock.iso(),
            'kind': kind,
            'event': event,
        }
        row.update(fields)
        with self.events_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True)
                         + '\n')
        self.events.append(row)
        return row

    def write_receipt_file(self, receipt: dict[str, Any]) -> str:
        receipt_id = receipt['receipt_id']
        relpath = Path('receipts') / ('%s.json' % receipt_id)
        path = self.root / relpath
        with path.open('w', encoding='utf-8') as handle:
            json.dump(receipt, handle, ensure_ascii=False, indent=2,
                      sort_keys=True)
            handle.write('\n')
        return relpath.as_posix()


def _trigger_label(trigger: str | None) -> str:
    from .constants import TRIGGER_LABELS
    return TRIGGER_LABELS.get(trigger or '', trigger or '')


def _batch_source_label(source: str | None) -> str:
    from .constants import BATCH_SOURCE_LABELS
    return BATCH_SOURCE_LABELS.get(source or '', source or '')


def _stop_label(point: str | None) -> str:
    from .constants import STOP_POINT_LABELS
    return STOP_POINT_LABELS.get(point or '', point or '')


def _exclude_reason(run: RunView) -> str:
    if run.status == RunStatus.STOPPED and run.stop_point == StopPoint.BEFORE_WRITE:
        return '前置检查通过后在写盘前停止，无真实成品，不能列为成品来源'
    if run.status == RunStatus.UNACKNOWLEDGED:
        return '本地成品可读但登记端未签收，尚未形成发布关系'
    if run.status == RunStatus.STOPPED:
        return '运行在停止位置终止：%s' % (run.stop_reason or run.stop_point)
    return '缺少来源回执或发布记录，不满足严格来源条件'
