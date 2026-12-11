"""题面事件链的确定性场景编排（也是回归与 CLI demo 的共用脚本）。

时间线（逻辑日期与运行编号固定，便于逐条核对）：

* D1=2026-12-11 08:00 周期调度 P1：默认批名「晨班」，前置检查通过，
  在写盘前停止 -> 失败回执，无成品、无发布关系；
* D1 08:10 操作员 O1：显式批名「晨班」、出件号 17D -> 真实成品、
  签收、发布 PUB-0001 与独立来源回执（先发日报）；
* D1 09:00 另一条操作员提交显式空白批名 -> 按原规则拒收并留原始值；
* D2=2026-12-12 08:00 周期调度 P2：默认「晨班」、出件号 17D、尝试 1
  -> 本地成品可读取为日报 17D，但登记端签收被故障丢弃；
* 随后同一出件号 17D 的同号请求（同一 Huey 运行的重复投递）到达 ->
  幂等重放，不新增成品/发布；
* D2 09:30 以默认设置带同一逻辑出件号 17D 重新领取 P3（尝试 2）且
  确已发布 -> 新发布 PUB-0002 与独立来源；O1 先发日报与 P1 失败回执
  均保留。
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path
from typing import Any

from .clock import FixedClock
from .constants import SCENARIO_DATE_D1, SCENARIO_DATE_D2, SCENARIO_ISSUE_NO, Trigger
from .errors import InvalidBatchName
from .registry import RegistrationSide, RegistryClient
from .service import DailyHandoffService
from .settings import Settings

O1_RUN_ID = 'RUN-OP-20261211-17D'
P1_RUN_ID = 'RUN-P-20261211-MORNING-1'
P2_RUN_ID = 'RUN-P-20261212-MORNING-1'
P3_RUN_ID = 'RUN-P-20261212-RECLAIM-2'

BLANK_RUN_HINT = 'RUN-OP-BLANK-REJECTED'


@dataclasses.dataclass
class ScenarioResult:
    service: DailyHandoffService
    state_dir: Path
    run_ids: dict[str, str]
    blank_rejection: dict[str, Any] | None
    counts: dict[str, int]

    def summary(self) -> dict[str, Any]:
        store = self.service.handoff
        audit = store.source_audit()
        return {
            'state_dir': str(self.state_dir),
            'run_ids': self.run_ids,
            'counts': self.counts,
            'sources': [
                {
                    'run_id': item['run_id'],
                    'issue_no': item['issue_no'],
                    'logical_date': item['logical_date'],
                    'batch_name': item['batch_name'],
                    'batch_source': item['batch_source'],
                    'attempt_no': item['attempt_no'],
                    'publication_id': item['publication_id'],
                    'receipt_id': item['receipt_id'],
                    'artifact': item['artifact']['relpath'],
                    'checksum_ok': item['artifact_checksum_ok'],
                }
                for item in audit['sources']
            ],
            'excluded_runs': audit['excluded_runs'],
            'rejections': [r.to_dict() for r in store.rejections()],
        }


def build_scenario_service(state_dir: str | Path, *, reset: bool = True,
                           clock: FixedClock | None = None,
                           drop_signoff_runs: set[str] | None = None
                           ) -> DailyHandoffService:
    """构造带场景故障计划的服务（签收仅对指定运行丢失）。"""
    state_path = Path(state_dir)
    if reset and state_path.exists():
        shutil.rmtree(state_path)
    clock = clock or FixedClock('2026-12-11T07:59:00')
    settings = Settings(state_dir=state_path)
    side = RegistrationSide(settings.registry_state_path, clock=clock)
    dropped = set(drop_signoff_runs or {P2_RUN_ID})
    client = RegistryClient(
        side=side,
        drop_signoff_for=lambda request: request.get('run_id') in dropped)
    return DailyHandoffService(
        settings=settings, clock=clock,
        registry_client=client, registry_side=side)


def run_acceptance_scenario(state_dir: str | Path | None = None, *,
                            reset: bool = True,
                            clock: FixedClock | None = None
                            ) -> ScenarioResult:
    """执行完整题面场景，返回可直接查询的结果对象。"""
    state_path = Path(state_dir or 'daily_handoff_state')
    service = build_scenario_service(state_path, reset=reset, clock=clock)
    clock = service.clock  # type: ignore[assignment]

    # --- P1：D1 周期调度，默认晨班，写盘前停止 -----------------------
    clock.set('2026-12-11T08:00:00')
    p1_params = {
        'schedule': 'huey.crontab(minute=0,hour=8)',
        'logical_date': SCENARIO_DATE_D1,
        'issue_no': SCENARIO_ISSUE_NO,
        'attempt_no': 1,
        'batch_name': None,
        'settings_default_batch_name': '晨班',
        'scenario_role': 'periodic_precheck_stop_before_write',
    }
    p1_payload = service._build_payload(
        run_id=P1_RUN_ID, trigger=Trigger.PERIODIC, batch_name=None,
        logical_date=SCENARIO_DATE_D1, issue_no=SCENARIO_ISSUE_NO,
        attempt_no=1, operator='morning-crontab',
        directives={'stop_before_write': True}, params=p1_params)
    p1_task = service.periodic_wrapper.s(id=P1_RUN_ID, **p1_payload)
    service.huey.enqueue(p1_task)
    service.drain()

    # --- O1：操作员显式批名「晨班」，已发布 ---------------------------
    clock.set('2026-12-11T08:10:00')
    service.submit_manual(
        batch_name='晨班', logical_date=SCENARIO_DATE_D1,
        issue_no=SCENARIO_ISSUE_NO, attempt_no=1,
        operator='operator-li', run_id=O1_RUN_ID,
        extra_params={'channel': 'huey-daily-console',
                      'memo': '操作员指定晨班批次'})
    service.drain()

    # --- 空白批名显式提交：拒收，不伪造默认晨班 -----------------------
    clock.set('2026-12-11T09:00:00')
    blank_rejection = None
    try:
        service.submit_manual(
            batch_name='   ', logical_date=SCENARIO_DATE_D1,
            issue_no='18D', attempt_no=1, operator='operator-wang',
            run_id=BLANK_RUN_HINT,
            extra_params={'channel': 'huey-daily-console'})
    except InvalidBatchName as exc:
        blank_rejection = {
            'error': type(exc).__name__,
            'raw_batch_name': exc.raw_batch_name,
        }

    # --- P2：D2 周期调度，成品 17D 可读但签收丢失 ----------------------
    clock.set('2026-12-12T08:00:00')
    p2_params = {
        'schedule': 'huey.crontab(minute=0,hour=8)',
        'logical_date': SCENARIO_DATE_D2,
        'issue_no': SCENARIO_ISSUE_NO,
        'attempt_no': 1,
        'batch_name': None,
        'settings_default_batch_name': '晨班',
        'scenario_role': 'periodic_artifact_without_signoff',
    }
    p2_payload = service._build_payload(
        run_id=P2_RUN_ID, trigger=Trigger.PERIODIC, batch_name=None,
        logical_date=SCENARIO_DATE_D2, issue_no=SCENARIO_ISSUE_NO,
        attempt_no=1, operator='morning-crontab',
        directives={}, params=p2_params)
    p2_task = service.periodic_wrapper.s(id=P2_RUN_ID, **p2_payload)
    service.huey.enqueue(p2_task)
    service.drain()

    # --- 同号请求到来：同一运行重复投递，幂等重放 ---------------------
    clock.set('2026-12-12T08:05:00')
    service.redeliver(P2_RUN_ID, p2_payload)
    service.drain()

    # --- P3：默认设置带同一逻辑出件号重新领取，确已发布 ---------------
    clock.set('2026-12-12T09:30:00')
    p3_params = {
        'schedule': 'huey.crontab(minute=0,hour=8)',
        'logical_date': SCENARIO_DATE_D2,
        'issue_no': SCENARIO_ISSUE_NO,
        'attempt_no': 2,
        'batch_name': None,
        'settings_default_batch_name': '晨班',
        'scenario_role': 'reclaim_same_issue_published_independent_source',
        'reclaims_run': P2_RUN_ID,
    }
    p3_payload = service._build_payload(
        run_id=P3_RUN_ID, trigger=Trigger.PERIODIC, batch_name=None,
        logical_date=SCENARIO_DATE_D2, issue_no=SCENARIO_ISSUE_NO,
        attempt_no=2, operator='morning-crontab',
        directives={}, params=p3_params)
    p3_task = service.periodic_wrapper.s(id=P3_RUN_ID, **p3_payload)
    service.huey.enqueue(p3_task)
    service.drain()

    counts = {
        'events': len(service.handoff.events),
        'runs': len(service.handoff.runs()),
        'artifacts': len(service.handoff.artifacts()),
        'receipts': len(service.handoff.receipts()),
        'publications': len(service.handoff.publications()),
        'rejections': len(service.handoff.rejections()),
        'sources': len(service.handoff.source_entries()),
    }
    return ScenarioResult(
        service=service, state_dir=state_path,
        run_ids={
            'operator_first_published': O1_RUN_ID,
            'periodic_d1_stopped_before_write': P1_RUN_ID,
            'periodic_d2_artifact_unacked': P2_RUN_ID,
            'periodic_d2_reclaim_published': P3_RUN_ID,
            'blank_submission_rejected': BLANK_RUN_HINT,
        },
        blank_rejection=blank_rejection,
        counts=counts,
    )
