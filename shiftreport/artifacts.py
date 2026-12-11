"""把数据库中的冻结报表与待核/审计流水导出为可直接重读的 CSV/JSON 出件。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import aiosqlite

from . import scenario_data as sd
from .reports import four_column_csv, sha256_bytes, write_csv
from .scenario import load_confirmed_view, view_to_json
from .storage import (
    DEFAULT_DB_PATH,
    LEGACY_CSV_PATH,
    LEGACY_HEADER,
    OUTPUT_DIR,
    PENDING_DIR,
    REPORT_DIR,
    connect_db,
    fetch_audit,
)
from .timeutil import offset_label

RICH_HEADER = [
    "报告", "工位", "原班号", "班次说明", "原事件号", "件数",
    "事件墙钟", "偏移", "事件UTC", "班窗ID", "口径",
]


def _rich_rows(report_id: str, rows: list[dict[str, Any]], report_title: str) -> list[list[Any]]:
    out: list[list[Any]] = []
    for r in rows:
        out.append([
            report_title,
            r["station_code"],
            r["shift_no"],
            r.get("shift_label", ""),
            r["event_no"],
            int(r["qty"]),
            r.get("wall_time", ""),
            offset_label(r.get("offset_minutes")),
            r.get("utc_iso", ""),
            r.get("window_id") or "",
            r.get("basis", ""),
        ])
    return out


async def export_all(
    db_path: str | Path = DEFAULT_DB_PATH,
    output_dir: str | Path = OUTPUT_DIR,
    view: dict[str, Any] | None = None,
) -> dict[str, Path]:
    out = Path(output_dir)
    reports = out / "reports"
    pending = out / "pending"
    reports.mkdir(parents=True, exist_ok=True)
    pending.mkdir(parents=True, exist_ok=True)

    db = await connect_db(db_path)
    written: dict[str, Path] = {}
    try:
        ab_old = await _lines(db, sd.AB_OLD_REPORT_ID)
        ab_new_a = await _lines(db, sd.AB_NEW_A_REPORT_ID)
        dst_old = await _lines(db, sd.DST_OLD_REPORT_ID)
        dst_rev = await _lines(db, sd.DST_C_REVISED_REPORT_ID)
        dst_final = await _lines(db, sd.DST_C_FINAL_REPORT_ID)

        # 1) 第一幕旧日报：与先前四列 CSV 同列同内容的冻结出件
        ab_old_four = [[r["station_code"], r["shift_no"], r["event_no"], int(r["qty"])]
                       for r in ab_old]
        path = reports / "20261208_旧日报_四列冻结.csv"
        path.write_text(four_column_csv(ab_old_four), encoding="utf-8")
        written["ab_old_four_csv"] = path

        # 2) 第一幕新版日报：A 更正重算行 + 原样携带的 B 行
        ab_new_daily_rows = list(ab_new_a) + [r for r in ab_old if r["station_code"] == "B"]
        ab_new_daily_rows.sort(key=lambda r: (r["station_code"], r["utc_iso"], r["event_id"]))
        path = reports / "20261208_新版日报_更正后.csv"
        write_csv(path, RICH_HEADER,
                  _rich_rows(sd.AB_NEW_A_REPORT_ID, ab_new_daily_rows,
                             "2026-12-08 新版日报（CR-A 05:30 口径，含未改动的 B）"))
        written["ab_new_csv"] = path

        # 3) 第二幕 DST 旧日报四列冻结
        dst_old_four = [[r["station_code"], r["shift_no"], r["event_no"], int(r["qty"])]
                        for r in dst_old]
        path = reports / "20261101_旧日报_DST_四列冻结.csv"
        path.write_text(four_column_csv(dst_old_four), encoding="utf-8")
        written["dst_old_four_csv"] = path

        # 4) 第二幕 DST 中间版（更正后/补签前）与最终确认版
        path = reports / "20261101_C工位_更正中间版.csv"
        write_csv(path, RICH_HEADER,
                  _rich_rows(sd.DST_C_REVISED_REPORT_ID, dst_rev,
                             "2026-11-01 C 工位中间版（CR-C 后、C3 补签前）"))
        written["dst_revised_csv"] = path

        dst_new_daily_rows = list(dst_final) + [r for r in dst_old if r["station_code"] == "D"]
        dst_new_daily_rows.sort(key=lambda r: (r["station_code"], r["utc_iso"], r["event_id"]))
        path = reports / "20261101_新版日报_DST_确认后.csv"
        write_csv(path, RICH_HEADER,
                  _rich_rows(sd.DST_C_FINAL_REPORT_ID, dst_new_daily_rows,
                             "2026-11-01 新版 DST 日报（CR-C + C3 补签后确认结果，含 D）"))
        written["dst_new_csv"] = path

        # 5) 全量事件追溯：任意报表行 -> 原事件/UTC/班窗/口径/报表
        trace_rows = await db.execute_fetchall(
            """
            SELECT rv.report_id, rv.title AS report_title, rl.line_no,
                   rl.station_code, rl.shift_no, rl.shift_label,
                   rl.event_id, rl.event_no, rl.qty, rl.wall_time,
                   rl.offset_minutes, rl.utc_iso, rl.window_id, rl.basis
              FROM report_lines rl
              JOIN report_versions rv ON rv.report_id = rl.report_id
             ORDER BY rv.issued_at, rv.report_id, rl.line_no
            """
        )
        trace_header = ["报表ID", "报表标题", "行号", "工位", "原班号", "班次说明",
                        "原事件ID", "原事件号", "件数", "事件墙钟", "偏移",
                        "事件UTC", "班窗ID", "口径"]
        trace_data = [[
            r["report_id"], r["report_title"], r["line_no"], r["station_code"],
            r["shift_no"], r["shift_label"], r["event_id"], r["event_no"], r["qty"],
            r["wall_time"], offset_label(r["offset_minutes"]), r["utc_iso"],
            r["window_id"] or "", r["basis"],
        ] for r in trace_rows]
        path = reports / "事件追溯明细_报表到原事件.csv"
        write_csv(path, trace_header, trace_data)
        written["trace_csv"] = path

        # 6) 待核清单：旧报时点（C3 缺偏移原貌 + 两个候选班）
        c3_queue = await (
            await db.execute(
                "SELECT reason, candidates_json FROM review_queue WHERE event_id='C3'"
            )
        ).fetchone()
        c3_seed_hist = await (
            await db.execute(
                "SELECT wall_time, offset_minutes FROM event_history "
                "WHERE event_id='C3' AND stage='SEED' ORDER BY history_id LIMIT 1"
            )
        ).fetchone()
        candidates = json.loads(c3_queue["candidates_json"])
        path = pending / "待核清单_旧报时点.csv"
        write_csv(
            path,
            ["原事件号", "工位", "墙钟时间", "缺失字段", "候选实际班1", "候选UTC1",
             "候选偏移1", "候选实际班2", "候选UTC2", "候选偏移2", "待核原因"],
            [[
                "C3", "C", c3_seed_hist["wall_time"], "UTC 偏移",
                candidates[0]["shift_no"], candidates[0]["instant_utc"],
                offset_label(candidates[0]["possible_offset_minutes"]),
                candidates[1]["shift_no"], candidates[1]["instant_utc"],
                offset_label(candidates[1]["possible_offset_minutes"]),
                c3_queue["reason"],
            ]],
        )
        written["pending_old_csv"] = path

        # 7) 当前待核清单（补签后应为空，仅保留表头，证明队列可独立读取）
        open_rows = await db.execute_fetchall(
            "SELECT event_id, station_code FROM review_queue WHERE status='OPEN' ORDER BY event_id"
        )
        path = pending / "待核清单_当前.csv"
        write_csv(path, ["原事件号", "工位", "状态"],
                  [[r["event_id"], r["station_code"], "OPEN"] for r in open_rows])
        written["pending_current_csv"] = path

        # 8) 补签/待核全流水
        lifecycle = await db.execute_fetchall(
            """
            SELECT h.event_id, h.stage, h.wall_time, h.offset_minutes, h.utc_epoch,
                   h.status, h.changed_at, h.note,
                   s.signoff_id, s.signer, s.declared_offset_minutes
              FROM event_history h
              LEFT JOIN signoffs s ON s.event_id = h.event_id AND h.stage='SIGNOFF'
             WHERE h.event_id='C3'
             ORDER BY h.history_id
            """
        )
        path = pending / "C3补签与待核流水.csv"
        write_csv(
            path,
            ["原事件号", "阶段", "墙钟", "偏移", "UTC纪元", "状态", "时刻", "说明",
             "补签单号", "补签人", "补签偏移"],
            [[r["event_id"], r["stage"], r["wall_time"],
              offset_label(r["offset_minutes"]), r["utc_epoch"] or "", r["status"],
              r["changed_at"], r["note"], r["signoff_id"] or "", r["signer"] or "",
              offset_label(r["declared_offset_minutes"]) if r["declared_offset_minutes"] is not None else ""]
             for r in lifecycle],
        )
        written["c3_lifecycle_csv"] = path

        # 9) 审计流水
        audit_rows = await fetch_audit(db)
        path = out / "audit_log.csv"
        write_csv(
            path,
            ["audit_id", "ts_utc", "run_id", "actor", "action", "station_code",
             "entity_type", "entity_id", "detail"],
            [[r["audit_id"], r["ts_utc"], r["run_id"], r["actor"], r["action"],
              r["station_code"] or "", r["entity_type"], r["entity_id"], r["detail"]]
             for r in audit_rows],
        )
        written["audit_csv"] = path
    finally:
        await db.close()

    # 10) 确认结果只读视图（两次独立读取中的第一次落盘）
    if view is None:
        view = await load_confirmed_view(db_path)
    view_path = out / "confirmed_view.json"
    view_path.write_text(view_to_json(view) + "\n", encoding="utf-8")
    written["confirmed_view_json"] = view_path
    return written


async def _lines(db: aiosqlite.Connection, report_id: str) -> list[dict[str, Any]]:
    from .storage import fetch_report_lines
    return await fetch_report_lines(db, report_id)


def hash_artifact(path: str | Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def build_manifest(db_path: str | Path, written: dict[str, Path],
                    verification_payload: dict[str, Any] | None = None,
                    out_dir: str | Path | None = None) -> Path:
    out = Path(out_dir) if out_dir is not None else Path(db_path).parent
    files: dict[str, dict[str, Any]] = {}
    for key, path in written.items():
        p = Path(path)
        if not p.exists():
            continue
        try:
            rel = str(p.relative_to(out))
        except ValueError:
            rel = str(p)
        files[key] = {"path": rel, "bytes": p.stat().st_size, "sha256": hash_artifact(p)}
    db = Path(db_path)
    if db.exists():
        try:
            db_rel = str(db.relative_to(out))
        except ValueError:
            db_rel = str(db)
        files["sqlite_database"] = {
            "path": db_rel,
            "bytes": db.stat().st_size,
            "sha256": hash_artifact(db),
        }
    legacy = LEGACY_CSV_PATH
    repo_root = Path(__file__).resolve().parent.parent
    files["legacy_four_column_csv_source"] = {
        "path": str(legacy.relative_to(repo_root)),
        "bytes": legacy.stat().st_size,
        "sha256": hash_artifact(legacy),
    }
    manifest = {
        "title": "可复算班报出件 manifest（aiosqlite）",
        "scenario": {
            "ab_business_day": sd.AB_BUSINESS_DAY,
            "dst_business_day": sd.DST_BUSINESS_DAY,
            "cr_a": sd.CR_A_ID,
            "cr_c": sd.CR_C_ID,
            "signoff_c3": sd.SIG_C3_ID,
            "a_corrected_end_utc": "2026-12-07T21:30:00Z",
            "dst_c_cutoff_utc": "2026-11-01T05:45:00Z",
            "dst_two_wall_0130_utc": ["2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z"],
        },
        "verification_ok": (verification_payload or {}).get("ok"),
        "files": files,
    }
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    return manifest_path
