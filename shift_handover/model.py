import dataclasses
import enum
from datetime import date, datetime
from typing import List


class ShiftCode(enum.Enum):
    MORNING = "MORNING"
    EVENING = "EVENING"


class ReportStatus(enum.Enum):
    # 试算：新视图中可查询，但永远不能作为正式读口内容
    TRIAL = "TRIAL"
    # 已签准：新版数据与整班覆盖回执齐备，等待授权
    APPROVED = "APPROVED"
    # 已发布：旧正式读口上的正式版本
    PUBLISHED = "PUBLISHED"


@dataclasses.dataclass(frozen=True)
class ShiftWindow:
    start: datetime
    end: datetime

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment <= self.end


@dataclasses.dataclass(frozen=True)
class ShiftReport:
    view_name: str
    shift_date: date
    shift_code: ShiftCode
    version: int
    status: ReportStatus
    window: ShiftWindow
    payload: str


@dataclasses.dataclass(frozen=True)
class ReportEvent:
    view_name: str
    shift_date: date
    shift_code: ShiftCode
    version: int
    event_time: datetime
    payload: str


@dataclasses.dataclass(frozen=True)
class CoverageReceipt:
    view_name: str
    shift_date: date
    shift_code: ShiftCode
    version: int
    expected_window: ShiftWindow
    actual_window: ShiftWindow
    row_count: int
    out_of_window_rows: int
    issued_at: datetime

    @property
    def covers_full_shift(self) -> bool:
        return (
            self.row_count > 0
            and self.out_of_window_rows == 0
            and self.actual_window == self.expected_window
        )


@dataclasses.dataclass(frozen=True)
class ReadGrant:
    view_name: str
    shift_date: date
    shift_code: ShiftCode
    version: int
    granted_at: datetime


@dataclasses.dataclass(frozen=True)
class ShiftReadResult:
    """一次逐班读口查询的完整回执：报告正文加覆盖证明。"""

    report: ShiftReport
    coverage: CoverageReceipt
    served_from_new_view: bool
    events: List[ReportEvent]
