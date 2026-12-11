"""日报交接服务：把 Huey 任务、流水线、台账与登记端串起来。

两种触发都走真实 Huey 队列与信号：

* :meth:`DailyHandoffService.submit_manual` —— 操作员显式提交，批名
  来自调用原参数；空白批名在入口按原规则拒收并留痕；
* :meth:`DailyHandoffService.trigger_periodic` —— 晨班周期调度，
  批名缺省时从 :class:`~huey.contrib.daily_handoff.settings.Settings`
  取得默认值「晨班」，任务由 ``@huey.periodic_task(crontab(...))``
  注册，可按逻辑日期触发。

每次运行的真实 Huey 信号（入队/执行/完成/报错）由信号接收器写入
台账；业务流水线再记录阶段、成品、领取签收、回执与发布事件。
"""

from __future__ import annotations

import datetime as _dt
import uuid
from pathlib import Path
from typing import Any

from huey import MemoryHuey
from huey.api import crontab
from huey import signals as huey_signals

from .clock import Clock
from .constants import (
    BatchSource,
    EventKind,
    ReceiptType,
    RunStatus,
    Stage,
    StopPoint,
    Trigger,
)
from .errors import InvalidBatchName, UnknownRunError
from .ledger import HandoffLedger, HandoffStore, sha256_file
from .records import RejectionView
from .registry import RegistrationSide, RegistryClient
from .reports import artifact_filename, render_daily_report, write_report_artifact
from .settings import Settings, resolve_explicit_batch, resolve_periodic_batch


class DailyHandoffService:
    """日报交接的应用入口（写台账 + 跑 Huey 任务 + 提供查询）。"""

    def __init__(self, state_dir: str | Path | Settings | None = None,
                 settings: Settings | None = None,
                 huey: MemoryHuey | None = None,
                 clock: Clock | None = None,
                 registry_client: RegistryClient | None = None,
                 registry_side: RegistrationSide | None = None):
        if isinstance(state_dir, Settings):
            settings = state_dir
            state_dir = settings.state_dir
        self.settings = settings or Settings(state_dir=state_dir or 'daily_handoff_state')
        self.clock = clock or Clock()
        self.handoff = HandoffLedger(self.settings.state_path, clock=self.clock)

        self.registry_side = registry_side or RegistrationSide(
            self.settings.registry_state_path, clock=self.clock)
        self.registry = registry_client or RegistryClient(side=self.registry_side)

        self.huey = huey or MemoryHuey(name='daily-handoff', utc=False)
        self._cron_validate = crontab(
            minute=str(self.settings.morning_minute),
            hour=str(self.settings.morning_hour))
        self._register_tasks()
        self.huey._signal.connect(
            self._on_huey_signal,
            huey_signals.SIGNAL_ENQUEUED,
            huey_signals.SIGNAL_EXECUTING,
            huey_signals.SIGNAL_COMPLETE,
            huey_signals.SIGNAL_ERROR,
            huey_signals.SIGNAL_SCHEDULED,
        )
        self._completed_cache: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 构造与重开
    # ------------------------------------------------------------------
    @classmethod
    def reopen(cls, state_dir: str | Path | Settings,
               clock: Clock | None = None) -> 'DailyHandoffService':
        """用同一状态目录重新打开服务（用于「重开查报」核对）。"""
        if isinstance(state_dir, Settings):
            settings = state_dir
        else:
            settings = Settings(state_dir=state_dir)
        return cls(settings=settings, clock=clock)

    @classmethod
    def open_store(cls, state_dir: str | Path) -> HandoffStore:
        """只读取回交接台账（不创建队列/任务）。"""
        return HandoffStore.open(state_dir)

    # ------------------------------------------------------------------
    # Huey 任务注册与真实信号留痕
    # ------------------------------------------------------------------
    def _register_tasks(self) -> None:
        @self.huey.task(context=True, name='daily_handoff.submit_daily_report')
        def submit_daily_report(*, run_id: str,
                                trigger: str = Trigger.OPERATOR,
                                batch_name: str | None = None,
                                logical_date: str | None = None,
                                issue_no: str | None = None,
                                attempt_no: int = 1,
                                operator: str | None = None,
                                directives: dict[str, Any] | None = None,
                                params: dict[str, Any] | None = None,
                                task=None):
            return self._process_run({
                'run_id': run_id, 'trigger': trigger,
                'batch_name': batch_name, 'logical_date': logical_date,
                'issue_no': issue_no, 'attempt_no': attempt_no,
                'operator': operator, 'directives': directives or {},
                'params': params or {},
            })

        @self.huey.periodic_task(
            self._cron_validate, context=True,
            name='daily_handoff.morning_shift_report')
        def morning_shift_report(*, run_id: str,
                                 trigger: str = Trigger.PERIODIC,
                                 batch_name: str | None = None,
                                 logical_date: str | None = None,
                                 issue_no: str | None = None,
                                 attempt_no: int = 1,
                                 operator: str | None = None,
                                 directives: dict[str, Any] | None = None,
                                 params: dict[str, Any] | None = None,
                                 task=None):
            return self._process_run({
                'run_id': run_id, 'trigger': trigger,
                'batch_name': batch_name, 'logical_date': logical_date,
                'issue_no': issue_no, 'attempt_no': attempt_no,
                'operator': operator, 'directives': directives or {},
                'params': params or {},
            })

        self.submit_wrapper = submit_daily_report
        self.periodic_wrapper = morning_shift_report

    def is_morning_firing(self, timestamp: _dt.datetime) -> bool:
        """给定时刻是否命中晨班周期调度（默认每天 08:00）。"""
        return bool(self._cron_validate(timestamp))

    def _on_huey_signal(self, signal_name, task, *args):  # noqa: ANN001
        """把 Huey 真实信号写成台账动作（真实任务动作的来源）。"""
        try:
            kwargs = dict(getattr(task, 'kwargs', None) or {})
            run_id = kwargs.get('run_id') or getattr(task, 'id', None)
            ctx = {
                'run_id': run_id,
                'task_id': getattr(task, 'id', None),
                'task_name': getattr(task, 'name', None),
                'trigger': kwargs.get('trigger'),
                'logical_date': kwargs.get('logical_date'),
                'issue_no': kwargs.get('issue_no'),
                'attempt_no': kwargs.get('attempt_no'),
                'batch_name': kwargs.get('batch_name'),
            }
            detail: dict[str, Any] = {
                'signal': signal_name,
                'huey_task_id': getattr(task, 'id', None),
                'task_name': getattr(task, 'name', None),
            }
            if signal_name == huey_signals.SIGNAL_ERROR and args:
                detail['error'] = '%s: %s' % (
                    type(args[0]).__name__, args[0])
            self.handoff.append(
                'huey.%s' % signal_name,
                kind=EventKind.HUEY_SIGNAL,
                **{key: value for key, value in ctx.items() if value is not None},
                detail=detail,
            )
        except Exception:  # 信号留痕绝不能影响任务执行
            pass

    # ------------------------------------------------------------------
    # 提交入口（两种触发）
    # ------------------------------------------------------------------
    def submit_manual(self, *, batch_name: str | None,
                      logical_date: str, issue_no: str,
                      attempt_no: int = 1, operator: str | None = None,
                      run_id: str | None = None,
                      extra_params: dict[str, Any] | None = None,
                      directives: dict[str, Any] | None = None) -> str:
        """操作员显式提交一条日报任务，返回运行编号（= Huey 任务 ID）。

        空白批名在此按原规则拒收、写拒收记录并抛出
        :class:`InvalidBatchName`，不会入队，也不会套用默认晨班。
        """
        original_params: dict[str, Any] = {
            'batch_name': batch_name,
            'logical_date': logical_date,
            'issue_no': issue_no,
            'attempt_no': attempt_no,
        }
        if operator is not None:
            original_params['operator'] = operator
        if extra_params:
            original_params.update(extra_params)

        try:
            resolve_explicit_batch(batch_name)
        except InvalidBatchName:
            self.record_rejection(
                raw_batch_name=batch_name,
                logical_date=logical_date, issue_no=issue_no,
                attempt_no=attempt_no, operator=operator,
                params=original_params)
            raise

        run_id = run_id or self._new_run_id('RUN-OP')
        payload = self._build_payload(
            run_id=run_id, trigger=Trigger.OPERATOR,
            batch_name=batch_name, logical_date=logical_date,
            issue_no=issue_no, attempt_no=attempt_no, operator=operator,
            directives=directives, params=original_params)
        task = self.submit_wrapper.s(id=run_id, **payload)
        self.huey.enqueue(task)
        return run_id

    def trigger_periodic(self, *, logical_date: str, issue_no: str,
                        attempt_no: int = 1, batch_name: str | None = None,
                        run_id: str | None = None,
                        directives: dict[str, Any] | None = None,
                        schedule: str = 'huey.crontab(minute=0,hour=8)',
                        extra_params: dict[str, Any] | None = None) -> str:
        """触发一次晨班周期调度（模拟 crontab 在某逻辑日期点火）。

        未给 ``batch_name`` 时，任务流水线会从设置取默认「晨班」。
        """
        original_params: dict[str, Any] = {
            'schedule': schedule,
            'logical_date': logical_date,
            'issue_no': issue_no,
            'attempt_no': attempt_no,
            'batch_name': batch_name,
            'settings_default_batch_name': self.settings.default_batch_name,
        }
        if extra_params:
            original_params.update(extra_params)

        run_id = run_id or self._new_run_id('RUN-P')
        payload = self._build_payload(
            run_id=run_id, trigger=Trigger.PERIODIC,
            batch_name=batch_name, logical_date=logical_date,
            issue_no=issue_no, attempt_no=attempt_no,
            operator='morning-crontab', directives=directives,
            params=original_params)
        task = self.periodic_wrapper.s(id=run_id, **payload)
        self.huey.enqueue(task)
        return run_id

    def redeliver(self, run_id: str, payload: dict[str, Any]) -> str:
        """用同一运行编号再次入队同一任务消息（模拟 at-least-once 重投）。"""
        wrapper = (self.periodic_wrapper if payload.get('trigger')
                   == Trigger.PERIODIC else self.submit_wrapper)
        task = wrapper.s(id=run_id, **payload)
        self.huey.enqueue(task)
        return run_id

    def drain(self, max_tasks: int = 100) -> list[Any]:
        """把队列中已入队的 Huey 任务逐个取出并真实执行。"""
        processed = []
        for _ in range(max_tasks):
            task = self.huey.dequeue()
            if task is None:
                break
            self.huey.execute(task)
            processed.append(task)
        return processed

    def submit_and_drain(self, **kwargs) -> dict[str, Any]:
        run_id = self.submit_manual(**kwargs)
        self.drain()
        return self.handoff.run(run_id).to_dict()

    def periodic_and_drain(self, **kwargs) -> dict[str, Any]:
        run_id = self.trigger_periodic(**kwargs)
        self.drain()
        return self.handoff.run(run_id).to_dict()

    # ------------------------------------------------------------------
    # 拒收留痕
    # ------------------------------------------------------------------
    def record_rejection(self, *, raw_batch_name: Any,
                         logical_date: str | None = None,
                         issue_no: str | None = None,
                         attempt_no: int | None = None,
                         operator: str | None = None,
                         params: dict[str, Any] | None = None,
                         reason: str = 'blank_batch_name') -> RejectionView:
        rejection_id = self.handoff.new_id('REJ')
        rejection = {
            'rejection_id': rejection_id,
            'ts': self.clock.iso(),
            'raw_batch_name': raw_batch_name,
            'reason': reason,
            'params': params or {
                'batch_name': raw_batch_name,
                'logical_date': logical_date,
                'issue_no': issue_no,
                'attempt_no': attempt_no,
                'operator': operator,
            },
        }
        self.handoff.append(
            'submission.rejected', kind=EventKind.DOMAIN,
            rejection=rejection, trigger=Trigger.OPERATOR,
            batch_name=raw_batch_name if isinstance(raw_batch_name, str) else None,
            logical_date=logical_date, issue_no=issue_no,
            attempt_no=attempt_no,
            detail={'reason': reason, 'rule': 'explicit_batch_name_non_blank'})
        return RejectionView(**rejection)

    # ------------------------------------------------------------------
    # 流水线
    # ------------------------------------------------------------------
    @staticmethod
    def _new_run_id(prefix: str) -> str:
        return '%s-%s' % (prefix, uuid.uuid4().hex[:12].upper())

    @staticmethod
    def _build_payload(*, run_id: str, trigger: str, batch_name: str | None,
                       logical_date: str, issue_no: str, attempt_no: int,
                       operator: str | None, directives: dict[str, Any] | None,
                       params: dict[str, Any]) -> dict[str, Any]:
        return {
            'run_id': run_id,
            'trigger': trigger,
            'batch_name': batch_name,
            'logical_date': logical_date,
            'issue_no': issue_no,
            'attempt_no': attempt_no,
            'operator': operator,
            'directives': directives or {},
            'params': params,
        }

    def _ctx(self, payload: dict[str, Any], batch_name: str | None = None,
             batch_source: str | None = None) -> dict[str, Any]:
        ctx = {
            'run_id': payload['run_id'],
            'trigger': payload['trigger'],
            'logical_date': payload['logical_date'],
            'issue_no': payload['issue_no'],
            'attempt_no': payload.get('attempt_no', 1),
            'task_name': ('daily_handoff.morning_shift_report'
                          if payload['trigger'] == Trigger.PERIODIC
                          else 'daily_handoff.submit_daily_report'),
        }
        if batch_name is not None:
            ctx['batch_name'] = batch_name
        if batch_source is not None:
            ctx['batch_source'] = batch_source
        return ctx

    def _is_terminal_run(self, run_id: str):
        try:
            view = self.handoff.run(run_id)
        except UnknownRunError:
            return None
        if view.status in (RunStatus.PUBLISHED, RunStatus.STOPPED,
                           RunStatus.UNACKNOWLEDGED):
            return view
        return None

    def _process_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = payload['run_id']

        # 幂等：同一 Huey 任务（同一 run_id）的重复投递只重放，不产生
        # 新的成品、回执或发布关系。
        previous = self._is_terminal_run(run_id)
        if previous is not None:
            self.handoff.append(
                'run.duplicate_delivery', kind=EventKind.DOMAIN,
                **self._ctx(payload, previous.batch_name,
                            previous.batch_source),
                detail={'reason': 'idempotent_replay',
                        'previous_status': previous.status,
                        'previous_publication_id':
                            previous.publication.publication_id
                            if previous.publication else None})
            outcome = {
                'run_id': run_id,
                'status': RunStatus.DUPLICATE,
                'replayed_status': previous.status,
                'duplicate': True,
                'publication_id': previous.publication.publication_id
                if previous.publication else None,
            }
            self._completed_cache[run_id] = outcome
            return outcome

        try:
            if payload['trigger'] == Trigger.OPERATOR:
                batch_name = resolve_explicit_batch(payload.get('batch_name'))
                batch_source = BatchSource.EXPLICIT
            else:
                batch_name, batch_source = resolve_periodic_batch(
                    payload.get('batch_name'), self.settings)
        except InvalidBatchName:
            self.record_rejection(
                raw_batch_name=payload.get('batch_name'),
                logical_date=payload.get('logical_date'),
                issue_no=payload.get('issue_no'),
                attempt_no=payload.get('attempt_no'),
                operator=payload.get('operator'),
                params=payload.get('params'))
            raise

        ctx = self._ctx(payload, batch_name, batch_source)
        directives = payload.get('directives') or {}
        original_params = payload.get('params') or {}

        self.handoff.append('stage.validated', kind=EventKind.STAGE,
                            stage=Stage.VALIDATED, **ctx,
                            detail={'batch_resolved': batch_name,
                                    'batch_source': batch_source})

        precheck = self._run_precheck(payload, ctx, directives)
        if not precheck['ok']:
            self.handoff.append(
                'stage.precheck_failed', kind=EventKind.STAGE,
                stage=Stage.PRECHECK, **ctx, detail=precheck)
            self._issue_failure_receipt(
                ctx, original_params, stop_point=StopPoint.BEFORE_WRITE,
                reason=precheck['reason'])
            return {'run_id': run_id, 'status': RunStatus.STOPPED,
                    'stop_point': StopPoint.BEFORE_WRITE}

        self.handoff.append('stage.precheck_passed', kind=EventKind.STAGE,
                            stage=Stage.PRECHECK, **ctx,
                            detail={'checks': precheck['checks']})

        stop_at = directives.get('stop_at')
        if stop_at is None and directives.get('stop_before_write'):
            stop_at = StopPoint.BEFORE_WRITE
        if stop_at == StopPoint.BEFORE_WRITE:
            reason = directives.get('reason') or (
                '前置检查已通过，流水线在写盘前的交接检查点停止')
            self.handoff.append(
                'run.stopped', kind=EventKind.DOMAIN, **ctx,
                stop_point=StopPoint.BEFORE_WRITE, reason=reason,
                detail={'stop_point': StopPoint.BEFORE_WRITE, 'reason': reason})
            receipt = self._issue_failure_receipt(
                ctx, original_params,
                stop_point=StopPoint.BEFORE_WRITE, reason=reason)
            return {'run_id': run_id, 'status': RunStatus.STOPPED,
                    'stop_point': StopPoint.BEFORE_WRITE,
                    'failure_receipt_id': receipt['receipt_id']}

        # 写真实成品（可读日报）。
        artifact = self._write_artifact(ctx, original_params)
        self.handoff.append('artifact.written', kind=EventKind.DOMAIN,
                             **ctx, artifact=artifact)
        self.handoff.append('stage.write_artifact', kind=EventKind.STAGE,
                            stage=Stage.WRITE_ARTIFACT, **ctx,
                            detail={'artifact_id': artifact['artifact_id'],
                                    'relpath': artifact['relpath'],
                                    'sha256': artifact['sha256']})

        # 向登记端领取逻辑出件号。
        claim = self.registry.claim(
            ctx['issue_no'], run_id, batch_name=batch_name)
        self.handoff.append('registry.claim_received', kind=EventKind.DOMAIN,
                            **ctx, claim=claim)
        self.handoff.append('stage.claim', kind=EventKind.STAGE,
                            stage=Stage.CLAIM, **ctx,
                            detail={'claim_id': claim['claim_id']})

        # 发送签收（可能被故障计划丢弃，登记端因此收不到）。
        ack = self.registry.send_signoff(claim, run_id, receipt_id=None)
        if ack is None:
            reason = directives.get('signoff_missing_reason') or (
                '日报成品已写盘可读，但登记端未收到该出件号的签收')
            self.handoff.append(
                'registry.signoff_missing', kind=EventKind.DOMAIN, **ctx,
                stop_point=StopPoint.AFTER_WRITE_NO_SIGNOFF, reason=reason,
                detail={'claim_id': claim['claim_id'],
                        'stop_point': StopPoint.AFTER_WRITE_NO_SIGNOFF})
            self.handoff.append('stage.signoff', kind=EventKind.STAGE,
                                stage=Stage.SIGNOFF, **ctx,
                                status='missing', detail={'delivered': False})
            return {'run_id': run_id, 'status': RunStatus.UNACKNOWLEDGED,
                    'stop_point': StopPoint.AFTER_WRITE_NO_SIGNOFF,
                    'artifact_id': artifact['artifact_id']}

        self.handoff.append('registry.signoff_received', kind=EventKind.DOMAIN,
                            **ctx, signoff=ack)
        self.handoff.append('stage.signoff', kind=EventKind.STAGE,
                            stage=Stage.SIGNOFF, **ctx,
                            status='acknowledged',
                            detail={'signoff_id': ack['signoff_id']})

        # 发布：只有走到这里才有实际发布记录与独立来源回执。
        publication_id = self.handoff.new_id('PUB')
        receipt_id = self.handoff.new_id('RCP-SRC')
        published_at = self.clock.iso()
        publication = {
            'publication_id': publication_id,
            'run_id': run_id,
            'receipt_id': receipt_id,
            'issue_no': ctx['issue_no'],
            'logical_date': ctx['logical_date'],
            'batch_name': batch_name,
            'batch_source': batch_source,
            'attempt_no': ctx['attempt_no'],
            'artifact_relpath': artifact['relpath'],
            'sha256': artifact['sha256'],
            'published_at': published_at,
        }
        self.handoff.append('publication.recorded', kind=EventKind.DOMAIN,
                            **ctx, publication=publication)
        self.handoff.append('stage.publish', kind=EventKind.STAGE,
                            stage=Stage.PUBLISH, **ctx,
                            detail={'publication_id': publication_id})

        receipt = {
            'receipt_id': receipt_id,
            'receipt_type': ReceiptType.SOURCE,
            'run_id': run_id,
            'task_id': run_id,
            'trigger': ctx['trigger'],
            'batch_name': batch_name,
            'batch_source': batch_source,
            'logical_date': ctx['logical_date'],
            'attempt_no': ctx['attempt_no'],
            'issue_no': ctx['issue_no'],
            'created_at': published_at,
            'original_params': original_params,
            'artifact': artifact,
            'publication_id': publication_id,
            'stop_point': None,
            'reason': None,
        }
        receipt_file = self.handoff.write_receipt_file(receipt)
        self.handoff.append('receipt.source_issued', kind=EventKind.DOMAIN,
                            **ctx, receipt=receipt, receipt_file=receipt_file)
        self.handoff.append('stage.done', kind=EventKind.STAGE,
                            stage=Stage.DONE, **ctx)

        outcome = {'run_id': run_id, 'status': RunStatus.PUBLISHED,
                   'publication_id': publication_id,
                   'receipt_id': receipt_id,
                   'artifact_id': artifact['artifact_id']}
        self._completed_cache[run_id] = outcome
        return outcome

    def _run_precheck(self, payload: dict[str, Any], ctx: dict[str, Any],
                      directives: dict[str, Any]) -> dict[str, Any]:
        checks = {
            'logical_date_present': bool(payload.get('logical_date')),
            'issue_no_present': bool(payload.get('issue_no')),
            'batch_resolved': bool(ctx.get('batch_name')),
            'settings_loaded': self.settings is not None,
        }
        forced_failure = directives.get('fail_precheck')
        ok = all(checks.values()) and not forced_failure
        reason = None if ok else (
            forced_failure or '前置检查未通过：%s'
            % [name for name, passed in checks.items() if not passed])
        return {'ok': ok, 'checks': checks, 'reason': reason}

    def _write_artifact(self, ctx: dict[str, Any],
                         original_params: dict[str, Any]) -> dict[str, Any]:
        artifact_id = self.handoff.new_id('ART')
        generated_at = self.clock.iso()
        content = render_daily_report(
            issue_no=ctx['issue_no'],
            logical_date=ctx['logical_date'],
            batch_name=ctx['batch_name'],
            trigger=ctx['trigger'],
            batch_source=ctx['batch_source'],
            attempt_no=ctx['attempt_no'],
            run_id=ctx['run_id'],
            task_name=ctx.get('task_name'),
            original_params=original_params,
            artifact_id=artifact_id,
            generated_at=generated_at,
        )
        filename = artifact_filename(
            logical_date=ctx['logical_date'], issue_no=ctx['issue_no'],
            run_id=ctx['run_id'])
        path = write_report_artifact(
            self.settings.reports_dir, content=content, filename=filename)
        checksum = sha256_file(path)
        relpath = path.relative_to(self.settings.state_path).as_posix()
        title = '%s %s' % (self.settings.report_title_prefix, ctx['issue_no'])
        return {
            'artifact_id': artifact_id,
            'run_id': ctx['run_id'],
            'issue_no': ctx['issue_no'],
            'logical_date': ctx['logical_date'],
            'batch_name': ctx['batch_name'],
            'batch_source': ctx['batch_source'],
            'attempt_no': ctx['attempt_no'],
            'filename': filename,
            'relpath': relpath,
            'sha256': checksum,
            'size': path.stat().st_size,
            'title': title,
            'written_at': generated_at,
        }

    def _issue_failure_receipt(self, ctx: dict[str, Any],
                               original_params: dict[str, Any], *,
                               stop_point: str,
                               reason: str) -> dict[str, Any]:
        receipt_id = self.handoff.new_id('RCP-FAIL')
        receipt = {
            'receipt_id': receipt_id,
            'receipt_type': ReceiptType.FAILURE,
            'run_id': ctx['run_id'],
            'task_id': ctx['run_id'],
            'trigger': ctx['trigger'],
            'batch_name': ctx['batch_name'],
            'batch_source': ctx['batch_source'],
            'logical_date': ctx['logical_date'],
            'attempt_no': ctx['attempt_no'],
            'issue_no': ctx['issue_no'],
            'created_at': self.clock.iso(),
            'original_params': original_params,
            'artifact': None,
            'publication_id': None,
            'stop_point': stop_point,
            'reason': reason,
        }
        receipt_file = self.handoff.write_receipt_file(receipt)
        self.handoff.append('receipt.failure_issued', kind=EventKind.DOMAIN,
                            **ctx, receipt=receipt, receipt_file=receipt_file)
        return receipt

    # ------------------------------------------------------------------
    # 查询便捷代理
    # ------------------------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        # 把 HandoffStore 的查询方法透传给台账（台账本身是 HandoffStore）。
        handoff = self.__dict__.get('handoff')
        if handoff is not None and hasattr(handoff, name):
            return getattr(handoff, name)
        raise AttributeError(name)
