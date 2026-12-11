import asyncio
import functools
from datetime import date, datetime

import pytest

from databases import Database
from shift_handover import (
    CoverageNotQualified,
    CutoverService,
    PublishRejected,
    ReadPortIntegrityError,
    ReportEvent,
    ReportStatus,
    ReportStore,
    ShiftCode,
    ShiftReport,
    ShiftWindow,
)
from shift_handover.service import NEW_VIEW, OLD_VIEW

DAY = date(2026, 12, 12)
NOW = datetime(2026, 12, 13, 9, 0, 0)

MORNING_WINDOW = ShiftWindow(
    start=datetime(2026, 12, 12, 8, 0, 0),
    end=datetime(2026, 12, 12, 20, 0, 0),
)
EVENING_WINDOW = ShiftWindow(
    start=datetime(2026, 12, 12, 20, 0, 0),
    end=datetime(2026, 12, 13, 8, 0, 0),
)

MORNING_EVENTS = [
    datetime(2026, 12, 12, 8, 0, 0),
    datetime(2026, 12, 12, 12, 30, 0),
    datetime(2026, 12, 12, 20, 0, 0),
]
EVENING_EVENTS = [
    datetime(2026, 12, 12, 20, 0, 0),
    datetime(2026, 12, 12, 23, 0, 0),
    datetime(2026, 12, 13, 2, 0, 0),
    datetime(2026, 12, 13, 8, 0, 0),
]


def run_async(wrapped_func):
    @functools.wraps(wrapped_func)
    def wrapper(*args, **kwargs):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(wrapped_func(*args, **kwargs))
        finally:
            loop.close()

    return wrapper


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "handover.db"


@pytest.fixture
def database(db_path):
    db = Database(f"sqlite+aiosqlite:///{db_path}")
    return db


async def start_service(database):
    await database.connect()
    store = ReportStore(database)
    await store.create_schema()
    return CutoverService(database, store)


async def seed_version(
    store,
    view_name,
    shift_code,
    version,
    status,
    window,
    event_times,
    *,
    with_coverage=False,
    issued_at=NOW,
):
    report = ShiftReport(
        view_name=view_name,
        shift_date=DAY,
        shift_code=shift_code,
        version=version,
        status=status,
        window=window,
        payload=f"{view_name}:{shift_code.value}:v{version}:{status.value}",
    )
    await store.upsert_report(report)
    for index, event_time in enumerate(event_times):
        await store.append_event(
            ReportEvent(
                view_name=view_name,
                shift_date=DAY,
                shift_code=shift_code,
                version=version,
                event_time=event_time,
                payload=f"event-{index}",
            )
        )
    if with_coverage:
        receipt = _build_receipt(report, event_times, issued_at)
        await store.save_coverage(receipt)
    return report


def _build_receipt(report, event_times, issued_at):
    from shift_handover import CoverageReceipt

    actual_window = ShiftWindow(
        start=min(event_times),
        end=max(event_times),
    )
    out_of_window = [
        moment for moment in event_times if not report.window.contains(moment)
    ]
    return CoverageReceipt(
        view_name=report.view_name,
        shift_date=report.shift_date,
        shift_code=report.shift_code,
        version=report.version,
        expected_window=report.window,
        actual_window=actual_window,
        row_count=len(event_times),
        out_of_window_rows=len(out_of_window),
        issued_at=issued_at,
    )


async def seed_old_published(store):
    await seed_version(
        store,
        OLD_VIEW,
        ShiftCode.MORNING,
        1,
        ReportStatus.PUBLISHED,
        MORNING_WINDOW,
        MORNING_EVENTS,
        with_coverage=True,
    )
    await seed_version(
        store,
        OLD_VIEW,
        ShiftCode.EVENING,
        1,
        ReportStatus.PUBLISHED,
        EVENING_WINDOW,
        EVENING_EVENTS,
        with_coverage=True,
    )


async def seed_new_view(store, morning_times, evening_times):
    await seed_version(
        store,
        NEW_VIEW,
        ShiftCode.MORNING,
        2,
        ReportStatus.TRIAL,
        MORNING_WINDOW,
        morning_times,
    )
    await seed_version(
        store,
        NEW_VIEW,
        ShiftCode.EVENING,
        2,
        ReportStatus.TRIAL,
        EVENING_WINDOW,
        evening_times,
    )


@run_async
async def test_openable_view_with_trial_only_is_not_a_readable_port(database):
    service = await start_service(database)
    await seed_old_published(service.store)
    await seed_new_view(service.store, MORNING_EVENTS, EVENING_EVENTS)

    probe = await service.probe_view(NEW_VIEW, DAY)

    morning_probe = probe.probe_for(ShiftCode.MORNING)
    evening_probe = probe.probe_for(ShiftCode.EVENING)
    # 两班在新视图都“能打开”，但没有任何整班覆盖回执，不构成可读业务口。
    assert morning_probe.openable and evening_probe.openable
    assert not morning_probe.readable and not evening_probe.readable
    assert not probe.all_shifts_readable()

    # 读口没有被“能打开”误导：两班仍读旧正式版，晚班试算内容不会流出。
    for shift_code in (ShiftCode.MORNING, ShiftCode.EVENING):
        result = await service.read_shift(DAY, shift_code)
        assert result.report.view_name == OLD_VIEW
        assert result.report.status is ReportStatus.PUBLISHED
        assert result.coverage.covers_full_shift
        assert result.served_from_new_view is False

    await database.disconnect()


@run_async
async def test_morning_cutover_publishes_new_while_evening_keeps_old(database):
    service = await start_service(database)
    await seed_old_published(service.store)
    await seed_new_view(service.store, MORNING_EVENTS, EVENING_EVENTS)

    morning_receipt = await service.approve_shift(
        NEW_VIEW, DAY, ShiftCode.MORNING, 2, NOW
    )
    assert morning_receipt.covers_full_shift
    grant = await service.publish_shift(
        NEW_VIEW, DAY, ShiftCode.MORNING, 2, NOW
    )
    assert grant.version == 2

    morning = await service.read_shift(DAY, ShiftCode.MORNING)
    evening = await service.read_shift(DAY, ShiftCode.EVENING)

    # 早班：新版，带整班覆盖回执和逐班数据
    assert morning.served_from_new_view is True
    assert morning.report.view_name == NEW_VIEW
    assert morning.report.version == 2
    assert morning.report.status is ReportStatus.PUBLISHED
    assert morning.coverage.covers_full_shift
    assert [event.event_time for event in morning.events] == MORNING_EVENTS

    # 晚班：旧版，完整覆盖；同一时刻两个班各自身处唯一的正式版本
    assert evening.served_from_new_view is False
    assert evening.report.view_name == OLD_VIEW
    assert evening.report.version == 1
    assert evening.coverage.covers_full_shift
    assert [event.event_time for event in evening.events] == EVENING_EVENTS

    await database.disconnect()


@run_async
async def test_one_out_of_window_row_blocks_evening_approval_and_publish(database):
    service = await start_service(database)
    await seed_old_published(service.store)
    dirty_evening = EVENING_EVENTS + [datetime(2026, 12, 12, 19, 0, 0)]
    await seed_new_view(service.store, MORNING_EVENTS, dirty_evening)

    # 一笔窗口外数据：签准直接被拒
    with pytest.raises(CoverageNotQualified):
        await service.approve_shift(NEW_VIEW, DAY, ShiftCode.EVENING, 2, NOW)

    # 修正数据：清掉脏事件，补入全部落在晚班窗口内的干净数据
    await service.database.execute(
        """
        DELETE FROM shift_report_events
        WHERE view_name = :view_name
          AND shift_date = :shift_date
          AND shift_code = :shift_code
          AND version = :version
        """,
        values={
            "view_name": NEW_VIEW,
            "shift_date": DAY.isoformat(),
            "shift_code": ShiftCode.EVENING.value,
            "version": 2,
        },
    )
    for index, event_time in enumerate(EVENING_EVENTS):
        await service.store.append_event(
            ReportEvent(
                view_name=NEW_VIEW,
                shift_date=DAY,
                shift_code=ShiftCode.EVENING,
                version=2,
                event_time=event_time,
                payload=f"clean-{index}",
            )
        )
    receipt = await service.approve_shift(NEW_VIEW, DAY, ShiftCode.EVENING, 2, NOW)
    assert receipt.covers_full_shift

    # 签准之后再混入一笔窗口外数据：发布时复核仍须拒绝
    await service.store.append_event(
        ReportEvent(
            view_name=NEW_VIEW,
            shift_date=DAY,
            shift_code=ShiftCode.EVENING,
            version=2,
            event_time=datetime(2026, 12, 12, 19, 0, 0),
            payload="late-row",
        )
    )
    with pytest.raises(PublishRejected):
        await service.publish_shift(NEW_VIEW, DAY, ShiftCode.EVENING, 2, NOW)

    # 没有授权：晚班继续读旧版，且仍是完整覆盖
    assert (
        await service.store.get_granted_version(NEW_VIEW, DAY, ShiftCode.EVENING)
    ) is None
    evening = await service.read_shift(DAY, ShiftCode.EVENING)
    assert evening.report.view_name == OLD_VIEW
    assert evening.coverage.covers_full_shift

    await database.disconnect()


@run_async
async def test_failed_publish_rolls_back_and_old_port_survives_restart(
    database, db_path, monkeypatch
):
    service = await start_service(database)
    await seed_old_published(service.store)
    await seed_new_view(service.store, MORNING_EVENTS, EVENING_EVENTS)
    await service.approve_shift(NEW_VIEW, DAY, ShiftCode.MORNING, 2, NOW)

    async def failing_save_grant(self, grant):
        raise RuntimeError("grant table write failed mid-publish")

    monkeypatch.setattr(ReportStore, "save_grant", failing_save_grant)
    with pytest.raises(RuntimeError):
        await service.publish_shift(NEW_VIEW, DAY, ShiftCode.MORNING, 2, NOW)
    monkeypatch.undo()

    # 事务整体回滚：无授权、状态停在 APPROVED，新视图数据本身保留
    assert (
        await service.store.get_granted_version(NEW_VIEW, DAY, ShiftCode.MORNING)
    ) is None
    pending = await service.store.get_report(
        NEW_VIEW, DAY, ShiftCode.MORNING, 2
    )
    assert pending.status is ReportStatus.APPROVED
    evening_trial = await service.store.get_report(
        NEW_VIEW, DAY, ShiftCode.EVENING, 2
    )
    assert evening_trial.status is ReportStatus.TRIAL

    # 旧正式读口仍提供两班已发版本
    for shift_code in (ShiftCode.MORNING, ShiftCode.EVENING):
        result = await service.read_shift(DAY, shift_code)
        assert result.report.view_name == OLD_VIEW
        assert result.report.version == 1
        assert result.coverage.covers_full_shift

    await database.disconnect()

    # 重启：不依赖任何内存状态，试算/签准数据和“无授权”事实都不被误清
    restarted_db = Database(f"sqlite+aiosqlite:///{db_path}")
    restarted = await start_service(restarted_db)
    for shift_code in (ShiftCode.MORNING, ShiftCode.EVENING):
        assert (
            await restarted.store.get_granted_version(NEW_VIEW, DAY, shift_code)
        ) is None
        result = await restarted.read_shift(DAY, shift_code)
        assert result.report.view_name == OLD_VIEW
        assert result.coverage.covers_full_shift
    assert (
        await restarted.store.get_report(NEW_VIEW, DAY, ShiftCode.EVENING, 2)
    ).status is ReportStatus.TRIAL
    await restarted_db.disconnect()


@run_async
async def test_qualified_both_shifts_actually_cut_over_and_survive_restart(
    database, db_path
):
    service = await start_service(database)
    await seed_old_published(service.store)
    await seed_new_view(service.store, MORNING_EVENTS, EVENING_EVENTS)

    for shift_code in (ShiftCode.MORNING, ShiftCode.EVENING):
        receipt = await service.approve_shift(NEW_VIEW, DAY, shift_code, 2, NOW)
        assert receipt.covers_full_shift
        await service.publish_shift(NEW_VIEW, DAY, shift_code, 2, NOW)

    for shift_code, expected_events in (
        (ShiftCode.MORNING, MORNING_EVENTS),
        (ShiftCode.EVENING, EVENING_EVENTS),
    ):
        result = await service.read_shift(DAY, shift_code)
        assert result.served_from_new_view is True
        assert result.report.view_name == NEW_VIEW
        assert result.report.version == 2
        assert result.report.status is ReportStatus.PUBLISHED
        assert result.coverage.covers_full_shift
        assert result.coverage.out_of_window_rows == 0
        assert [event.event_time for event in result.events] == expected_events

    await database.disconnect()

    # 重启后授权与覆盖回执仍在，读口继续稳定指向新版
    restarted_db = Database(f"sqlite+aiosqlite:///{db_path}")
    restarted = await start_service(restarted_db)
    for shift_code in (ShiftCode.MORNING, ShiftCode.EVENING):
        assert await restarted.store.get_granted_version(
            NEW_VIEW, DAY, shift_code
        ) == 2
        result = await restarted.read_shift(DAY, shift_code)
        assert result.report.view_name == NEW_VIEW
        assert result.coverage.covers_full_shift
    await restarted_db.disconnect()


@run_async
async def test_read_port_rejects_version_without_full_coverage_receipt(database):
    service = await start_service(database)
    await seed_old_published(service.store)
    await seed_new_view(service.store, MORNING_EVENTS, EVENING_EVENTS)

    # 破坏旧版早班的覆盖证明：读口必须拒绝输出不完整版本
    await service.database.execute(
        """
        DELETE FROM shift_coverage_receipts
        WHERE view_name = :view_name
          AND shift_date = :shift_date
          AND shift_code = :shift_code
          AND version = :version
        """,
        values={
            "view_name": OLD_VIEW,
            "shift_date": DAY.isoformat(),
            "shift_code": ShiftCode.MORNING.value,
            "version": 1,
        },
    )
    with pytest.raises(ReadPortIntegrityError):
        await service.read_shift(DAY, ShiftCode.MORNING)

    # 晚班不受影响，仍是完整旧版
    evening = await service.read_shift(DAY, ShiftCode.EVENING)
    assert evening.report.view_name == OLD_VIEW
    assert evening.coverage.covers_full_shift

    await database.disconnect()


@run_async
async def test_old_published_reports_carry_full_shift_proofs(database):
    service = await start_service(database)
    await seed_old_published(service.store)

    old_probe = await service.probe_view(OLD_VIEW, DAY)
    assert old_probe.all_shifts_readable()
    for probe in old_probe.probes:
        assert probe.readable
        assert probe.coverage.row_count > 0
        assert probe.coverage.actual_window == probe.coverage.expected_window

    await database.disconnect()
