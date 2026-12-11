import dataclasses
from datetime import date, datetime
from typing import List, Optional

from databases import Database

from .model import (
    CoverageReceipt,
    ReadGrant,
    ReportStatus,
    ShiftCode,
    ShiftReadResult,
    ShiftReport,
    ShiftWindow,
)
from .storage import ReportStore

OLD_VIEW = "daily_report_v1"
NEW_VIEW = "daily_report_v2"
OLD_PUBLISHED_VERSION = 1

ALL_SHIFTS = (ShiftCode.MORNING, ShiftCode.EVENING)


class CutoverError(Exception):
    """切换流程的业务基类异常。"""


class ViewNotReady(CutoverError):
    """视图读口探测未通过：缺报告或缺整班覆盖回执。"""


class CoverageNotQualified(CutoverError):
    """整班覆盖不合格：窗口外存在数据或实际窗口与班次窗口不一致。"""


class PublishRejected(CutoverError):
    """发布被拒：签准状态、数据窗口或覆盖回执在发布时复核失败。"""


class ReadPortIntegrityError(CutoverError):
    """读口完整性被破坏：即将返回的版本拿不出整班覆盖证明。"""


@dataclasses.dataclass(frozen=True)
class ShiftProbe:
    """单个班次的读口探测结果。视图能打开只是前提，不是结论。"""

    shift_code: ShiftCode
    report: Optional[ShiftReport]
    coverage: Optional[CoverageReceipt]

    @property
    def openable(self) -> bool:
        return self.report is not None

    @property
    def readable(self) -> bool:
        return (
            self.report is not None
            and self.coverage is not None
            and self.coverage.covers_full_shift
        )


@dataclasses.dataclass(frozen=True)
class ViewProbe:
    view_name: str
    shift_date: date
    probes: List[ShiftProbe]

    def all_shifts_readable(self) -> bool:
        return len(self.probes) == len(ALL_SHIFTS) and all(
            probe.readable for probe in self.probes
        )

    def probe_for(self, shift_code: ShiftCode) -> ShiftProbe:
        for probe in self.probes:
            if probe.shift_code is shift_code:
                return probe
        raise KeyError(shift_code)


class CutoverService:
    """
    日报入口切换服务。

    路由规则只有一条：某个班在 shift_read_grants 中存在完整授权，才走新版视图，
    否则一律走旧正式视图。授权在单个事务内与发布状态同时落库，进程不持有任何
    内存开关，因此重启后试算数据与授权都不会丢失或被误清。
    """

    def __init__(self, database: Database, store: Optional[ReportStore] = None) -> None:
        self.database = database
        self.store = store if store is not None else ReportStore(database)

    async def probe_view(self, view_name: str, shift_date: date) -> ViewProbe:
        probes: List[ShiftProbe] = []
        for shift_code in ALL_SHIFTS:
            report = await self.store.get_report(
                view_name, shift_date, shift_code, version=2
            )
            if report is None and view_name == OLD_VIEW:
                report = await self.store.get_report(
                    view_name, shift_date, shift_code, OLD_PUBLISHED_VERSION
                )
            coverage = await self.store.get_coverage(
                view_name,
                shift_date,
                shift_code,
                report.version if report is not None else 2,
            )
            probes.append(ShiftProbe(shift_code, report, coverage))
        return ViewProbe(view_name, shift_date, probes)

    async def approve_shift(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
        now: datetime,
    ) -> CoverageReceipt:
        """
        班签准：核对逐笔数据全部落在班次窗口内，签发整班覆盖回执并置为 APPROVED。
        存在任何一笔窗口外数据都不予签准。
        """
        report = await self._require_report(view_name, shift_date, shift_code, version)
        receipt = await self._evaluate_coverage(report, now)
        if not receipt.covers_full_shift:
            raise CoverageNotQualified(
                f"{shift_code.value} 班新版覆盖不合格："
                f"窗口外 {receipt.out_of_window_rows} 笔，"
                f"实际窗口 {receipt.actual_window} 不等于班次窗口 {receipt.expected_window}"
            )
        await self.store.save_coverage(receipt)
        await self.store.update_status(
            view_name, shift_date, shift_code, version, ReportStatus.APPROVED
        )
        return receipt

    async def publish_shift(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
        now: datetime,
    ) -> ReadGrant:
        """
        发布新版本。授权写入与状态翻转必须在同一事务内提交：
        中途任何一步失败都会整体回滚，绝不会留下“新视图已就绪但无完整授权”的状态。
        """
        async with self.database.transaction():
            report = await self._require_report(
                view_name, shift_date, shift_code, version
            )
            if report.status is not ReportStatus.APPROVED:
                raise PublishRejected(
                    f"{shift_code.value} 班新版未签准，当前状态 {report.status.value}"
                )

            # 发布时复核：签准之后数据若被改动（混入窗口外记录），照样拒绝切换。
            receipt = await self._evaluate_coverage(report, now)
            if not receipt.covers_full_shift:
                raise PublishRejected(
                    f"{shift_code.value} 班新版存在窗口外数据 "
                    f"{receipt.out_of_window_rows} 笔，禁止发布"
                )
            stored = await self.store.get_coverage(
                view_name, shift_date, shift_code, version
            )
            if stored is None or not stored.covers_full_shift:
                raise PublishRejected(
                    f"{shift_code.value} 班缺少签准时签发的完整覆盖回执"
                )

            grant = ReadGrant(
                view_name=view_name,
                shift_date=shift_date,
                shift_code=shift_code,
                version=version,
                granted_at=now,
            )
            await self.store.save_grant(grant)
            await self.store.update_status(
                view_name, shift_date, shift_code, version, ReportStatus.PUBLISHED
            )
        return grant

    async def read_shift(
        self, shift_date: date, shift_code: ShiftCode
    ) -> ShiftReadResult:
        """
        业务读口：按班路由。

        有完整授权走新版，否则走旧正式版。无论走哪一版，返回前都重新核对
        覆盖回执与逐笔数据，保证同一班读到的只能是完整旧版或完整新版，
        试算内容永远不会从这里流出。
        """
        granted_version = await self.store.get_granted_version(
            NEW_VIEW, shift_date, shift_code
        )
        if granted_version is not None:
            view_name = NEW_VIEW
            version = granted_version
            served_from_new_view = True
        else:
            view_name = OLD_VIEW
            version = OLD_PUBLISHED_VERSION
            served_from_new_view = False

        report = await self.store.get_report(
            view_name, shift_date, shift_code, version
        )
        if report is None or report.status is not ReportStatus.PUBLISHED:
            raise ReadPortIntegrityError(
                f"{shift_code.value} 班在 {view_name} 上没有已发布版本"
            )

        coverage = await self.store.get_coverage(
            view_name, shift_date, shift_code, version
        )
        if coverage is None or not coverage.covers_full_shift:
            raise ReadPortIntegrityError(
                f"{shift_code.value} 班 {view_name} v{version} 拿不出整班覆盖回执"
            )

        events = await self.store.list_events(
            view_name, shift_date, shift_code, version
        )
        out_of_window = [
            event for event in events if not report.window.contains(event.event_time)
        ]
        if out_of_window:
            raise ReadPortIntegrityError(
                f"{shift_code.value} 班 {view_name} v{version} 含 "
                f"{len(out_of_window)} 笔窗口外数据，读口拒绝输出"
            )

        return ShiftReadResult(
            report=report,
            coverage=coverage,
            served_from_new_view=served_from_new_view,
            events=events,
        )

    async def _require_report(
        self,
        view_name: str,
        shift_date: date,
        shift_code: ShiftCode,
        version: int,
    ) -> ShiftReport:
        report = await self.store.get_report(
            view_name, shift_date, shift_code, version
        )
        if report is None:
            raise ViewNotReady(
                f"视图 {view_name} 中查不到 {shift_date} {shift_code.value} "
                f"v{version} 报告"
            )
        return report

    async def _evaluate_coverage(
        self, report: ShiftReport, now: datetime
    ) -> CoverageReceipt:
        events = await self.store.list_events(
            report.view_name,
            report.shift_date,
            report.shift_code,
            report.version,
        )
        out_of_window = [
            event for event in events if not report.window.contains(event.event_time)
        ]
        if events:
            actual_window = ShiftWindow(
                start=min(event.event_time for event in events),
                end=max(event.event_time for event in events),
            )
        else:
            actual_window = ShiftWindow(start=now, end=now)
        return CoverageReceipt(
            view_name=report.view_name,
            shift_date=report.shift_date,
            shift_code=report.shift_code,
            version=report.version,
            expected_window=report.window,
            actual_window=actual_window,
            row_count=len(events),
            out_of_window_rows=len(out_of_window),
            issued_at=now,
        )
