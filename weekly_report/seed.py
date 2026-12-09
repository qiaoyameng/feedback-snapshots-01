"""题面样件数据（v1 首次发布口径）。

日历锚定 2026-12-10（题面“今天”）所在批次：样件周取已结束的
2026-W49（2026-11-30 周一 至 2026-12-06 周日）。

v1 样件日 2026-11-30：
- A 与 B 同一分钟 09:00 的两张维修单，A 实测耗时 0（真零），B 耗时 4；
- C 已列计划但未取得读数；
- 当天覆盖 2/3，中位耗时 2。

另设 2026-12-02 全天未交日报（折线缺口）、12-03 实测 6、12-04 实测 12，
以及上一周 2026-W48 的一张工单，用于证明补签不会读开无关日期。

更正口径（由 ``store.DateCorrectionSignoff`` 执行）：
补签 SIGN-20261210-01 批准 B 改到次日 2026-12-01；该日另有 E 实测 10。
"""

from __future__ import annotations

from .model import (
    DayPartition,
    SubmissionStatus,
    Ticket,
    TicketState,
    WeekRollup,
    compute_week_stats,
)

SAMPLE_WEEK = "2026-W49"
PRIOR_WEEK = "2026-W48"

SAMPLE_DAY = "2026-11-30"
NEXT_DAY = "2026-12-01"
MISSING_REPORT_DAY = "2026-12-02"

SIGNOFF_ID = "SIGN-20261210-01"
SIGNOFF_APPROVED_AT = "2026-12-10T09:20:00"
SIGNOFF_REASON = "值班补签：工单 B 获准顺延至次日（2026-12-01）处理"

PUBLISH_ID_V1 = "REL-2026-W49-V1"
CORRECTION_ID = "COR-2026-W49-SIGN-20261210-01"

BUILD_TIME_V1 = "2026-12-10T09:05:00"
BUILD_TIME_V2 = "2026-12-10T09:30:00"
LEDGER_TIME_RESEND = "2026-12-10T09:35:00"


def _ticket_a() -> Ticket:
    return Ticket(
        ticket_id="WX-20261130-001",
        original_doc_id="YJ-20261130-A",
        source_doc="值班维修原件单 20261130-001",
        service_date=SAMPLE_DAY,
        original_time="2026-11-30T09:00:00",
        minute_key="2026-11-30 09:00",
        item="循环水泵启停异常，到场即时恢复",
        state=TicketState.MEASURED,
        duration=0,
        note="同一分钟联单 A；耗时 0 为确实报零",
    )


def _ticket_b() -> Ticket:
    return Ticket(
        ticket_id="WX-20261130-002",
        original_doc_id="YJ-20261130-B",
        source_doc="值班维修原件单 20261130-002",
        service_date=SAMPLE_DAY,
        original_time="2026-11-30T09:00:00",
        minute_key="2026-11-30 09:00",
        item="同分钟联单 B：配电柜端子紧固",
        state=TicketState.MEASURED,
        duration=4,
        note="与 A 同一分钟，独立成单，不得合并",
    )


def _ticket_c() -> Ticket:
    return Ticket(
        ticket_id="WX-20261130-003",
        original_doc_id="YJ-PLAN-20261130-C",
        source_doc="周计划工单 JH-20261130-03",
        service_date=SAMPLE_DAY,
        original_time="2026-11-30T10:30:00",
        minute_key="2026-11-30 10:30",
        item="备用电源切换演练（已列计划）",
        state=TicketState.PLANNED_NO_READING,
        duration=None,
        note="已列计划但未取得读数，覆盖分母计入、中位不参与",
    )


def _ticket_e() -> Ticket:
    return Ticket(
        ticket_id="WX-20261201-001",
        original_doc_id="YJ-20261201-E",
        source_doc="值班维修原件单 20261201-001",
        service_date=NEXT_DAY,
        original_time="2026-12-01T14:20:00",
        minute_key="2026-12-01 14:20",
        item="供水管线阀门更换",
        state=TicketState.MEASURED,
        duration=10,
        note="次日原有实测项 10 分钟",
    )


def _ticket_f() -> Ticket:
    return Ticket(
        ticket_id="WX-20261203-001",
        original_doc_id="YJ-20261203-F",
        source_doc="值班维修原件单 20261203-001",
        service_date="2026-12-03",
        original_time="2026-12-03T08:50:00",
        minute_key="2026-12-03 08:50",
        item="走廊照明回路故障排查",
        state=TicketState.MEASURED,
        duration=6,
    )


def _ticket_h() -> Ticket:
    return Ticket(
        ticket_id="WX-20261204-001",
        original_doc_id="YJ-20261204-H",
        source_doc="值班维修原件单 20261204-001",
        service_date="2026-12-04",
        original_time="2026-12-04T16:05:00",
        minute_key="2026-12-04 16:05",
        item="电梯紧急呼救装置复位",
        state=TicketState.MEASURED,
        duration=12,
    )


def _ticket_i_prior_week() -> Ticket:
    return Ticket(
        ticket_id="WX-20261123-001",
        original_doc_id="YJ-20261123-I",
        source_doc="值班维修原件单 20261123-001",
        service_date="2026-11-23",
        original_time="2026-11-23T10:10:00",
        minute_key="2026-11-23 10:10",
        item="楼顶空调外机异响检修",
        state=TicketState.MEASURED,
        duration=3,
        note="上一周无关日期工单，补签不应读取",
    )


def build_seed_partitions() -> list[DayPartition]:
    """构造 v1 全部日期分区（含题面样件与无关日期）。"""
    return [
        DayPartition(
            day="2026-11-23",
            submission=SubmissionStatus.SUBMITTED,
            tickets=[_ticket_i_prior_week()],
            note="2026-W48",
        ),
        DayPartition(
            day=SAMPLE_DAY,
            submission=SubmissionStatus.SUBMITTED,
            tickets=[_ticket_a(), _ticket_b(), _ticket_c()],
            note="题面样件日：A=0、B=4 同分钟，C 计划无读数",
        ),
        DayPartition(
            day=NEXT_DAY,
            submission=SubmissionStatus.SUBMITTED,
            tickets=[_ticket_e()],
            note="次日原有实测 E=10",
        ),
        DayPartition(
            day=MISSING_REPORT_DAY,
            submission=SubmissionStatus.NOT_SUBMITTED,
            tickets=[],
            note="当天根本没交日报：折线应为缺口，不得画成 0 点",
        ),
        DayPartition(
            day="2026-12-03",
            submission=SubmissionStatus.SUBMITTED,
            tickets=[_ticket_f()],
        ),
        DayPartition(
            day="2026-12-04",
            submission=SubmissionStatus.SUBMITTED,
            tickets=[_ticket_h()],
        ),
        DayPartition(
            day="2026-12-05",
            submission=SubmissionStatus.NO_SCHEDULE,
            tickets=[],
            note="周六无值班排班",
        ),
        DayPartition(
            day="2026-12-06",
            submission=SubmissionStatus.NO_SCHEDULE,
            tickets=[],
            note="周日无值班排班",
        ),
    ]


def build_seed_rollups(partitions: list[DayPartition]) -> dict[str, WeekRollup]:
    """从 v1 分区生成周滚动表（补签增量更新的对象）。"""
    rollups: dict[str, WeekRollup] = {}
    for week_id in (PRIOR_WEEK, SAMPLE_WEEK):
        week_stats = compute_week_stats(week_id, partitions)
        rollups[week_id] = WeekRollup.from_week_stats(
            week_stats, note="v1 首次发布口径滚动表"
        )
    return rollups
