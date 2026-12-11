"""确定性建库与基础数据播种：旧四列 CSV 导入 + 两张旧报冻结 + 待核登记。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiosqlite

from . import scenario_data as sd
from .domain import Event, Window, recompute_station
from .reports import four_column_csv, publish_report, read_csv_rows, sha256_bytes
from .storage import (
    DEFAULT_DB_PATH,
    LEGACY_CSV_PATH,
    LEGACY_HEADER,
    append_audit,
    connect_db,
    init_schema,
)
from .timeutil import epoch_to_utc_iso

RUN_SEED = "RUN-SEED-BASE"
ACTOR_SEED = "shiftreport-seed"


def _event_to_domain(seed: sd.EventSeed) -> Event:
    return Event(
        event_id=seed.event_id,
        station_code=seed.station_code,
        event_no=seed.event_no,
        qty=seed.qty,
        wall_time=seed.wall_time,
        offset_minutes=seed.offset_minutes,
        utc_epoch=seed.utc_epoch,
        status=seed.status,
        note=seed.note,
    )


def _window(
    window_id: str,
    station: str,
    shift_no: str,
    label: str,
    start: int,
    end: int,
    *,
    basis: str = "BASE",
    correction_id: str | None = None,
    run_id: str = RUN_SEED,
) -> dict[str, Any]:
    return {
        "window_id": window_id,
        "station_code": station,
        "shift_no": shift_no,
        "label": label,
        "start_epoch": start,
        "end_epoch": end,
        "basis": basis,
        "correction_id": correction_id,
        "created_run": run_id,
    }


def base_windows() -> list[dict[str, Any]]:
    """播种时存在的原始班窗（更正窗由 scenario.apply_* 追加）。"""
    return [
        _window(
            sd.W_A_NIGHT_ORIG, "A", sd.A_NIGHT_SHIFT_NO,
            "周一夜班 22:00–次日06:00（原班表，半开截止）",
            sd.A_NIGHT_START_EPOCH, sd.A_NIGHT_END_ORIG_EPOCH,
        ),
        _window(
            sd.W_A_DAY_ORIG, "A", sd.A_DAY_SHIFT_NO,
            "周二白班 06:00–14:00（原班表）",
            sd.A_NIGHT_END_ORIG_EPOCH, sd.A_DAY_END_EPOCH,
        ),
        _window(
            sd.W_B_NIGHT, "B", sd.B_SHIFT_NO,
            "B 工位独立夜班（B 自有班表 22:00–06:00，与 A 更正无关）",
            sd.A_NIGHT_START_EPOCH, sd.A_NIGHT_END_ORIG_EPOCH,
        ),
        _window(
            sd.W_C_EARLY_ORIG, "C", sd.C_EARLY_SHIFT_NO,
            "C 回拨夜·早实际班（周六22:00 -04 至回拨点 01:00 -05 = 06:00Z）",
            sd.C_EARLY_START_EPOCH, sd.C_EARLY_END_ORIG_EPOCH,
        ),
        _window(
            sd.W_C_LATE_ORIG, "C", sd.C_LATE_SHIFT_NO,
            "C 回拨夜·后实际班（回拨点 01:00 -05 = 06:00Z 起）",
            sd.C_LATE_START_EPOCH, sd.C_LATE_END_EPOCH,
        ),
        _window(
            sd.W_D_NIGHT, "D", sd.D_SHIFT_NO,
            "D 工位夜班（同墙钟 01:30，D 自有班表，不受 C 改期影响）",
            sd.D_START_EPOCH, sd.D_END_EPOCH,
        ),
    ]


def base_calibers() -> dict[str, tuple[str, str, str, list[str]]]:
    return {
        sd.CAL_AB_ORIG: (
            "AB-ORIG",
            "A/B 周一夜报原口径（A 22:00–06:00；B 独立班表）",
            sd.AB_BUSINESS_DAY,
            [sd.W_A_NIGHT_ORIG, sd.W_A_DAY_ORIG, sd.W_B_NIGHT],
        ),
        sd.CAL_DST_ORIG: (
            "DST-ORIG",
            "跨夏令时回拨夜原口径（两个实际班 + D 对照班）",
            sd.DST_BUSINESS_DAY,
            [sd.W_C_EARLY_ORIG, sd.W_C_LATE_ORIG, sd.W_D_NIGHT],
        ),
    }


def _line_dict(line, seed_by_id: dict[str, sd.EventSeed]) -> dict[str, Any]:
    seed = seed_by_id[line.event_id]
    return {
        "station_code": line.station_code,
        "shift_no": line.shift_no,
        "shift_label": line.shift_label,
        "event_id": line.event_id,
        "event_no": line.event_no,
        "qty": line.qty,
        "wall_time": seed.wall_time,
        "offset_minutes": seed.offset_minutes,
        "utc_iso": epoch_to_utc_iso(line.utc_epoch),
        "window_id": line.window_id,
        "basis": line.basis,
    }


async def seed_base(db: aiosqlite.Connection) -> dict[str, Any]:
    """写入全部基础数据并冻结两张旧报。返回播种期摘要。"""
    for code, name, tz_hint in sd.STATION_SEEDS:
        await db.execute(
            "INSERT INTO stations(code, name, tz_hint) VALUES (?, ?, ?)",
            (code, name, tz_hint),
        )

    seed_by_id: dict[str, sd.EventSeed] = {}
    for seed in sd.EVENT_SEEDS:
        seed_by_id[seed.event_id] = seed
        await db.execute(
            """
            INSERT INTO events
                (event_id, station_code, event_no, qty, wall_time,
                 offset_minutes, utc_epoch, utc_iso, status, note, created_stage)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SEED')
            """,
            (
                seed.event_id,
                seed.station_code,
                seed.event_no,
                seed.qty,
                seed.wall_time,
                seed.offset_minutes,
                seed.utc_epoch,
                epoch_to_utc_iso(seed.utc_epoch) if seed.utc_epoch is not None else None,
                seed.status,
                seed.note,
            ),
        )
        await db.execute(
            """
            INSERT INTO event_history
                (event_id, stage, wall_time, offset_minutes, utc_epoch,
                 status, changed_at, note)
            VALUES (?, 'SEED', ?, ?, ?, ?, ?, ?)
            """,
            (
                seed.event_id,
                seed.wall_time,
                seed.offset_minutes,
                seed.utc_epoch,
                seed.status,
                sd.BUILD_TS,
                "基础录入快照（缺偏移件保留 NULL 偏移原貌）",
            ),
        )

    for window in base_windows():
        await db.execute(
            """
            INSERT INTO shift_windows
                (window_id, station_code, shift_no, label, start_epoch, end_epoch,
                 basis, correction_id, created_run)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                window["window_id"],
                window["station_code"],
                window["shift_no"],
                window["label"],
                window["start_epoch"],
                window["end_epoch"],
                window["basis"],
                window["correction_id"],
                window["created_run"],
            ),
        )

    for caliber_id, (code, title, day, window_ids) in base_calibers().items():
        await db.execute(
            "INSERT INTO calibers(caliber_id, code, title, business_day, created_run) "
            "VALUES (?, ?, ?, ?, ?)",
            (caliber_id, code, title, day, RUN_SEED),
        )
        for window_id in window_ids:
            await db.execute(
                "INSERT INTO caliber_windows(caliber_id, window_id) VALUES (?, ?)",
                (caliber_id, window_id),
            )

    await append_audit(
        db, ts_utc=sd.BUILD_TS, run_id=RUN_SEED, actor=ACTOR_SEED,
        action="INIT_SCHEMA", entity_type="database", entity_id="shift_report",
        detail={"schema_version": "1", "aiosqlite": True},
    )

    # ---- 第一幕：直接读入“先前留下的四列 CSV”，原样冻结为已发旧报 R-AB-OLD ----
    csv_bytes = Path(LEGACY_CSV_PATH).read_bytes()
    csv_sha = sha256_bytes(csv_bytes)
    header, raw_rows = read_csv_rows(LEGACY_CSV_PATH)
    if header != LEGACY_HEADER:
        raise RuntimeError(f"旧四列 CSV 表头异常: {header!r} != {LEGACY_HEADER!r}")
    csv_rows: list[tuple[str, str, str, int]] = []
    for raw in raw_rows:
        if not raw:
            continue
        if len(raw) != 4:
            raise RuntimeError(f"旧四列 CSV 行不是四列: {raw!r}")
        csv_rows.append((raw[0], raw[1], raw[2], int(raw[3])))
    if csv_rows != sd.LEGACY_EXPECTED_ROWS:
        raise RuntimeError(f"旧四列 CSV 内容与题面期望不一致: {csv_rows!r}")

    legacy_lines: list[dict[str, Any]] = []
    for station, shift_no, event_no, qty in csv_rows:
        seed = seed_by_id[event_no]
        legacy_lines.append(
            {
                "station_code": station,
                "shift_no": shift_no,
                "shift_label": "旧日报原班号（CSV 原样保留）",
                "event_id": seed.event_id,
                "event_no": event_no,
                "qty": qty,
                "wall_time": seed.wall_time,
                "offset_minutes": seed.offset_minutes,
                "utc_iso": epoch_to_utc_iso(seed.utc_epoch) if seed.utc_epoch else "",
                "window_id": None,
                "basis": "LEGACY_CSV",
            }
        )

    await publish_report(
        db,
        report_id=sd.AB_OLD_REPORT_ID,
        bundle=sd.AB_BUNDLE,
        kind="ISSUED_OLD",
        caliber_id=sd.CAL_AB_ORIG,
        title="2026-12-08 旧日报（A/B，按录入事件时间的原口径，已发冻结）",
        issued_at="2026-12-08T06:30:00+08:00",
        source=f"legacy_csv:{LEGACY_CSV_PATH.name}",
        lines=legacy_lines,
        content_sha256=csv_sha,
    )
    await db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('legacy_csv_sha256', ?)",
        (csv_sha,),
    )
    await append_audit(
        db, ts_utc="2026-12-08T06:30:00+08:00", run_id=RUN_SEED, actor=ACTOR_SEED,
        action="IMPORT_LEGACY_CSV", entity_type="report", entity_id=sd.AB_OLD_REPORT_ID,
        detail={"path": str(LEGACY_CSV_PATH), "header": LEGACY_HEADER,
                "rows": len(csv_rows), "sha256": csv_sha},
    )
    await append_audit(
        db, ts_utc="2026-12-08T06:30:00+08:00", run_id=RUN_SEED, actor=ACTOR_SEED,
        action="FREEZE_REPORT", station_code=None, entity_type="report",
        entity_id=sd.AB_OLD_REPORT_ID, detail={"lines": len(legacy_lines), "immutable": True},
    )

    # ---- 第二幕：按原口径重算 DST 旧报并冻结（C3 缺偏移，不进入） ----
    domain_events = [_event_to_domain(s) for s in sd.EVENT_SEEDS]
    domain_windows = [
        Window(
            window_id=w["window_id"], station_code=w["station_code"],
            shift_no=w["shift_no"], label=w["label"],
            start_epoch=w["start_epoch"], end_epoch=w["end_epoch"],
            basis=w["basis"],
        )
        for w in base_windows()
    ]
    dst_old_lines: list[dict[str, Any]] = []
    for station in ("C", "D"):
        for line in recompute_station(station, domain_windows, domain_events):
            dst_old_lines.append(_line_dict(line, seed_by_id))
    # 行序按工位再按 UTC，保证 C1/C2/D1 的展示稳定
    dst_old_lines.sort(key=lambda l: (l["station_code"], l["utc_iso"], l["event_id"]))

    await publish_report(
        db,
        report_id=sd.DST_OLD_REPORT_ID,
        bundle=sd.DST_BUNDLE,
        kind="ISSUED_OLD",
        caliber_id=sd.CAL_DST_ORIG,
        title="2026-11-01 跨夏令时回拨旧日报（原口径，已发冻结；缺偏移 C3 不在内）",
        issued_at="2026-11-01T08:00:00-05:00",
        source="recompute:events+base_windows",
        lines=dst_old_lines,
    )
    await append_audit(
        db, ts_utc="2026-11-01T08:00:00-05:00", run_id=RUN_SEED, actor=ACTOR_SEED,
        action="ISSUE_REPORT", entity_type="report", entity_id=sd.DST_OLD_REPORT_ID,
        detail={"lines": len(dst_old_lines), "excluded_pending": ["C3"]},
    )

    # ---- 待核清单：C3 缺偏移，两个实际班都可能接到 ----
    candidates = [
        {
            "window_id": sd.W_C_EARLY_ORIG,
            "shift_no": sd.C_EARLY_SHIFT_NO,
            "possible_offset_minutes": sd.C1_OFFSET,
            "instant_utc": "2026-11-01T05:30:00Z",
            "reason": "若偏移为 -04:00，墙钟 01:30 是回拨前第一次出现，归早班",
        },
        {
            "window_id": sd.W_C_LATE_ORIG,
            "shift_no": sd.C_LATE_SHIFT_NO,
            "possible_offset_minutes": sd.C2_OFFSET,
            "instant_utc": "2026-11-01T06:30:00Z",
            "reason": "若偏移为 -05:00，墙钟 01:30 是回拨后第二次出现，归后班",
        },
    ]
    await db.execute(
        """
        INSERT INTO review_queue
            (event_id, station_code, reason, candidates_json, status, opened_stage)
        VALUES ('C3', 'C', ?, ?, 'OPEN', 'SEED')
        """,
        (
            "来件只有墙钟 2026-11-01 01:30，缺少明确 UTC 偏移；"
            "回拨夜同一墙钟对应两个实际时刻，两个班都可能接到",
            json.dumps(candidates, ensure_ascii=False),
        ),
    )
    await append_audit(
        db, ts_utc=sd.BUILD_TS, run_id=RUN_SEED, actor=ACTOR_SEED,
        action="OPEN_REVIEW", station_code="C", entity_type="event", entity_id="C3",
        detail={"candidates": [c["window_id"] for c in candidates]},
    )

    await db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('seeded_at', ?)", (sd.BUILD_TS,)
    )
    return {"legacy_sha256": csv_sha, "dst_old_line_count": len(dst_old_lines)}


async def build_base_database(
    db_path: str | Path | None = None, *, reset: bool = True
) -> Path:
    """重建一个只含基础状态的 aiosqlite 库（供 demo 时间线与测试使用）。"""
    path = Path(db_path if db_path is not None else DEFAULT_DB_PATH)
    if reset and str(path) != ":memory:" and path.exists():
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    db = await connect_db(path)
    try:
        await init_schema(db)
        await seed_base(db)
        await db.commit()
    finally:
        await db.close()
    return path
