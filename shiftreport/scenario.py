"""题面时间线动作：A/B 更正、DST 更正、C3 补签、确认结果只读视图。

每个动作只写本工位的表与本 run 的审计；更正动作不触碰其他工位的
班窗、报表或审计记录（工位隔离由调用范围与 run_id 共同保证）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiosqlite

from . import scenario_data as sd
from .domain import Event, Line, Window, recompute_station
from .reports import publish_report
from .storage import (
    connect_db,
    fetch_all_pending,
    fetch_open_pending,
    fetch_report_lines,
    fetch_windows_for_caliber,
)
from .timeutil import epoch_to_utc_iso


async def _load_caliber_domain(
    db: aiosqlite.Connection, caliber_id: str
) -> tuple[list[Window], dict[str, dict[str, Any]]]:
    win_rows = await fetch_windows_for_caliber(db, caliber_id)
    windows = [
        Window(
            window_id=w["window_id"],
            station_code=w["station_code"],
            shift_no=w["shift_no"],
            label=w["label"],
            start_epoch=int(w["start_epoch"]),
            end_epoch=int(w["end_epoch"]),
            basis=w["basis"],
            correction_id=w["correction_id"],
        )
        for w in win_rows
    ]
    event_rows = await db.execute_fetchall("SELECT * FROM events")
    event_by_id: dict[str, dict[str, Any]] = {row["event_id"]: dict(row) for row in event_rows}
    return windows, event_by_id


def _to_domain_events(event_rows: dict[str, dict[str, Any]]) -> list[Event]:
    return [
        Event(
            event_id=row["event_id"],
            station_code=row["station_code"],
            event_no=row["event_no"],
            qty=int(row["qty"]),
            wall_time=row["wall_time"],
            offset_minutes=row["offset_minutes"],
            utc_epoch=row["utc_epoch"],
            status=row["status"],
            note=row["note"],
        )
        for row in event_rows.values()
    ]


def _line_to_report_dict(line: Line, event_row: dict[str, Any]) -> dict[str, Any]:
    return {
        "station_code": line.station_code,
        "shift_no": line.shift_no,
        "shift_label": line.shift_label,
        "event_id": line.event_id,
        "event_no": line.event_no,
        "qty": line.qty,
        "wall_time": event_row["wall_time"],
        "offset_minutes": event_row["offset_minutes"],
        "utc_iso": epoch_to_utc_iso(line.utc_epoch),
        "window_id": line.window_id,
        "basis": line.basis,
    }


async def recompute_station_report_lines(
    db: aiosqlite.Connection, caliber_id: str, station_code: str
) -> list[dict[str, Any]]:
    windows, event_by_id = await _load_caliber_domain(db, caliber_id)
    events = _to_domain_events(event_by_id)
    lines = recompute_station(station_code, windows, events)
    return [_line_to_report_dict(line, event_by_id[line.event_id]) for line in lines]


def four_col_from_report_lines(lines: list[dict[str, Any]]) -> list[tuple[str, str, str, int]]:
    return [
        (line["station_code"], line["shift_no"], line["event_no"], int(line["qty"]))
        for line in lines
    ]


def totals_from_report_dicts(lines: list[dict[str, Any]]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for line in lines:
        shift_no = line["shift_no"]
        totals[shift_no] = totals.get(shift_no, 0) + int(line["qty"])
    return totals


# ---------------------------------------------------------------- A/B 更正

async def apply_ab_correction(db: aiosqlite.Connection) -> dict[str, Any]:
    """CR-A：把当周 A 夜班有效结束提前到 05:30，只重算 A。"""
    await db.execute(
        """
        INSERT INTO corrections
            (correction_id, station_code, business_day, order_ref, scope,
             new_end_epoch, new_end_display, issued_at, run_id, note)
        VALUES (?, 'A', ?, ?, 'STATION_WEEK', ?, '2026-12-08 05:30 (+08:00)',
                ?, ?, '更正单明确仅覆盖当周 A 工位夜班；半开截止，05:30 整归后班')
        """,
        (
            sd.CR_A_ID,
            sd.AB_BUSINESS_DAY,
            sd.CR_A_ORDER_REF,
            sd.A_NIGHT_END_CR_EPOCH,
            sd.CR_A_ISSUED_AT,
            sd.RUN_CR_A,
        ),
    )

    new_windows = [
        {
            "window_id": sd.W_A_NIGHT_CR1,
            "station_code": "A",
            "shift_no": sd.A_NIGHT_SHIFT_NO,
            "label": "周一夜班（CR-A 更正：有效结束 06:00→05:30，班号不变）",
            "start_epoch": sd.A_NIGHT_START_EPOCH,
            "end_epoch": sd.A_NIGHT_END_CR_EPOCH,
            "basis": "CORRECTED",
            "correction_id": sd.CR_A_ID,
        },
        {
            "window_id": sd.W_A_DAY_CR1,
            "station_code": "A",
            "shift_no": sd.A_DAY_SHIFT_NO,
            "label": "周二白班（CR-A 后 05:30 接岗，承接移出夜班的来件）",
            "start_epoch": sd.A_NIGHT_END_CR_EPOCH,
            "end_epoch": sd.A_DAY_END_EPOCH,
            "basis": "CORRECTED",
            "correction_id": sd.CR_A_ID,
        },
    ]
    for window in new_windows:
        await db.execute(
            """
            INSERT INTO shift_windows
                (window_id, station_code, shift_no, label, start_epoch, end_epoch,
                 basis, correction_id, created_run)
            VALUES (?, ?, ?, ?, ?, ?, 'CORRECTED', ?, ?)
            """,
            (
                window["window_id"], window["station_code"], window["shift_no"],
                window["label"], window["start_epoch"], window["end_epoch"],
                window["correction_id"], sd.RUN_CR_A,
            ),
        )

    await db.execute(
        "INSERT INTO calibers(caliber_id, code, title, business_day, created_run) "
        "VALUES (?, 'AB-CRA1', 'A/B 日报 CR-A 后口径（A 夜班截止 05:30；B 班窗复用）', ?, ?)",
        (sd.CAL_AB_CRA1, sd.AB_BUSINESS_DAY, sd.RUN_CR_A),
    )
    for window_id in (sd.W_A_NIGHT_CR1, sd.W_A_DAY_CR1, sd.W_B_NIGHT):
        await db.execute(
            "INSERT INTO caliber_windows(caliber_id, window_id) VALUES (?, ?)",
            (sd.CAL_AB_CRA1, window_id),
        )

    from .storage import append_audit

    await append_audit(
        db, ts_utc=sd.CR_A_ISSUED_AT, run_id=sd.RUN_CR_A, actor="A 班长",
        action="APPLY_CORRECTION", station_code="A", entity_type="correction",
        entity_id=sd.CR_A_ID,
        detail={"order_ref": sd.CR_A_ORDER_REF,
                "new_end_utc": "2026-12-07T21:30:00Z",
                "new_end_wall": "2026-12-08 05:30+08:00", "scope": "A only"},
    )

    lines = await recompute_station_report_lines(db, sd.CAL_AB_CRA1, "A")
    await publish_report(
        db,
        report_id=sd.AB_NEW_A_REPORT_ID,
        bundle=sd.AB_BUNDLE,
        kind="REVISED_NEW",
        caliber_id=sd.CAL_AB_CRA1,
        scope_station="A",
        title="2026-12-08 A 工位新版班报（CR-A 05:30 口径，已出件冻结）",
        issued_at=sd.CR_A_ISSUED_AT,
        source="recompute:CR-A corrected windows",
        lines=lines,
    )
    four = four_col_from_report_lines(lines)
    await append_audit(
        db, ts_utc=sd.CR_A_ISSUED_AT, run_id=sd.RUN_CR_A, actor="shiftreport-engine",
        action="RECOMPUTE_STATION", station_code="A", entity_type="report",
        entity_id=sd.AB_NEW_A_REPORT_ID,
        detail={"station": "A", "lines": four, "totals": totals_from_report_dicts(lines)},
    )
    await append_audit(
        db, ts_utc=sd.CR_A_ISSUED_AT, run_id=sd.RUN_CR_A, actor="shiftreport-engine",
        action="PUBLISH_REPORT", station_code="A", entity_type="report",
        entity_id=sd.AB_NEW_A_REPORT_ID, detail={"frozen": True},
    )
    return {"lines": lines, "four_columns": four, "totals": totals_from_report_dicts(lines)}


# ---------------------------------------------------------------- DST 更正

async def apply_dst_correction(db: aiosqlite.Connection) -> dict[str, Any]:
    """CR-C：缩短 C 早班，新截止 05:45Z（位于两个 01:30 UTC 之间），只重算 C。"""
    cutoff_between = sd.C1_EPOCH < sd.C_EARLY_END_CR_EPOCH < sd.C2_EPOCH
    if not cutoff_between:
        raise AssertionError("CR-C 新截止未落在两个 01:30 的 UTC 时刻之间")

    await db.execute(
        """
        INSERT INTO corrections
            (correction_id, station_code, business_day, order_ref, scope,
             new_end_epoch, new_end_display, issued_at, run_id, note)
        VALUES (?, 'C', ?, ?, 'STATION_SHIFT', ?,
                '2026-11-01T01:45:00-04:00 (=05:45Z，两个 01:30 之间)',
                ?, ?, '仅缩短 C 早班；按 UTC 排序判定，D 工位同墙钟班表不动')
        """,
        (
            sd.CR_C_ID, sd.DST_BUSINESS_DAY, sd.CR_C_ORDER_REF,
            sd.C_EARLY_END_CR_EPOCH, sd.CR_C_ISSUED_AT, sd.RUN_CR_C,
        ),
    )
    await db.execute(
        """
        INSERT INTO shift_windows
            (window_id, station_code, shift_no, label, start_epoch, end_epoch,
             basis, correction_id, created_run)
        VALUES (?, 'C', ?, ?, ?, ?, 'CORRECTED', ?, ?)
        """,
        (
            sd.W_C_EARLY_CR1, sd.C_EARLY_SHIFT_NO,
            "C 回拨夜·早实际班（CR-C 缩短：截止提前到 01:45 -04 = 05:45Z）",
            sd.C_EARLY_START_EPOCH, sd.C_EARLY_END_CR_EPOCH,
            sd.CR_C_ID, sd.RUN_CR_C,
        ),
    )
    await db.execute(
        "INSERT INTO calibers(caliber_id, code, title, business_day, created_run) "
        "VALUES (?, 'DST-CRC1', '回拨夜 CR-C 后口径（C 早班截止 05:45Z；C 后班/D 复用）', ?, ?)",
        (sd.CAL_DST_CRC1, sd.DST_BUSINESS_DAY, sd.RUN_CR_C),
    )
    for window_id in (sd.W_C_EARLY_CR1, sd.W_C_LATE_ORIG, sd.W_D_NIGHT):
        await db.execute(
            "INSERT INTO caliber_windows(caliber_id, window_id) VALUES (?, ?)",
            (sd.CAL_DST_CRC1, window_id),
        )

    from .storage import append_audit

    await append_audit(
        db, ts_utc=sd.CR_C_ISSUED_AT, run_id=sd.RUN_CR_C, actor="C 班长",
        action="APPLY_CORRECTION", station_code="C", entity_type="correction",
        entity_id=sd.CR_C_ID,
        detail={
            "order_ref": sd.CR_C_ORDER_REF,
            "cutoff_utc": "2026-11-01T05:45:00Z",
            "utc_ordered_wall_0130": [
                {"event": "C1", "offset": "-04:00", "utc": "2026-11-01T05:30:00Z"},
                {"event": "C2", "offset": "-05:00", "utc": "2026-11-01T06:30:00Z"},
            ],
            "cutoff_between_two_0130": True,
            "scope": "C only",
        },
    )

    lines = await recompute_station_report_lines(db, sd.CAL_DST_CRC1, "C")
    await publish_report(
        db,
        report_id=sd.DST_C_REVISED_REPORT_ID,
        bundle=sd.DST_BUNDLE,
        kind="REVISED_NEW",
        caliber_id=sd.CAL_DST_CRC1,
        scope_station="C",
        title="2026-11-01 C 工位回拨班报（CR-C 缩短早班后，补签前中间版）",
        issued_at=sd.CR_C_ISSUED_AT,
        source="recompute:CR-C corrected windows",
        lines=lines,
    )
    four = four_col_from_report_lines(lines)
    await append_audit(
        db, ts_utc=sd.CR_C_ISSUED_AT, run_id=sd.RUN_CR_C, actor="shiftreport-engine",
        action="RECOMPUTE_STATION", station_code="C", entity_type="report",
        entity_id=sd.DST_C_REVISED_REPORT_ID,
        detail={"station": "C", "lines": four, "totals": totals_from_report_dicts(lines),
                "note": "C3 仍缺偏移，不参与重算"},
    )
    await append_audit(
        db, ts_utc=sd.CR_C_ISSUED_AT, run_id=sd.RUN_CR_C, actor="shiftreport-engine",
        action="PUBLISH_REPORT", station_code="C", entity_type="report",
        entity_id=sd.DST_C_REVISED_REPORT_ID, detail={"frozen": True},
    )
    return {"lines": lines, "four_columns": four, "totals": totals_from_report_dicts(lines),
            "cutoff_between": True}


# ---------------------------------------------------------------- C3 补签

async def signoff_c3_later_offset(db: aiosqlite.Connection) -> dict[str, Any]:
    """补签原缺偏移件 C3：明确为后一个偏移 -05:00，归入 C 后班。"""
    from .storage import append_audit

    await db.execute(
        """
        INSERT INTO signoffs
            (signoff_id, event_id, signer, signed_at, declared_offset_minutes,
             declared_utc_epoch, run_id, note)
        VALUES (?, 'C3', ?, ?, ?, ?, ?,
                '补签确认：墙钟 01:30 为回拨后第二次出现，明确偏移 -05:00，真实班为 C 后班')
        """,
        (
            sd.SIG_C3_ID, sd.SIG_C3_SIGNER, sd.SIG_C3_AT,
            sd.C3_DECLARED_OFFSET, sd.C3_RESOLVED_EPOCH, sd.RUN_SIG_C3,
        ),
    )
    await db.execute(
        """
        UPDATE events
           SET offset_minutes = ?, utc_epoch = ?, utc_iso = ?,
               status = 'CONFIRMED',
               note = '补签后明确偏移 -05:00（回拨后第二次 01:30），归入 C 后班'
         WHERE event_id = 'C3'
        """,
        (
            sd.C3_DECLARED_OFFSET,
            sd.C3_RESOLVED_EPOCH,
            epoch_to_utc_iso(sd.C3_RESOLVED_EPOCH),
        ),
    )
    await db.execute(
        """
        INSERT INTO event_history
            (event_id, stage, wall_time, offset_minutes, utc_epoch, status,
             changed_at, note)
        VALUES ('C3', 'SIGNOFF', ?, ?, ?, 'CONFIRMED', ?, '补签明确为后一个偏移 -05:00')
        """,
        (sd.C3_WALL, sd.C3_DECLARED_OFFSET, sd.C3_RESOLVED_EPOCH, sd.SIG_C3_AT),
    )
    await db.execute(
        """
        UPDATE review_queue
           SET status = 'RESOLVED', resolved_at = ?, resolved_signoff_id = ?
         WHERE event_id = 'C3'
        """,
        (sd.SIG_C3_AT, sd.SIG_C3_ID),
    )

    await append_audit(
        db, ts_utc=sd.SIG_C3_AT, run_id=sd.RUN_SIG_C3, actor=sd.SIG_C3_SIGNER,
        action="SIGNOFF", station_code="C", entity_type="event", entity_id="C3",
        detail={"signoff_id": sd.SIG_C3_ID, "declared_offset": "-05:00",
                "declared_utc": "2026-11-01T06:30:00Z", "resolved_shift": sd.C_LATE_SHIFT_NO},
    )
    await append_audit(
        db, ts_utc=sd.SIG_C3_AT, run_id=sd.RUN_SIG_C3, actor="shiftreport-engine",
        action="RESOLVE_REVIEW", station_code="C", entity_type="review_queue",
        entity_id="C3", detail={"status": "RESOLVED"},
    )

    lines = await recompute_station_report_lines(db, sd.CAL_DST_CRC1, "C")
    await publish_report(
        db,
        report_id=sd.DST_C_FINAL_REPORT_ID,
        bundle=sd.DST_BUNDLE,
        kind="FINAL_CONFIRMED",
        caliber_id=sd.CAL_DST_CRC1,
        scope_station="C",
        title="2026-11-01 C 工位回拨班报（CR-C + C3 补签后确认结果）",
        issued_at=sd.SIG_C3_AT,
        source="recompute:CR-C windows + C3 signoff(-05:00)",
        lines=lines,
    )
    four = four_col_from_report_lines(lines)
    await append_audit(
        db, ts_utc=sd.SIG_C3_AT, run_id=sd.RUN_SIG_C3, actor="shiftreport-engine",
        action="RECOMPUTE_STATION", station_code="C", entity_type="report",
        entity_id=sd.DST_C_FINAL_REPORT_ID,
        detail={"station": "C", "lines": four, "totals": totals_from_report_dicts(lines)},
    )
    await append_audit(
        db, ts_utc=sd.SIG_C3_AT, run_id=sd.RUN_SIG_C3, actor="shiftreport-engine",
        action="PUBLISH_REPORT", station_code="C", entity_type="report",
        entity_id=sd.DST_C_FINAL_REPORT_ID, detail={"frozen": True, "confirmed": True},
    )
    return {"lines": lines, "four_columns": four, "totals": totals_from_report_dicts(lines)}


# ---------------------------------------------------------------- 只读确认视图

async def load_confirmed_view(db_path: str | Path) -> dict[str, Any]:
    """开一个全新连接读取“确认后结果 + 旧报 + 待核清单”。

    调用两次即得到两次相互独立的读取；结果必须逐字段一致。
    """
    db = await connect_db(db_path)
    try:
        ab_old = await fetch_report_lines(db, sd.AB_OLD_REPORT_ID)
        ab_new_a = await fetch_report_lines(db, sd.AB_NEW_A_REPORT_ID)
        dst_old = await fetch_report_lines(db, sd.DST_OLD_REPORT_ID)
        dst_final_c = await fetch_report_lines(db, sd.DST_C_FINAL_REPORT_ID)
        pending_open = await fetch_open_pending(db)
        pending_all = await fetch_all_pending(db)

        def four(rows: list[dict[str, Any]]) -> list[list[Any]]:
            return [[r["station_code"], r["shift_no"], r["event_no"], int(r["qty"])]
                    for r in rows]

        # 新版 AB 日报 = A 更正重算行 + 从已发旧报原样携带的 B 行（B 未参与更正）
        b_carried = [r for r in ab_old if r["station_code"] == "B"]
        ab_new_daily = four(ab_new_a) + four(b_carried)
        ab_new_daily.sort(key=lambda row: (row[0], row[1], row[2]))

        # 新版 DST 日报 = C 最终确认行 + 从 DST 旧报原样携带的 D 行
        d_carried = [r for r in dst_old if r["station_code"] == "D"]
        dst_new_daily = four(dst_final_c) + four(d_carried)
        dst_new_daily.sort(key=lambda row: (row[0], row[1], row[2]))

        return {
            "ab": {
                "old_report_id": sd.AB_OLD_REPORT_ID,
                "old_four_columns": four(ab_old),
                "new_a_report_id": sd.AB_NEW_A_REPORT_ID,
                "new_daily_four_columns": ab_new_daily,
                "new_a_lines": four(ab_new_a),
                "b_carried_from_old": four(b_carried),
            },
            "dst": {
                "old_report_id": sd.DST_OLD_REPORT_ID,
                "old_four_columns": four(dst_old),
                "final_c_report_id": sd.DST_C_FINAL_REPORT_ID,
                "new_daily_four_columns": dst_new_daily,
                "final_c_lines": four(dst_final_c),
                "d_carried_from_old": four(d_carried),
            },
            "pending_open": [
                {
                    "event_id": p["event_id"],
                    "station_code": p["station_code"],
                    "wall_time": p["wall_time"],
                    "offset_minutes": p["offset_minutes"],
                    "reason": p["reason"],
                    "candidates": p["candidates"],
                    "status": p["status"],
                }
                for p in pending_open
            ],
            "pending_history": [
                {
                    "event_id": p["event_id"],
                    "station_code": p["station_code"],
                    "wall_time": p["wall_time"],
                    "offset_minutes": p["offset_minutes"],
                    "status": p["status"],
                    "resolved_at": p["resolved_at"],
                    "resolved_signoff_id": p["resolved_signoff_id"],
                }
                for p in pending_all
            ],
        }
    finally:
        await db.close()


def view_to_json(view: dict[str, Any]) -> str:
    return json.dumps(view, ensure_ascii=False, sort_keys=True, indent=2)
