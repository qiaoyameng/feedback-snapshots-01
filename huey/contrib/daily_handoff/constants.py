"""Huey 日报交接（daily report handoff）领域常量。

这套常量把题面中的业务概念固化为稳定的代码标识：

* 触发方式（操作员显式提交 / 周期调度）；
* 批名来源（操作员原参数 / 设置默认值「晨班」）；
* 流水线阶段与停止位置；
* 运行与发布状态。

中文展示标签集中在 :data:`LABELS`，网页与命令行共用，避免各处
各自翻译造成「同物多名」。
"""

from __future__ import annotations

#: 周期任务从设置中取得的默认批名（题面中的「晨班」）。
DEFAULT_BATCH_NAME = '晨班'

#: 日报逻辑出件号在场景中的样例编号。
SCENARIO_ISSUE_NO = '17D'

#: 场景使用的两个不同逻辑日期（两次周期调度）。
SCENARIO_DATE_D1 = '2026-12-11'
SCENARIO_DATE_D2 = '2026-12-12'


class Trigger:
    """任务触发方式。"""

    OPERATOR = 'operator'
    """操作员显式提交（批名来自操作员给出的原参数）。"""

    PERIODIC = 'periodic'
    """Huey 周期调度（批名缺省时来自设置默认值）。"""

    ALL = (OPERATOR, PERIODIC)


class BatchSource:
    """批名的来源，用于把「显示同为晨班」的两条任务区分开。"""

    EXPLICIT = 'explicit'
    """调用方在原参数中显式给出的批名（即使字面值也是「晨班」）。"""

    SETTINGS_DEFAULT = 'settings_default'
    """调用方未给批名，由设置中的默认值填充（晨班）。"""

    ALL = (EXPLICIT, SETTINGS_DEFAULT)


class Stage:
    """日报流水线阶段。"""

    SUBMITTED = 'submitted'
    VALIDATED = 'validated'
    PRECHECK = 'precheck'
    WRITE_ARTIFACT = 'write_artifact'
    CLAIM = 'claim'
    SIGNOFF = 'signoff'
    PUBLISH = 'publish'
    DONE = 'done'

    ORDER = (
        SUBMITTED,
        VALIDATED,
        PRECHECK,
        WRITE_ARTIFACT,
        CLAIM,
        SIGNOFF,
        PUBLISH,
        DONE,
    )


class StopPoint:
    """可查询的停止位置（题面要求「周期任务的……停止位置可以查询」）。"""

    BEFORE_WRITE = 'before_write'
    """前置检查通过后、写盘之前停止：没有本地成品。"""

    AFTER_WRITE_NO_SIGNOFF = 'after_write_no_signoff'
    """成品已写盘可读，但登记端未收到签收，流水线停在签收阶段。"""

    BLANK_BATCH_REJECTED = 'blank_batch_rejected'
    """显式提交的批名为空白，在参数校验阶段按原规则拒收。"""


class RunStatus:
    """一次任务运行的业务状态。"""

    RUNNING = 'running'
    """已有真实动作但尚未到达终态（如仅见 Huey 入队信号）。"""

    PUBLISHED = 'published'
    """成品已写、登记签收已确认、发布记录与来源回执齐备。"""

    STOPPED = 'stopped'
    """在约定停止位置受控停止（例如写盘前），留有失败回执。"""

    UNACKNOWLEDGED = 'unacknowledged'
    """本地成品可读，但登记端未确认签收，尚无发布关系。"""

    REJECTED = 'rejected'
    """提交被原规则拒收（例如空白批名）。"""

    DUPLICATE = 'duplicate'
    """同一运行的重复投递，幂等重放，不产生新成品/发布。"""


class ReceiptType:
    SOURCE = 'source'
    """来源回执：把已发日报追到原参数、真实成品与发布记录。"""

    FAILURE = 'failure'
    """失败回执：记录停止位置与原因，保留但不构成发布来源。"""


class EventKind:
    HUEY_SIGNAL = 'huey_signal'
    """Huey 真实信号（enqueued/executing/complete/error ...）。"""

    STAGE = 'stage'
    """业务流水线阶段事件。"""

    DOMAIN = 'domain'
    """领域记录事件（成品、回执、发布、登记、拒收等）。"""

    SYSTEM = 'system'


#: 事件名 -> 中文说明，供交接入口渲染「真实任务动作」。
EVENT_LABELS = {
    'huey.enqueued': 'Huey 任务入队',
    'huey.executing': 'Huey 开始执行',
    'huey.complete': 'Huey 执行完成',
    'huey.error': 'Huey 执行报错',
    'huey.scheduled': 'Huey 任务已调度',
    'stage.submitted': '提交任务',
    'stage.validated': '参数校验通过',
    'stage.precheck_passed': '前置检查通过',
    'stage.precheck_failed': '前置检查未通过',
    'stage.write_artifact': '写入日报成品',
    'stage.claim': '向登记端领取出件号',
    'stage.signoff': '向登记端发送签收',
    'stage.publish': '发布日报',
    'stage.done': '流水线完成',
    'run.stopped': '任务在停止位置停止',
    'run.duplicate_delivery': '重复投递（幂等重放）',
    'artifact.written': '成品已落盘',
    'receipt.source_issued': '开具来源回执',
    'receipt.failure_issued': '开具失败回执',
    'publication.recorded': '登记发布记录',
    'registry.claim_received': '登记端收到领取',
    'registry.signoff_received': '登记端收到签收',
    'registry.signoff_missing': '登记端未收到签收',
    'submission.rejected': '提交被拒收',
}

TRIGGER_LABELS = {
    Trigger.OPERATOR: '操作员提交',
    Trigger.PERIODIC: '周期调度',
}

BATCH_SOURCE_LABELS = {
    BatchSource.EXPLICIT: '操作员原参数指定',
    BatchSource.SETTINGS_DEFAULT: '设置默认值',
}

STOP_POINT_LABELS = {
    StopPoint.BEFORE_WRITE: '前置检查后、写盘前',
    StopPoint.AFTER_WRITE_NO_SIGNOFF: '写盘后、登记签收未达',
    StopPoint.BLANK_BATCH_REJECTED: '空白批名校验拒收',
}

RUN_STATUS_LABELS = {
    RunStatus.RUNNING: '进行中',
    RunStatus.PUBLISHED: '已发布',
    RunStatus.STOPPED: '已停止（未写成品）',
    RunStatus.UNACKNOWLEDGED: '成品可读、签收缺失、未发布',
    RunStatus.REJECTED: '已拒收',
    RunStatus.DUPLICATE: '重复投递重放',
}
