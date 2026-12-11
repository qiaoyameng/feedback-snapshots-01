"""登记端（出件号领取与签收）。

:class:`RegistrationSide` 是「登记端」本身：持久化收到的领取与签收，
代表外部登记系统的真实收件状态。:class:`RegistryClient` 是日报
流水线使用的投递客户端，支持按运行注入「签收丢失」故障，用来
复现「本地成品已可读为日报 17D，但登记端未收到该出件号的签收」。

关键不变量：

* 签收只有真正到达登记端才会落账并返回确认；
* 领取按 ``(issue_no, run_id)`` 区分，同一逻辑出件号被不同运行
  重新领取时得到各自独立的领取令牌；
* 重复投递同一运行的签收是幂等的，不会产生第二条签收记录。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Callable

from .clock import Clock


class RegistrationSide:
    """登记端：保存领取记录与已收到的签收。"""

    def __init__(self, state_path: str | Path | None = None,
                 clock: Clock | None = None):
        self.state_path = Path(state_path) if state_path else None
        self.clock = clock or Clock()
        self._state: dict[str, Any] = {'claims': {}, 'signoffs': {}}
        if self.state_path and self.state_path.exists():
            self._state = json.loads(
                self.state_path.read_text(encoding='utf-8'))

    def _persist(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2,
                                 sort_keys=True) + '\n', encoding='utf-8')
        tmp.replace(self.state_path)

    def receive_claim(self, issue_no: str, run_id: str,
                       batch_name: str | None = None) -> dict[str, Any]:
        claim_id = 'CLM-%s' % uuid.uuid4().hex[:12].upper()
        record = {
            'claim_id': claim_id,
            'issue_no': issue_no,
            'run_id': run_id,
            'batch_name': batch_name,
            'received_at': self.clock.iso(),
            'signoff_received': False,
        }
        self._state['claims'][claim_id] = record
        self._persist()
        return dict(record)

    def receive_signoff(self, claim_id: str, run_id: str,
                        receipt_id: str | None = None) -> dict[str, Any]:
        claim = self._state['claims'].get(claim_id)
        if claim is None:
            raise KeyError('登记端没有领取记录：%s' % claim_id)
        if claim['run_id'] != run_id:
            raise ValueError(
                '签收运行 %s 与领取运行 %s 不一致' % (run_id, claim['run_id']))
        existing = self._state['signoffs'].get(claim_id)
        if existing is not None:
            # 幂等：同一领取的重复签收只确认一次。
            return dict(existing)
        record = {
            'signoff_id': 'SIG-%s' % uuid.uuid4().hex[:12].upper(),
            'claim_id': claim_id,
            'issue_no': claim['issue_no'],
            'run_id': run_id,
            'receipt_id': receipt_id,
            'received_at': self.clock.iso(),
        }
        self._state['signoffs'][claim_id] = record
        claim['signoff_received'] = True
        self._persist()
        return dict(record)

    def has_signoff(self, run_id: str) -> bool:
        return any(item['run_id'] == run_id
                   for item in self._state['signoffs'].values())

    def signoff_for_issue(self, issue_no: str) -> list[dict[str, Any]]:
        return [dict(item) for item in self._state['signoffs'].values()
                if item['issue_no'] == issue_no]

    def claims_for_issue(self, issue_no: str) -> list[dict[str, Any]]:
        return [dict(item) for item in self._state['claims'].values()
                if item['issue_no'] == issue_no]

    def snapshot(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._state, ensure_ascii=False))


class RegistryClient:
    """流水线侧的登记端客户端，带可编排的投递故障。"""

    def __init__(self, side: RegistrationSide | None = None,
                 drop_signoff_for: Callable[[dict[str, Any]], bool] | None = None,
                 fail_claim_for: Callable[[dict[str, Any]], bool] | None = None):
        self.side = side or RegistrationSide()
        # 返回 True 时，签收请求在投递途中丢失，登记端收不到。
        self._drop_signoff_for = drop_signoff_for
        self._fail_claim_for = fail_claim_for

    def claim(self, issue_no: str, run_id: str,
              batch_name: str | None = None) -> dict[str, Any]:
        request = {'issue_no': issue_no, 'run_id': run_id,
                   'batch_name': batch_name}
        if self._fail_claim_for and self._fail_claim_for(request):
            raise ConnectionError('登记端领取请求投递失败（注入故障）')
        return self.side.receive_claim(issue_no, run_id, batch_name)

    def send_signoff(self, claim: dict[str, Any], run_id: str,
                     receipt_id: str | None = None) -> dict[str, Any] | None:
        request = {'claim_id': claim['claim_id'], 'issue_no': claim['issue_no'],
                   'run_id': run_id, 'receipt_id': receipt_id}
        if self._drop_signoff_for and self._drop_signoff_for(request):
            # 投递丢失：登记端没有收到，返回 None 表示无签收确认。
            return None
        return self.side.receive_signoff(
            claim['claim_id'], run_id, receipt_id=receipt_id)
