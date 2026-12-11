"""交接设置：默认批名、目录与调度时刻。"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

from .constants import DEFAULT_BATCH_NAME


@dataclasses.dataclass(frozen=True)
class Settings:
    """日报交接的运行设置。

    ``default_batch_name`` 只服务于周期调度（以及显式声明使用设置
    默认值的领取流程）；操作员显式提交的批名即使是空白也不会用它
    兜底。
    """

    state_dir: str | os.PathLike[str] = 'daily_handoff_state'
    default_batch_name: str = DEFAULT_BATCH_NAME
    morning_hour: int = 8
    morning_minute: int = 0
    report_title_prefix: str = 'Huey 日报'
    #: 登记端签收投递是否默认成功；场景可按运行注入故障计划。
    registry_enabled: bool = True

    @property
    def state_path(self) -> Path:
        return Path(self.state_dir)

    @property
    def events_path(self) -> Path:
        return self.state_path / 'events.jsonl'

    @property
    def reports_dir(self) -> Path:
        return self.state_path / 'reports'

    @property
    def receipts_dir(self) -> Path:
        return self.state_path / 'receipts'

    @property
    def registry_dir(self) -> Path:
        return self.state_path / 'registry'

    @property
    def registry_state_path(self) -> Path:
        return self.registry_dir / 'registration.json'

    def cron_validate(self, timestamp) -> bool:
        """与 :func:`huey.crontab` 等价的晨班调度校验（默认每天 08:00）。"""
        return (
            hasattr(timestamp, 'hour')
            and timestamp.hour == self.morning_hour
            and timestamp.minute == self.morning_minute
        )

    @classmethod
    def from_env(cls, state_dir=None, **overrides) -> 'Settings':
        return cls(
            state_dir=state_dir or os.environ.get(
                'DAILY_HANDOFF_STATE', 'daily_handoff_state'),
            default_batch_name=os.environ.get(
                'DAILY_HANDOFF_DEFAULT_BATCH', DEFAULT_BATCH_NAME),
            **overrides,
        )


def validate_explicit_batch_name(batch_name) -> str:
    """执行「空白批名按原规则拒收」的校验，返回去空白后的批名。

    注意：返回值是 ``strip()`` 后的名字，但记录里同时保留操作员
    提交的原始字面值（见 ledger 的 rejection / 原参数记录），保证
    可追溯且不会把空白伪造成「晨班」。
    """
    if not isinstance(batch_name, str):
        from .errors import InvalidBatchName
        raise InvalidBatchName(batch_name)
    if not batch_name.strip():
        from .errors import InvalidBatchName
        raise InvalidBatchName(batch_name)
    return batch_name.strip()


def resolve_explicit_batch(batch_name) -> str:
    """解析操作员显式提交的批名；空白按原规则拒收。"""
    return validate_explicit_batch_name(batch_name)


def resolve_periodic_batch(batch_name, settings: Settings):
    """解析周期调度的批名。

    周期任务未携带批名时，从设置取得默认值「晨班」，来源标记为
    ``settings_default``；若显式携带了空白批名，同样拒收，绝不在
    记录里伪造默认晨班。
    """
    from .constants import BatchSource
    from .errors import InvalidBatchName

    if batch_name is None:
        return settings.default_batch_name, BatchSource.SETTINGS_DEFAULT
    if not isinstance(batch_name, str) or not batch_name.strip():
        raise InvalidBatchName(batch_name)
    return batch_name.strip(), BatchSource.EXPLICIT


def resolve_reclaim_batch(batch_name, settings: Settings):
    """「以默认设置重新领取」时的批名解析，等价于周期默认路径。"""
    return resolve_periodic_batch(batch_name, settings)
