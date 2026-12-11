"""Huey 日报交接的回归套件。

覆盖题面要求的两种触发（操作员显式提交 / 晨班周期调度）以及全部
交接不变量：

* 已发日报追到操作员原参数与真正成品，来源回执独立可查；
* 周期任务默认批名「晨班」来自设置，停止位置可查询且无发布关系；
* 空白批名显式提交按原规则拒收，记录中不伪造默认晨班；
* 同一逻辑出件号重新领取并发布后，新出件有独立来源，历史日报与
  失败回执保留；
* 本地成品可读但登记端未签收时，同号重复请求不会增加发布记录；
* 两次不同逻辑日期的周期调度，尝试编号/成品/发布关系各自可查；
* 调换结果顺序、重新打开台账后，区别仍能从实际产物与交接记录核对；
* CLI 与网页交接入口（纯路由 + 可选真实 HTTP）可用。

运行::

    .venv/bin/python -m pytest -q -o addopts= huey/tests/test_daily_handoff.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from huey.contrib.daily_handoff import (
    DEFAULT_BATCH_NAME,
    O1_RUN_ID,
    P1_RUN_ID,
    P2_RUN_ID,
    P3_RUN_ID,
    BatchSource,
    DailyHandoffService,
    FixedClock,
    HandoffStore,
    InvalidBatchName,
    RegistrationSide,
    RegistryClient,
    RunStatus,
    ServerThread,
    StopPoint,
    Trigger,
    dispatch,
    render_html,
    run_acceptance_scenario,
)
from huey.contrib.daily_handoff.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[2]
D1 = '2026-12-11'
D2 = '2026-12-12'
ISSUE = '17D'


# ---------------------------------------------------------------------------
# 共用夹具
# ---------------------------------------------------------------------------

@pytest.fixture()
def scenario(tmp_path):
    state = tmp_path / 'handoff-state'
    result = run_acceptance_scenario(state)
    return result


@pytest.fixture()
def store(scenario):
    return HandoffStore.open(scenario.state_dir)


def _service_with_fault(tmp_path, *, drop_runs=(), clock_start='2026-12-12T08:00:00'):
    state = tmp_path / 'state'
    clock = FixedClock(clock_start)
    side = RegistrationSide(state / 'registry' / 'registration.json', clock=clock)
    dropped = set(drop_runs)
    client = RegistryClient(
        side=side,
        drop_signoff_for=lambda request: request.get('run_id') in dropped)
    service = DailyHandoffService(
        state_dir=state, clock=clock,
        registry_client=client, registry_side=side)
    return service, state, clock, side


# ---------------------------------------------------------------------------
# 1. 完整场景的总账
# ---------------------------------------------------------------------------

def test_full_scenario_has_exact_run_ledger(scenario, store):
    assert scenario.counts['events'] >= 40
    assert scenario.counts == {
        'events': scenario.counts['events'],
        'runs': 4,
        'artifacts': 3,
        'receipts': 3,
        'publications': 2,
        'rejections': 1,
        'sources': 2,
    }
    by_id = {run.run_id: run for run in store.runs()}

    p1 = by_id[P1_RUN_ID]
    assert p1.trigger == Trigger.PERIODIC
    assert p1.batch_name == DEFAULT_BATCH_NAME == '晨班'
    assert p1.batch_source == BatchSource.SETTINGS_DEFAULT
    assert p1.logical_date == D1 and p1.attempt_no == 1
    assert p1.status == RunStatus.STOPPED
    assert p1.stop_point == StopPoint.BEFORE_WRITE
    assert p1.artifact is None and p1.publication is None
    assert p1.failure_receipt is not None
    assert p1.failure_receipt.receipt_type == 'failure'

    o1 = by_id[O1_RUN_ID]
    assert o1.trigger == Trigger.OPERATOR
    assert o1.batch_name == '晨班'
    assert o1.batch_source == BatchSource.EXPLICIT
    assert o1.status == RunStatus.PUBLISHED
    assert o1.publication.publication_id == 'PUB-0001'
    assert o1.receipt.receipt_id == 'RCP-SRC-0001'
    assert o1.artifact.artifact_id == 'ART-0001'

    p2 = by_id[P2_RUN_ID]
    assert p2.trigger == Trigger.PERIODIC
    assert p2.batch_name == '晨班'
    assert p2.batch_source == BatchSource.SETTINGS_DEFAULT
    assert p2.logical_date == D2 and p2.attempt_no == 1
    assert p2.status == RunStatus.UNACKNOWLEDGED
    assert p2.stop_point == StopPoint.AFTER_WRITE_NO_SIGNOFF
    assert p2.artifact is not None and p2.artifact.issue_no == ISSUE
    assert p2.publication is None and p2.receipt is None
    assert p2.duplicate_delivery_count == 1

    p3 = by_id[P3_RUN_ID]
    assert p3.trigger == Trigger.PERIODIC
    assert p3.batch_source == BatchSource.SETTINGS_DEFAULT
    assert p3.logical_date == D2 and p3.attempt_no == 2
    assert p3.status == RunStatus.PUBLISHED
    assert p3.publication.publication_id == 'PUB-0002'
    assert p3.receipt.receipt_id == 'RCP-SRC-0002'
    assert p3.artifact.artifact_id == 'ART-0003'

    assert len(store.publications()) == 2
    assert len(store.rejections()) == 1


# ---------------------------------------------------------------------------
# 2. 已发日报追到操作员原参数与真正成品
# ---------------------------------------------------------------------------

def test_published_report_traces_to_operator_params_and_real_artifact(scenario, store):
    sources = store.source_entries(issue_no=ISSUE)
    operator_sources = [item for item in sources if item['run_id'] == O1_RUN_ID]
    assert len(operator_sources) == 1
    source = operator_sources[0]

    assert source['trigger'] == Trigger.OPERATOR
    assert source['batch_name'] == '晨班'
    assert source['batch_source'] == BatchSource.EXPLICIT
    assert source['publication_id'] == 'PUB-0001'
    assert source['receipt_id'] == 'RCP-SRC-0001'
    assert source['artifact_checksum_ok'] is True

    # 操作员给的原参数逐字保留（含原始批名字面量与附加字段）。
    params = source['original_params']
    assert params['batch_name'] == '晨班'
    assert params['logical_date'] == D1
    assert params['issue_no'] == ISSUE
    assert params['attempt_no'] == 1
    assert params['operator'] == 'operator-li'
    assert params['channel'] == 'huey-daily-console'
    assert params['memo'] == '操作员指定晨班批次'

    artifact = source['artifact']
    artifact_path = scenario.state_dir / artifact['relpath']
    assert artifact_path.exists()
    assert artifact['sha256'] == __import__('hashlib').sha256(
        artifact_path.read_bytes()).hexdigest()

    doc = store.read_report(run_id=O1_RUN_ID)
    assert doc.artifact.relpath == artifact['relpath']
    assert 'Huey 日报 17D' in doc.text
    assert '**晨班**' in doc.text
    assert '操作员原参数' in doc.text
    assert 'operator-li' in doc.text

    # 真实 Huey 任务动作：入队/执行/完成，任务 ID 即运行编号。
    signals = store.real_task_actions(run_id=O1_RUN_ID)
    names = [row['event'] for row in signals]
    assert 'huey.enqueued' in names
    assert 'huey.executing' in names
    assert 'huey.complete' in names
    for row in signals:
        assert row['detail']['huey_task_id'] == O1_RUN_ID
        assert row['task_name'] == 'daily_handoff.submit_daily_report'


# ---------------------------------------------------------------------------
# 3. 周期默认名、停止位置可查，且无发布关系
# ---------------------------------------------------------------------------

def test_periodic_default_name_and_stop_point_queryable_without_publish(scenario, store):
    service = scenario.service
    assert DEFAULT_BATCH_NAME == '晨班'

    # 晨班调度时刻由设置/crontab 共同决定：每天 08:00 点火。
    assert service.is_morning_firing(datetime(2026, 12, 11, 8, 0))
    assert service.is_morning_firing(datetime(2026, 12, 12, 8, 0))
    assert not service.is_morning_firing(datetime(2026, 12, 11, 7, 59))
    periodic_classes = [
        task for task in service.huey.read_periodic(datetime(2026, 12, 11, 8, 0))
    ]
    assert any(type(task).__name__ == 'daily_handoff.morning_shift_report'
               for task in periodic_classes)

    p1 = store.run(P1_RUN_ID)
    assert p1.batch_name == '晨班'
    assert p1.batch_source == BatchSource.SETTINGS_DEFAULT
    assert p1.stop_point == StopPoint.BEFORE_WRITE
    assert '写盘前' in p1.stop_reason

    # 失败回执记录停止位置与周期任务原参数（含设置默认名）。
    failure = p1.failure_receipt
    assert failure.receipt_type == 'failure'
    assert failure.stop_point == StopPoint.BEFORE_WRITE
    assert failure.publication_id is None and failure.artifact is None
    assert failure.original_params['batch_name'] is None
    assert failure.original_params['settings_default_batch_name'] == '晨班'

    # 严格来源与发布关系中都没有 P1。
    assert not [item for item in store.source_entries() if item['run_id'] == P1_RUN_ID]
    assert not [p for p in store.publications() if p.run_id == P1_RUN_ID]

    audit = store.source_audit()
    excluded = {item['run_id']: item for item in audit['excluded_runs']}
    assert P1_RUN_ID in excluded
    assert excluded[P1_RUN_ID]['stop_point'] == 'before_write'
    assert excluded[P1_RUN_ID]['has_publish_relation'] is False
    assert excluded[P1_RUN_ID]['has_artifact'] is False

    # 旧网页按批名的错误口径会把 P1 列进去——证明修复前的误列确实存在，
    # 而交接入口的严格口径将其剔除。
    legacy_ids = {item['run_id'] for item in store.naive_name_based_sources()}
    assert P1_RUN_ID in legacy_ids
    assert O1_RUN_ID in legacy_ids


# ---------------------------------------------------------------------------
# 4. 空白批名显式提交按原规则拒收，不伪造默认晨班
# ---------------------------------------------------------------------------

def test_blank_explicit_batch_rejected_without_forging_default(tmp_path):
    service, state, clock, side = _service_with_fault(tmp_path)

    with pytest.raises(InvalidBatchName) as excinfo:
        service.submit_manual(
            batch_name='   ', logical_date=D1, issue_no='18D',
            operator='operator-wang', run_id='RUN-BLANK-1')
    assert '晨班' in str(excinfo.value)

    rejections = service.rejections()
    assert len(rejections) == 1
    rejection = rejections[0]
    assert rejection.raw_batch_name == '   '
    assert rejection.reason == 'blank_batch_name'
    assert rejection.params['batch_name'] == '   '

    # 拒收没有产生任何运行/成品/回执/发布，更没有被填上默认晨班。
    assert service.runs() == []
    assert service.artifacts() == []
    assert service.receipts() == []
    assert service.publications() == []

    # 默认名只属于周期路径；显式空白在周期路径同样拒收。
    from huey.contrib.daily_handoff.settings import (
        resolve_periodic_batch, resolve_explicit_batch)
    assert resolve_periodic_batch(None, service.settings) == ('晨班', 'settings_default')
    with pytest.raises(InvalidBatchName):
        resolve_explicit_batch('')
    with pytest.raises(InvalidBatchName):
        resolve_periodic_batch('  ', service.settings)


def test_blank_batch_rejected_inside_huey_task_records_error_action(tmp_path):
    service, state, clock, side = _service_with_fault(tmp_path)
    payload = service._build_payload(
        run_id='RUN-BLANK-TASK', trigger=Trigger.OPERATOR,
        batch_name='', logical_date=D1, issue_no='18D', attempt_no=1,
        operator=None, directives={}, params={'batch_name': ''})
    task = service.submit_wrapper.s(id='RUN-BLANK-TASK', **payload)
    service.huey.enqueue(task)
    service.drain()

    error_actions = service.actions(
        run_id='RUN-BLANK-TASK', event='huey.error', kind='huey_signal')
    assert len(error_actions) == 1
    assert 'InvalidBatchName' in error_actions[0]['detail']['error']
    # 任务内兜底校验也留下一条拒收记录（入口拒收测试覆盖同步路径）。
    assert len(service.rejections()) >= 1
    assert service.publications() == []


# ---------------------------------------------------------------------------
# 5. 同号重新领取 -> 独立来源；历史日报与失败回执保留
# ---------------------------------------------------------------------------

def test_same_issue_reclaim_creates_independent_source_and_keeps_history(scenario, store):
    sources_17d = store.source_entries(issue_no=ISSUE)
    assert [item['run_id'] for item in sources_17d] == [O1_RUN_ID, P3_RUN_ID]

    first, second = sources_17d
    assert first['publication_id'] != second['publication_id']
    assert first['receipt_id'] != second['receipt_id']
    assert first['artifact']['artifact_id'] != second['artifact']['artifact_id']
    assert first['artifact']['relpath'] != second['artifact']['relpath']
    assert first['batch_source'] == BatchSource.EXPLICIT
    assert second['batch_source'] == BatchSource.SETTINGS_DEFAULT
    assert second['attempt_no'] == 2

    # 两份成品文件都在磁盘上且校验通过。
    for item in sources_17d:
        path = scenario.state_dir / item['artifact']['relpath']
        assert path.exists()
        assert item['artifact_checksum_ok']

    # 先发日报的来源回执与 D1 失败回执作为独立文件保留。
    assert (scenario.state_dir / 'receipts' / 'RCP-SRC-0001.json').exists()
    assert (scenario.state_dir / 'receipts' / 'RCP-FAIL-0001.json').exists()
    failure = store.run(P1_RUN_ID).failure_receipt
    assert failure.receipt_id == 'RCP-FAIL-0001'

    # 登记端：17D 有三次领取（O1/P2/P3），只有 O1 与 P3 的签收到达。
    side = scenario.service.registry_side
    claim_runs = {c['run_id'] for c in side.claims_for_issue(ISSUE)}
    assert claim_runs == {O1_RUN_ID, P2_RUN_ID, P3_RUN_ID}
    signoff_runs = {s['run_id'] for s in side.signoff_for_issue(ISSUE)}
    assert signoff_runs == {O1_RUN_ID, P3_RUN_ID}

    # P2 的本地 17D 成品始终可读，但从未获得发布关系。
    p2_doc = store.read_report(run_id=P2_RUN_ID)
    assert 'Huey 日报 17D' in p2_doc.text
    assert store.run(P2_RUN_ID).publication is None


# ---------------------------------------------------------------------------
# 6. 未签收成品 + 同号重复请求：实际发布记录只有一次
# ---------------------------------------------------------------------------

def test_duplicate_same_number_request_after_missing_signoff_keeps_one_publish(tmp_path):
    service, state, clock, side = _service_with_fault(
        tmp_path, drop_runs={'P2-DUP'})

    # 先发的操作员 17D 日报正常发布（全场景中唯一的既有发布）。
    service.submit_manual(
        batch_name='晨班', logical_date=D1, issue_no=ISSUE,
        run_id='O1-DUP', operator='operator-li')
    service.drain()
    assert len(service.publications()) == 1

    # 周期任务 D2 写出可读 17D，但签收被丢弃。
    service.trigger_periodic(
        logical_date=D2, issue_no=ISSUE, attempt_no=1, run_id='P2-DUP')
    service.drain()
    p2 = service.run('P2-DUP')
    assert p2.status == RunStatus.UNACKNOWLEDGED
    assert p2.artifact is not None and p2.publication is None
    assert 'Huey 日报 17D' in service.read_report(run_id='P2-DUP').text
    assert len(service.publications()) == 1

    artifact_count = len(service.artifacts())

    # 随后同号请求到来：同一运行消息重复投递一次。
    payload = service._build_payload(
        run_id='P2-DUP', trigger=Trigger.PERIODIC, batch_name=None,
        logical_date=D2, issue_no=ISSUE, attempt_no=1,
        operator='morning-crontab', directives={},
        params={'logical_date': D2, 'issue_no': ISSUE, 'attempt_no': 1})
    service.redeliver('P2-DUP', payload)
    service.drain()

    p2_after = service.run('P2-DUP')
    assert p2_after.duplicate_delivery_count == 1
    assert p2_after.status == RunStatus.UNACKNOWLEDGED
    assert len(service.runs()) == 2  # O1-DUP 与 P2-DUP，不产生第三个运行
    assert len(service.artifacts()) == artifact_count
    assert len(service.publications()) == 1  # 实际发布记录仍只有一次
    assert service.actions(run_id='P2-DUP', event='run.duplicate_delivery')

    # 已发布运行的重复投递同样幂等：不产生第二条发布/来源。
    o1_payload = service._build_payload(
        run_id='O1-DUP', trigger=Trigger.OPERATOR, batch_name='晨班',
        logical_date=D1, issue_no=ISSUE, attempt_no=1,
        operator='operator-li', directives={},
        params={'batch_name': '晨班', 'logical_date': D1,
                'issue_no': ISSUE, 'attempt_no': 1})
    service.redeliver('O1-DUP', o1_payload)
    service.drain()
    assert len(service.publications()) == 1
    assert len(service.source_entries()) == 1
    assert service.run('O1-DUP').duplicate_delivery_count == 1


# ---------------------------------------------------------------------------
# 7. 两次周期调度不同逻辑日期：尝试/成品/发布各自可查 + 换序/重开
# ---------------------------------------------------------------------------

def test_two_periodic_dates_are_distinct_and_survive_reorder_and_reopen(tmp_path):
    service, state, clock, side = _service_with_fault(tmp_path)

    service.trigger_periodic(
        logical_date=D1, issue_no='21D', attempt_no=1, run_id='PERIODIC-D1',
        directives={'stop_before_write': True})
    service.drain()
    service.trigger_periodic(
        logical_date=D2, issue_no='22D', attempt_no=1, run_id='PERIODIC-D2')
    service.drain()

    periodic_runs = service.runs(trigger=Trigger.PERIODIC)
    assert [run.logical_date for run in periodic_runs] == [D1, D2]
    d1, d2 = periodic_runs
    assert d1.attempt_no == d2.attempt_no == 1
    assert d1.batch_name == d2.batch_name == '晨班'
    assert d1.batch_source == d2.batch_source == BatchSource.SETTINGS_DEFAULT
    assert d1.status == RunStatus.STOPPED and d1.artifact is None
    assert d2.status == RunStatus.PUBLISHED and d2.artifact is not None
    assert d2.publication is not None

    # 按日期过滤各自独立。
    assert [r.run_id for r in service.runs(logical_date=D1)] == ['PERIODIC-D1']
    assert [r.run_id for r in service.runs(logical_date=D2)] == ['PERIODIC-D2']

    # 调换结果顺序后，仍能按 ID 核对每个运行的真实区别。
    reversed_runs = list(reversed(service.runs()))
    facts = {run.run_id: run for run in reversed_runs}
    assert facts['PERIODIC-D1'].stop_point == StopPoint.BEFORE_WRITE
    assert facts['PERIODIC-D1'].publication is None
    assert facts['PERIODIC-D1'].artifact is None
    assert facts['PERIODIC-D2'].artifact.relpath
    assert facts['PERIODIC-D2'].publication.publication_id

    reversed_sources = list(reversed(service.source_entries()))
    assert [item['run_id'] for item in reversed_sources] == ['PERIODIC-D2']

    # 重新打开台账（新的只读 store 与新服务），事实完全一致。
    reopened = HandoffStore.open(state)
    reopened_by_id = {run.run_id: run for run in reopened.runs()}
    assert reopened_by_id['PERIODIC-D1'].status == RunStatus.STOPPED
    assert reopened_by_id['PERIODIC-D1'].stop_point == 'before_write'
    assert reopened_by_id['PERIODIC-D2'].status == RunStatus.PUBLISHED
    assert reopened_by_id['PERIODIC-D2'].artifact.sha256 == (
        service.run('PERIODIC-D2').artifact.sha256)
    assert reopened.publications()[0].run_id == 'PERIODIC-D2'

    reopened_service = DailyHandoffService.reopen(state)
    assert len(reopened_service.source_entries()) == 1
    assert reopened_service.run('PERIODIC-D1').failure_receipt is not None

    # 实际产物文件在重开后仍可读取。
    doc = reopened.read_report(run_id='PERIODIC-D2')
    assert 'Huey 日报 22D' in doc.text
    assert (state / doc.artifact.relpath).exists()


def test_full_scenario_facts_survive_reopen_and_result_reorder(scenario, store):
    # 重开一个全新只读台账，倒序核对四条运行与两条独立来源。
    reopened = HandoffStore.open(scenario.state_dir)
    runs_desc = {run.run_id: run for run in reversed(reopened.runs())}
    assert runs_desc[P1_RUN_ID].stop_point == 'before_write'
    assert runs_desc[O1_RUN_ID].publication.publication_id == 'PUB-0001'
    assert runs_desc[P2_RUN_ID].status == 'unacknowledged'
    assert runs_desc[P3_RUN_ID].publication.publication_id == 'PUB-0002'

    sources_desc = list(reversed(reopened.source_entries()))
    assert [item['run_id'] for item in sources_desc] == [P3_RUN_ID, O1_RUN_ID]
    for item in sources_desc:
        assert item['artifact_checksum_ok']


# ---------------------------------------------------------------------------
# 8. CLI 交接入口
# ---------------------------------------------------------------------------

def test_cli_query_entry_points(tmp_path, capsys):
    state = tmp_path / 'cli-state'
    assert cli_main(['scenario', '--state-dir', str(state), '--json']) == 0
    out = capsys.readouterr().out
    scenario_json = json.loads(out)
    assert scenario_json['counts']['sources'] == 2

    assert cli_main(['sources', '--state-dir', str(state), '--json']) == 0
    sources = json.loads(capsys.readouterr().out)
    assert {item['run_id'] for item in sources} == {O1_RUN_ID, P3_RUN_ID}

    assert cli_main(['rejections', '--state-dir', str(state), '--json']) == 0
    rejections = json.loads(capsys.readouterr().out)
    assert len(rejections) == 1
    assert rejections[0]['raw_batch_name'] == '   '

    assert cli_main(['report', '--state-dir', str(state),
                     '--run', P2_RUN_ID]) == 0
    report_text = capsys.readouterr().out
    assert 'Huey 日报 17D' in report_text
    assert P2_RUN_ID in report_text

    assert cli_main(['audit', '--state-dir', str(state), '--json']) == 0
    audit = json.loads(capsys.readouterr().out)
    excluded_ids = {item['run_id'] for item in audit['excluded_runs']}
    assert {P1_RUN_ID, P2_RUN_ID} <= excluded_ids

    assert cli_main(['runs', '--state-dir', str(state), '--json']) == 0
    runs = json.loads(capsys.readouterr().out)
    assert len(runs) == 4

    # 歧义出件号 17D 且未指定运行时，CLI 以非零码提示定位方式。
    assert cli_main(['report', '--state-dir', str(state), '17D']) == 2


def test_cli_module_invocation_subprocess(tmp_path):
    state = tmp_path / 'sub-state'
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, '-m', 'huey.contrib.daily_handoff',
         'scenario', '--state-dir', str(state)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert '严格成品来源（2 条' in proc.stdout
    proc2 = subprocess.run(
        [sys.executable, '-m', 'huey.contrib.daily_handoff',
         'publications', '--state-dir', str(state)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc2.returncode == 0, proc2.stderr
    assert 'PUB-0001' in proc2.stdout and 'PUB-0002' in proc2.stdout


# ---------------------------------------------------------------------------
# 9. 网页交接入口（纯路由 + 可选真实 HTTP）
# ---------------------------------------------------------------------------

def test_web_dispatch_renders_truthful_handoff(scenario):
    state = scenario.state_dir
    page = dispatch(state, '/', {})
    assert page.status == 200
    html_text = page.body.decode('utf-8')
    for token in ('Huey 日报 · 交接入口', '晨班', ISSUE, P1_RUN_ID,
                  '前置检查后、写盘前', '来源回执', '真实任务动作',
                  'REJ-0001', '成品来源', '独立来源'):
        assert token in html_text, token

    sources_resp = dispatch(state, '/api/sources', {})
    assert sources_resp.status == 200
    sources = json.loads(sources_resp.body)
    assert {item['run_id'] for item in sources} == {O1_RUN_ID, P3_RUN_ID}

    audit = json.loads(dispatch(state, '/api/audit', {}).body)
    assert {item['run_id'] for item in audit['excluded_runs']} == {
        P1_RUN_ID, P2_RUN_ID}

    report = dispatch(state, '/report', {'run_id': [P2_RUN_ID]})
    assert report.status == 200
    assert 'Huey 日报 17D' in report.body.decode('utf-8')

    receipt = dispatch(state, '/receipt',
                       {'receipt_id': ['RCP-FAIL-0001']})
    assert receipt.status == 200
    assert 'before_write' in receipt.body.decode('utf-8')

    ambiguous = dispatch(state, '/report', {'issue_no': ['17D']})
    assert '同号多份日报' in ambiguous.body.decode('utf-8')

    assert dispatch(state, '/api/nope', {}).status == 404
    for route in ('/api/state', '/api/runs', '/api/actions',
                  '/api/real-actions', '/api/reports', '/api/receipts',
                  '/api/publications', '/api/rejections'):
        assert dispatch(state, route, {}).status == 200, route


def test_render_html_is_self_contained_and_order_independent(scenario):
    html_first = render_html(scenario.state_dir)
    reopened = HandoffStore.open(scenario.state_dir)
    html_second = render_html(scenario.state_dir, reopened)
    # 同一台账重开渲染结果一致（排序由序号/ID 决定）。
    assert html_first == html_second


def test_live_web_server_if_socket_bind_allowed(scenario):
    try:
        with ServerThread(scenario.state_dir) as server:
            base = 'http://127.0.0.1:%d' % server.port
            with urllib.request.urlopen(base + '/api/sources', timeout=10) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            assert len(data) == 2
            with urllib.request.urlopen(base + '/', timeout=10) as resp:
                assert resp.status == 200
                assert '交接入口' in resp.read().decode('utf-8')
    except (PermissionError, OSError) as exc:
        pytest.skip('当前沙箱禁止绑定监听端口：%r' % exc)


# ---------------------------------------------------------------------------
# 10. 顶层别名包
# ---------------------------------------------------------------------------

def test_top_level_dailyhandoff_alias_matches_canonical():
    import dailyhandoff as alias
    from huey.contrib import daily_handoff as canonical

    assert alias.DailyHandoffService is canonical.DailyHandoffService
    assert alias.HandoffStore is canonical.HandoffStore
    assert alias.run_acceptance_scenario is canonical.run_acceptance_scenario
    assert alias.DEFAULT_BATCH_NAME == '晨班'
