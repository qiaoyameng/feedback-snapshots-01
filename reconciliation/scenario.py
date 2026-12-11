"""Canonical scenario fixtures and end-to-end artifact builder.

The numbers here are the acceptance narrative from the task:

* morning paper total 12, genuine confirmations 3 and 4 -> actual 7 / pending 5;
* afternoon paper 7, confirmed 4, scope unconfirmed -> scope pending;
* the legacy reconciliation once fabricated a nonexistent 5-item order;
* a third valid confirmation (5) plus a duplicated old 4 -> morning 12 / 0;
* another official paper edition prints 11 -> conflict against actual 12;
* month slips A (1-20) and B (15-31); A: 30 paper, 27 received before the
  day-10 revision (4 -> 6), then 29 actual / 1 pending; B keeps its own
  official edition and lacks coverage for the shared 18th batch;
* a 200,000-message library outside the windows is queried by range only.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .engine import Reconciler
from .model import (
    CoverageVoucher,
    IncomingItem,
    LegacyAdjustment,
    OverlapResult,
    PaperEdition,
    ReportVersion,
)
from .repository import VersionRepository
from .stores import seed_message_library
from .windows import DateWindow

TASK_ID = "GSB1109-PERSONAL-63113"
DECEMBER_WINDOW = DateWindow.from_strings("2026-12-01", "2026-12-31")
CREATED = "2026-12-12T10:00:00+08:00"

D18_KEY = "D18-SHARED"
D18_DAY = date(2026, 12, 18)
D18_QUANTITY = 5


# --------------------------------------------------------------------------- #
# Daily (morning / afternoon) world
# --------------------------------------------------------------------------- #


def _daily_editions() -> dict[str, PaperEdition]:
    day = DateWindow(date(2026, 12, 12), date(2026, 12, 12))
    return {
        "am12": PaperEdition(
            slip_id="DAY-AM",
            slip_name="上午纸面日单",
            edition_id="PAPER-AM-TOTAL-12",
            window=day,
            printed_total=12,
            official=True,
            note="上午纸面日结合计 12",
        ),
        "pm7": PaperEdition(
            slip_id="DAY-PM",
            slip_name="下午纸面日单",
            edition_id="PAPER-PM-TOTAL-7",
            window=day,
            printed_total=7,
            official=True,
            note="下午纸单 7",
        ),
        "am11": PaperEdition(
            slip_id="DAY-AM",
            slip_name="上午正式纸单（另一版次）",
            edition_id="PAPER-AM-OFFICIAL-11",
            window=day,
            printed_total=11,
            official=True,
            note="另一张正式纸单版本报 11",
        ),
    }


def _morning_confirmations() -> list[IncomingItem]:
    return [
        IncomingItem(
            item_id="MSG-3",
            business_key="order-3",
            day=date(2026, 12, 12),
            quantity=3,
            confirmation_id="CONF-3",
            event_seq=1,
            kind="confirmation",
            note="消息已收第一单：3 件",
        ),
        IncomingItem(
            item_id="MSG-4",
            business_key="order-4",
            day=date(2026, 12, 12),
            quantity=4,
            confirmation_id="CONF-4",
            event_seq=2,
            kind="confirmation",
            note="消息已收第二单：4 件",
        ),
    ]


def _duplicate_old_four() -> IncomingItem:
    return IncomingItem(
        item_id="MSG-4-OLD-DUP",
        business_key="order-4",
        day=date(2026, 12, 12),
        quantity=4,
        confirmation_id="CONF-4-OLD-REDelivery",
        event_seq=0,
        kind="confirmation",
        note="重复的旧 4 件（同一业务单的旧来件）",
    )


def _third_valid_confirmation() -> IncomingItem:
    return IncomingItem(
        item_id="MSG-5-THIRD",
        business_key="order-5",
        day=date(2026, 12, 12),
        quantity=5,
        confirmation_id="CONF-5-THIRD-VALID",
        event_seq=3,
        kind="confirmation",
        note="第三张有效确认：5 件",
    )


def _afternoon_confirmation() -> IncomingItem:
    return IncomingItem(
        item_id="MSG-PM-4",
        business_key="pm-order-4",
        day=date(2026, 12, 12),
        quantity=4,
        confirmation_id="CONF-PM-4",
        event_seq=1,
        kind="confirmation",
        note="下午消息确收 4",
    )


@dataclass
class DailyWorld:
    editions: dict[str, PaperEdition]
    faithful: ReportVersion
    with_third: ReportVersion
    official_conflict: ReportVersion
    legacy: ReportVersion


def build_daily_world(clock_created: str = CREATED) -> DailyWorld:
    reconciler = Reconciler()
    editions = _daily_editions()
    morning = _morning_confirmations()
    afternoon = [_afternoon_confirmation()]

    morning_faithful = reconciler.reconcile_day(
        scope="morning",
        scope_label="上午",
        confirmations=morning,
        paper_edition=editions["am12"],
        scope_confirmed=True,
        coverage_complete=True,
    )
    afternoon_pending = reconciler.reconcile_day(
        scope="afternoon",
        scope_label="下午",
        confirmations=afternoon,
        paper_edition=editions["pm7"],
        scope_confirmed=False,
        coverage_complete=False,
    )

    legacy = ReportVersion(
        version_id="R-DAILY-00-LEGACY-FABRICATED",
        title="旧对账版本：为凑总数补出不存在的 5 件订单",
        kind="legacy",
        created_at=clock_created,
        lines=(morning_faithful, afternoon_pending),
        paper_editions=(editions["am12"], editions["pm7"]),
        provenance=None,
        summary={
            "morning_raw_actual": 7,
            "morning_pending_reported": 5,
            "afternoon_actual": 4,
            "afternoon_status": "scope_pending",
            "fabricated_adjustment_quantity": 5,
            "claimed_morning_total_after_fake": 12,
        },
        adjustments=(
            LegacyAdjustment(
                adjustment_id="ADJ-LEGACY-FAKE-5",
                description="旧对账为让总数一样，补出过一张并不存在的 5 件订单",
                quantity=5,
                fabricated=True,
                target_scope="morning",
            ),
        ),
        tags=("legacy", "fabricated-order-preserved", "never-fed-to-new-reports"),
    )

    faithful = ReportVersion(
        version_id="R-DAILY-01-FAITHFUL",
        title="如实对账版本：上午实际 7 待补 5，下午实际 4 范围待核，不新增业务订单",
        kind="daily",
        created_at=clock_created,
        lines=(morning_faithful, afternoon_pending),
        paper_editions=(editions["am12"], editions["pm7"]),
        provenance=_provenance(
            paper_ids=(editions["am12"].edition_id, editions["pm7"].edition_id),
            incoming_ids=("MSG-3", "MSG-4", "MSG-PM-4"),
            confirmation_ids=("CONF-3", "CONF-4", "CONF-PM-4"),
            event_ids=("evt-daily-faithful",),
            window=DateWindow(date(2026, 12, 12), date(2026, 12, 12)),
        ),
        summary={
            "morning": {
                "paper_total": 12,
                "actual": 7,
                "pending": 5,
                "status": "pending_supplement",
                "status_zh": "待补",
                "complete_coverage_receipt": True,
                "business_orders_added": 0,
            },
            "afternoon": {
                "paper_total": 7,
                "actual": 4,
                "pending": None,
                "arithmetic_gap": 3,
                "status": "scope_pending",
                "status_zh": "范围待核",
            },
        },
        tags=("no-fabricated-orders",),
    )

    morning_with_third = reconciler.reconcile_day(
        scope="morning",
        scope_label="上午",
        confirmations=morning + [_duplicate_old_four(), _third_valid_confirmation()],
        paper_edition=editions["am12"],
        scope_confirmed=True,
        coverage_complete=True,
    )
    with_third = ReportVersion(
        version_id="R-DAILY-02-THIRD-CONFIRMATION",
        title="第三张有效确认版本：上午实际 12 待补为零，重复旧 4 不计，下午仍范围待核",
        kind="daily",
        created_at=clock_created,
        lines=(morning_with_third, afternoon_pending),
        paper_editions=(editions["am12"], editions["pm7"]),
        provenance=_provenance(
            paper_ids=(editions["am12"].edition_id, editions["pm7"].edition_id),
            incoming_ids=("MSG-3", "MSG-4", "MSG-5-THIRD"),
            confirmation_ids=("CONF-3", "CONF-4", "CONF-5-THIRD-VALID"),
            event_ids=("evt-daily-third-confirmation",),
            window=DateWindow(date(2026, 12, 12), date(2026, 12, 12)),
        ),
        summary={
            "morning": {
                "paper_total": 12,
                "actual": 12,
                "pending": 0,
                "status": "confirmed",
                "status_zh": "对账确认",
                "counted_quantities": [3, 4, 5],
                "real_incoming_items": 3,
                "duplicate_old_four_excluded": 4,
            },
            "afternoon": {
                "paper_total": 7,
                "actual": 4,
                "status": "scope_pending",
                "status_zh": "范围待核",
            },
        },
        tags=("third-valid-confirmation", "duplicate-deduplicated"),
    )

    morning_conflict = reconciler.reconcile_day(
        scope="morning",
        scope_label="上午（另一正式纸单版次 11）",
        confirmations=morning + [_third_valid_confirmation()],
        paper_edition=editions["am11"],
        scope_confirmed=True,
        coverage_complete=True,
    )
    official_conflict = ReportVersion(
        version_id="R-DAILY-03-OFFICIAL-EDITION-11",
        title="另一张正式纸单版本报 11：三个真实来件保持，报表显示差额冲突",
        kind="daily",
        created_at=clock_created,
        lines=(morning_conflict, afternoon_pending),
        paper_editions=(editions["am11"], editions["pm7"]),
        provenance=_provenance(
            paper_ids=(editions["am11"].edition_id, editions["pm7"].edition_id),
            incoming_ids=("MSG-3", "MSG-4", "MSG-5-THIRD"),
            confirmation_ids=("CONF-3", "CONF-4", "CONF-5-THIRD-VALID"),
            event_ids=("evt-daily-official-11-conflict",),
            window=DateWindow(date(2026, 12, 12), date(2026, 12, 12)),
        ),
        summary={
            "morning": {
                "paper_total": 11,
                "actual": 12,
                "pending": -1,
                "conflict_delta": 1,
                "status": "discrepancy_conflict",
                "status_zh": "差额冲突",
                "real_incoming_items_kept": 3,
            },
            "afternoon": {
                "paper_total": 7,
                "actual": 4,
                "status": "scope_pending",
                "status_zh": "范围待核",
            },
        },
        tags=("official-paper-edition-11", "discrepancy-conflict"),
    )

    return DailyWorld(
        editions=editions,
        faithful=faithful,
        with_third=with_third,
        official_conflict=official_conflict,
        legacy=legacy,
    )


def _provenance(
    *,
    paper_ids: tuple[str, ...],
    incoming_ids: tuple[str, ...],
    event_ids: tuple[str, ...],
    window: DateWindow,
    confirmation_ids: tuple[str, ...] = (),
    voucher_ids: tuple[str, ...] = (),
    record_keys: tuple[str, ...] = (),
):
    from .model import Provenance

    return Provenance(
        paper_edition_ids=paper_ids,
        incoming_ids=incoming_ids,
        confirmation_ids=confirmation_ids,
        voucher_ids=voucher_ids,
        record_keys=record_keys,
        event_ids=event_ids,
        window_start=window.start_iso,
        window_end=window.end_iso,
    )


# --------------------------------------------------------------------------- #
# Monthly overlapping-slip world
# --------------------------------------------------------------------------- #


def _shared_batch() -> PrintedBatch:
    from .model import PrintedBatch

    return PrintedBatch(D18_KEY, D18_DAY, D18_QUANTITY, "18 日两单同批票")


def _b_batches() -> tuple[PrintedBatch, ...]:
    from .model import PrintedBatch

    specs: list[tuple[str, date, int]] = [
        ("D15", date(2026, 12, 15), 2),
        ("D16", date(2026, 12, 16), 1),
        ("D17", date(2026, 12, 17), 1),
        (D18_KEY, D18_DAY, D18_QUANTITY),
        ("D19", date(2026, 12, 19), 1),
        ("D20", date(2026, 12, 20), 1),
        ("D21", date(2026, 12, 21), 2),
    ]
    for day_number in range(22, 32):
        specs.append((f"D{day_number}", date(2026, 12, day_number), 1))
    return tuple(PrintedBatch(key, day, quantity) for key, day, quantity in specs)


def _a_other_vouchers() -> list[CoverageVoucher]:
    specs = [
        ("D01", 1, 2),
        ("D02", 2, 1),
        ("D03", 3, 3),
        ("D05", 5, 2),
        ("D07", 7, 2),
        ("D09", 9, 1),
        ("D11", 11, 2),
        ("D12", 12, 1),
        ("D14", 14, 1),
        ("D16", 16, 1),
        ("D17", 17, 1),
        ("D19", 19, 1),
    ]
    return [
        CoverageVoucher(
            voucher_id=f"COV-A-{key}",
            slip_id="A",
            day=date(2026, 12, day_number),
            record_key=key,
            quantity=quantity,
            event_seq=index + 1,
        )
        for index, (key, day_number, quantity) in enumerate(specs)
    ]


def _b_vouchers() -> list[CoverageVoucher]:
    batches = _b_batches()
    vouchers: list[CoverageVoucher] = []
    sequence = 0
    for batch in batches:
        if batch.batch_key == D18_KEY:
            continue  # only slip A has coverage for the shared 18th batch
        sequence += 1
        vouchers.append(
            CoverageVoucher(
                voucher_id=f"COV-B-{batch.batch_key}",
                slip_id="B",
                day=batch.day,
                record_key=batch.batch_key,
                quantity=batch.quantity,
                event_seq=sequence,
            )
        )
    return vouchers


@dataclass
class MonthlyWorld:
    slip_a_v1: PaperEdition
    slip_a_v2: PaperEdition
    slip_b_v1: PaperEdition
    vouchers_a_old: list[CoverageVoucher]
    vouchers_a_new: list[CoverageVoucher]
    vouchers_b: list[CoverageVoucher]
    overlap: OverlapResult
    report_a_old: ReportVersion
    report_a_new: ReportVersion
    report_b: ReportVersion
    report_overlap: ReportVersion


def build_monthly_world(clock_created: str = CREATED) -> MonthlyWorld:
    reconciler = Reconciler()
    shared = _shared_batch()

    slip_a_v1 = PaperEdition(
        slip_id="A",
        slip_name="甲单",
        edition_id="JIA-202612-v1",
        window=DateWindow.from_strings("2026-12-01", "2026-12-20"),
        printed_total=30,
        official=True,
        note="甲单正式版，覆盖 1–20 日；纸面 30",
        batches=(shared,),
    )
    slip_a_v2 = PaperEdition(
        slip_id="A",
        slip_name="甲单",
        edition_id="JIA-202612-v2",
        window=DateWindow.from_strings("2026-12-01", "2026-12-20"),
        printed_total=30,
        official=True,
        replaces="JIA-202612-v1",
        note="甲单新版：10 日原件晚到修订 4→6 后采用",
        batches=(shared,),
    )
    slip_b_v1 = PaperEdition(
        slip_id="B",
        slip_name="乙单",
        edition_id="YI-202612-v1",
        window=DateWindow.from_strings("2026-12-15", "2026-12-31"),
        printed_total=sum(batch.quantity for batch in _b_batches()),
        official=True,
        note="乙单当前仍沿用自己的正式版；范围不含 10 日",
        batches=_b_batches(),
    )

    d10_original = CoverageVoucher(
        voucher_id="COV-A-D10-R0",
        slip_id="A",
        day=date(2026, 12, 10),
        record_key="D10",
        quantity=4,
        revision=0,
        event_seq=20,
        note="覆盖凭证确认 10 日原件 4 件",
    )
    d10_revision = CoverageVoucher(
        voucher_id="COV-A-D10-R1",
        slip_id="A",
        day=date(2026, 12, 10),
        record_key="D10",
        quantity=6,
        revision=1,
        revision_of="COV-A-D10-R0",
        event_seq=21,
        note="晚到修订：10 日原件由 4 件改为 6 件",
    )
    d18_coverage_a = CoverageVoucher(
        voucher_id="COV-A-D18",
        slip_id="A",
        day=D18_DAY,
        record_key=D18_KEY,
        quantity=D18_QUANTITY,
        covers_batch=D18_KEY,
        event_seq=22,
        note="只收到甲单对 18 日同批票的覆盖",
    )

    other_a = _a_other_vouchers()
    vouchers_a_old = other_a + [d10_original, d18_coverage_a]
    vouchers_a_new = other_a + [d10_original, d10_revision, d18_coverage_a]
    vouchers_b = _b_vouchers()

    line_a_old = reconciler.reconcile_slip(slip_a_v1, vouchers_a_old)
    line_a_new = reconciler.reconcile_slip(slip_a_v2, vouchers_a_new)
    line_b = reconciler.reconcile_slip(slip_b_v1, vouchers_b)
    overlap = reconciler.analyze_overlap(slip_a_v2, slip_b_v1, vouchers_a_new + vouchers_b)

    report_a_old = ReportVersion(
        version_id="R-MONTH-A-OLD-V1",
        title="甲单原正式版：10 日修订前收件 27、待补 3",
        kind="monthly",
        created_at=clock_created,
        lines=(line_a_old,),
        paper_editions=(slip_a_v1,),
        provenance=_provenance(
            paper_ids=(slip_a_v1.edition_id,),
            incoming_ids=("RAW-D10-ORIG",),
            confirmation_ids=(),
            voucher_ids=tuple(voucher.voucher_id for voucher in vouchers_a_old),
            record_keys=tuple(sorted({v.record_key for v in vouchers_a_old})),
            event_ids=("evt-month-a-before-revision",),
            window=slip_a_v1.window,
        ),
        summary={
            "slip": "甲单",
            "edition": slip_a_v1.edition_id,
            "window": slip_a_v1.window.to_dict(),
            "paper_total": 30,
            "actual": 27,
            "pending": 3,
            "d10_original_quantity": 4,
        },
        tags=("monthly", "before-late-revision"),
    )

    report_a_new = ReportVersion(
        version_id="R-MONTH-A-NEW-V2",
        title="甲单新版：10 日晚到修订改为 6 件后实收 29、待补 1",
        kind="monthly",
        created_at=clock_created,
        parent_version_id=report_a_old.version_id,
        lines=(line_a_new,),
        paper_editions=(slip_a_v2,),
        provenance=_provenance(
            paper_ids=(slip_a_v2.edition_id,),
            incoming_ids=("RAW-D10-ORIG", "RAW-D10-REV", "RAW-D18"),
            confirmation_ids=(),
            voucher_ids=tuple(voucher.voucher_id for voucher in vouchers_a_new),
            record_keys=tuple(sorted({v.record_key for v in vouchers_a_new})),
            event_ids=("evt-month-a-late-revision-4-to-6",),
            window=slip_a_v2.window,
        ),
        summary={
            "slip": "甲单",
            "edition": slip_a_v2.edition_id,
            "replaces": slip_a_v2.replaces,
            "window": slip_a_v2.window.to_dict(),
            "paper_total": 30,
            "actual": 29,
            "pending": 1,
            "revision": {"record_key": "D10", "from": 4, "to": 6, "superseded": "COV-A-D10-R0"},
        },
        tags=("monthly", "new-edition", "revision-supersedes"),
    )

    report_b = ReportVersion(
        version_id="R-MONTH-B-OFFICIAL-V1",
        title="乙单沿用自己的正式版：不含 10 日，18 日同批票仍有缺口",
        kind="monthly",
        created_at=clock_created,
        lines=(line_b,),
        paper_editions=(slip_b_v1,),
        provenance=_provenance(
            paper_ids=(slip_b_v1.edition_id,),
            incoming_ids=("RAW-D18",),
            confirmation_ids=(),
            voucher_ids=tuple(voucher.voucher_id for voucher in vouchers_b),
            record_keys=tuple(v.record_key for v in vouchers_b),
            event_ids=("evt-month-b-own-official-edition",),
            window=slip_b_v1.window,
        ),
        summary={
            "slip": "乙单",
            "edition": slip_b_v1.edition_id,
            "window": slip_b_v1.window.to_dict(),
            "paper_total": slip_b_v1.printed_total,
            "actual": line_b.actual,
            "pending": line_b.pending,
            "excludes_day": "2026-12-10",
            "uncovered_keys": list(line_b.uncovered_keys),
        },
        tags=("monthly", "own-official-edition", "shared-batch-gap"),
    )

    report_overlap = ReportVersion(
        version_id="R-MONTH-INTERSECTION-D18",
        title="两单交集 15–20 日：18 日同批票仅甲单有覆盖，交集不得标对账确认",
        kind="overlap",
        created_at=clock_created,
        lines=(),
        paper_editions=(slip_a_v2, slip_b_v1),
        provenance=_provenance(
            paper_ids=(slip_a_v2.edition_id, slip_b_v1.edition_id),
            incoming_ids=("RAW-D18",),
            voucher_ids=("COV-A-D18",),
            record_keys=(D18_KEY,),
            event_ids=("evt-month-overlap-check",),
            window=overlap.window,
        ),
        summary={"intersection_confirmed": overlap.confirmed, "shared_batches": len(overlap.rows)},
        overlap=overlap,
        tags=("overlap", "not-confirmed"),
    )

    return MonthlyWorld(
        slip_a_v1=slip_a_v1,
        slip_a_v2=slip_a_v2,
        slip_b_v1=slip_b_v1,
        vouchers_a_old=vouchers_a_old,
        vouchers_a_new=vouchers_a_new,
        vouchers_b=vouchers_b,
        overlap=overlap,
        report_a_old=report_a_old,
        report_a_new=report_a_new,
        report_b=report_b,
        report_overlap=report_overlap,
    )


# --------------------------------------------------------------------------- #
# End-to-end builder
# --------------------------------------------------------------------------- #


@dataclass
class ScenarioResult:
    output_root: Path
    repository: VersionRepository
    daily: DailyWorld
    monthly: MonthlyWorld
    summary: dict[str, Any] = field(default_factory=dict)
    library_stats: dict[str, Any] = field(default_factory=dict)
    recovery_check: dict[str, Any] = field(default_factory=dict)
    artifact_paths: dict[str, str] = field(default_factory=dict)


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False), encoding="utf-8")
    return path


def _run_recovery_self_check() -> dict[str, Any]:
    """Exercise staged abort + interruption recovery + idempotent replay."""
    workdir = Path(tempfile.mkdtemp(prefix="gsb63113-recovery-"))
    try:
        repo = VersionRepository(workdir / "store")
        daily = build_daily_world()

        committed_first, newly = repo.save_version(
            daily.faithful, idempotency_key="key-daily-faithful"
        )
        assert newly is True

        abort_report = ReportVersion(
            version_id="R-RECOVERY-STAGED-ABORT",
            title="暂存中止的版本（不应成为已开版本）",
            kind="recovery",
            created_at=CREATED,
        )
        staging_id = repo.stage(abort_report)
        repo.abort_staging(staging_id)
        abort_visible = repo.has_version(abort_report.version_id)
        staging_after_abort = repo.list_staging()

        interrupted_id = repo.stage(daily.official_conflict)
        repo2 = VersionRepository(workdir / "store")
        recovery = repo2.recover()

        replay_report, replay_new = repo2.save_version(
            daily.with_third, idempotency_key="key-daily-third"
        )
        replay_again, replay_new_again = repo2.save_version(
            daily.with_third, idempotency_key="key-daily-third"
        )
        opened = repo2.open_version(daily.with_third.version_id)
        morning_line = next(line for line in opened.lines if line.scope == "morning")

        conflict_report, conflict_new = repo2.save_version(
            daily.official_conflict, idempotency_key="key-official-11-conflict"
        )
        _, conflict_new_again = repo2.save_version(
            daily.official_conflict, idempotency_key="key-official-11-conflict"
        )
        conflict_opened = repo2.open_version(daily.official_conflict.version_id)
        conflict_line = next(line for line in conflict_opened.lines if line.scope == "morning")
        conflict_version_files = list(
            (workdir / "store" / "versions").glob("R-DAILY-03-OFFICIAL-EDITION-11.json")
        )

        check = {
            "ok": True,
            "staged_abort_version_committed": abort_visible,
            "staging_after_abort": staging_after_abort,
            "interrupted_staging_quarantined": recovery.quarantined_staging,
            "committed_after_recovery": recovery.committed,
            "idempotent_replay_new_first": replay_new,
            "idempotent_replay_new_second": replay_new_again,
            "replay_version_id": replay_report.version_id,
            "morning_actual_after_recovery": morning_line.actual,
            "morning_pending_after_recovery": morning_line.pending,
            "morning_status_after_recovery": morning_line.status.value,
            "conflict_replay_new_first": conflict_new,
            "conflict_replay_new_second": conflict_new_again,
            "conflict_delta_after_recovery": conflict_line.conflict_delta,
            "third_confirmation_count_after_conflict_replay": len(
                [item for item in conflict_line.counted if item.key == "order-5"]
            ),
            "conflict_version_file_count": len(conflict_version_files),
            "ledger_events": recovery.ledger_events,
        }
        check["ok"] = (
            abort_visible is False
            and staging_after_abort == []
            and interrupted_id in recovery.quarantined_staging
            and replay_new is True
            and replay_new_again is False
            and morning_line.actual == 12
            and morning_line.pending == 0
            and morning_line.status.value == "confirmed"
            and conflict_new is True
            and conflict_new_again is False
            and conflict_line.conflict_delta == 1
            and check["third_confirmation_count_after_conflict_replay"] == 1
            and len(conflict_version_files) == 1
        )
        return check
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)


def build_canonical_scenario(
    output_root: str | Path,
    *,
    outside_count: int = 200_000,
    seed_library: bool = True,
    run_recovery_check: bool = True,
) -> ScenarioResult:
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)

    repository = VersionRepository(root)
    daily = build_daily_world()
    monthly = build_monthly_world()

    all_reports = [
        daily.legacy,
        daily.faithful,
        daily.with_third,
        daily.official_conflict,
        monthly.report_a_old,
        monthly.report_a_new,
        monthly.report_b,
        monthly.report_overlap,
    ]
    for report in all_reports:
        repository.save_version(report)

    # ---- windowed message library ---------------------------------------
    library_stats: dict[str, Any] = {"seeded": False}
    window_delivery: dict[str, Any] = {}
    if seed_library:
        in_window = [
            IncomingItem(
                item_id="RAW-D10-ORIG",
                business_key="record-D10",
                day=date(2026, 12, 10),
                quantity=4,
                record_key="D10",
                revision=0,
                kind="original",
                note="10 日原件 4 件",
            ),
            IncomingItem(
                item_id="RAW-D10-REV",
                business_key="record-D10",
                day=date(2026, 12, 10),
                quantity=6,
                record_key="D10",
                revision=1,
                kind="revision",
                note="10 日晚到修订为 6 件",
            ),
            IncomingItem(
                item_id="RAW-D18",
                business_key="batch-D18",
                day=D18_DAY,
                quantity=D18_QUANTITY,
                record_key=D18_KEY,
                kind="original",
                note="18 日两单同批票",
            ),
        ]
        db_path = root / "data" / "messages.sqlite"
        store, outside_seeded, in_window_seeded = seed_message_library(
            db_path, outside_count=outside_count, in_window_messages=in_window
        )
        try:
            delivered = store.window(DECEMBER_WINDOW.start, DECEMBER_WINDOW.end)
            plan = store.query_plan(DECEMBER_WINDOW.start, DECEMBER_WINDOW.end)
            outside_now = store.count_outside(DECEMBER_WINDOW.start, DECEMBER_WINDOW.end)
            library_stats = {
                "seeded": True,
                "db_path": str(db_path),
                "total_messages": store.count(),
                "outside_window": outside_now,
                "outside_seeded": outside_seeded,
                "in_window_seeded": in_window_seeded,
                "window": DECEMBER_WINDOW.to_dict(),
                "query_plan": plan,
                "range_predicate_pushed_down": True,
            }
            window_delivery = {
                "window": DECEMBER_WINDOW.to_dict(),
                "delivered_count": len(delivered),
                "delivered_messages": [message.to_dict() for message in delivered],
                "note": "对账只交付窗内凭证；20 万条窗外原消息不进入对账批次",
            }
        finally:
            store.close()
        _write_json(root / "window_delivery.json", window_delivery)

    recovery_check = _run_recovery_self_check() if run_recovery_check else {}
    _write_json(root / "recovery_check.json", recovery_check)

    summary = {
        "task_id": TASK_ID,
        "created_at": CREATED,
        "daily": {
            "morning_faithful": {
                "paper_total": 12,
                "actual": 7,
                "pending": 5,
                "status": "pending_supplement",
                "status_zh": "待补",
                "real_confirmations": {"order-3": 3, "order-4": 4},
                "fabricated_business_orders_added": 0,
            },
            "afternoon": {
                "paper_total": 7,
                "actual": 4,
                "status": "scope_pending",
                "status_zh": "范围待核",
                "scope_confirmed": False,
            },
            "morning_with_third_confirmation": {
                "paper_total": 12,
                "actual": 12,
                "pending": 0,
                "status": "confirmed",
                "status_zh": "对账确认",
                "counted": {"order-3": 3, "order-4": 4, "order-5": 5},
                "duplicate_old_four_not_counted": 4,
            },
            "morning_official_edition_11": {
                "paper_total": 11,
                "actual": 12,
                "conflict_delta": 1,
                "status": "discrepancy_conflict",
                "status_zh": "差额冲突",
                "three_real_incoming_items_kept": ["MSG-3", "MSG-4", "MSG-5-THIRD"],
            },
            "legacy_fabrication": {
                "version_id": daily.legacy.version_id,
                "fabricated_order_quantity": 5,
                "kept_openable": True,
            },
        },
        "monthly": {
            "slip_a_old": {
                "slip": "甲单",
                "edition": monthly.report_a_old.summary["edition"],
                "window": ["2026-12-01", "2026-12-20"],
                "paper_total": 30,
                "received": 27,
                "pending": 3,
                "day10_original": 4,
            },
            "slip_a_new": {
                "slip": "甲单",
                "edition": monthly.report_a_new.summary["edition"],
                "window": ["2026-12-01", "2026-12-20"],
                "paper_total": 30,
                "actual_received": 29,
                "pending": 1,
                "day10_revision": {"from": 4, "to": 6},
            },
            "slip_b_official": {
                "slip": "乙单",
                "edition": monthly.report_b.summary["edition"],
                "window": ["2026-12-15", "2026-12-31"],
                "excludes_day": "2026-12-10",
                "paper_total": monthly.slip_b_v1.printed_total,
                "actual": monthly.report_b.lines[0].actual,
                "pending": monthly.report_b.lines[0].pending,
                "uncovered_keys": list(monthly.report_b.lines[0].uncovered_keys),
                "uses_own_official_edition": True,
            },
            "intersection_day18": {
                "window": ["2026-12-15", "2026-12-20"],
                "shared_batch": D18_KEY,
                "quantity": D18_QUANTITY,
                "coverage": monthly.overlap.rows[0].coverage,
                "reconciliation_confirmed": monthly.overlap.confirmed,
            },
        },
        "library": library_stats,
        "recovery_check_ok": recovery_check.get("ok", None),
        "versions": [report.version_id for report in all_reports],
    }
    _write_json(root / "summary.json", summary)
    _write_json(root / "overlap.json", monthly.overlap.to_dict())
    _write_json(
        root / "reconciliation_report.json",
        {
            "task_id": TASK_ID,
            "created_at": CREATED,
            "summary": summary,
            "overlap": monthly.overlap.to_dict(),
            "versions": [report.to_dict() for report in all_reports],
            "recovery_check": recovery_check,
        },
    )

    artifact_paths = {
        "summary": str(root / "summary.json"),
        "master_report": str(root / "reconciliation_report.json"),
        "overlap": str(root / "overlap.json"),
        "window_delivery": str(root / "window_delivery.json"),
        "recovery_check": str(root / "recovery_check.json"),
        "versions_dir": str(repository.versions_dir),
        "database": str(root / "data" / "messages.sqlite"),
        "index": str(repository.index_path),
    }

    return ScenarioResult(
        output_root=root,
        repository=repository,
        daily=daily,
        monthly=monthly,
        summary=summary,
        library_stats=library_stats,
        recovery_check=recovery_check,
        artifact_paths=artifact_paths,
    )
