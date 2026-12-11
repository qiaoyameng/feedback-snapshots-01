"""aiosqlite 连接、初始化与只读仓储查询。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

import aiosqlite

from .schema import SCHEMA_SQL, SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
OUTPUT_DIR = REPO_ROOT / "output"
REPORT_DIR = OUTPUT_DIR / "reports"
PENDING_DIR = OUTPUT_DIR / "pending"
DEFAULT_DB_PATH = OUTPUT_DIR / "shift_report.db"
LEGACY_CSV_PATH = DATA_DIR / "legacy_shift_report.csv"

LEGACY_HEADER = ["工位", "原班号", "原事件号", "件数"]


async def connect_db(path: str | Path = DEFAULT_DB_PATH) -> aiosqlite.Connection:
    """打开一个带 Row 工厂、外键与 WAL 的 aiosqlite 连接。"""
    path = Path(path)
    if path.parent and str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(str(path))
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    await db.execute("PRAGMA busy_timeout = 8000")
    if str(path) != ":memory:":
        await db.execute("PRAGMA journal_mode = WAL")
    return db


async def init_schema(db: aiosqlite.Connection) -> None:
    await db.executescript(SCHEMA_SQL)
    await db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    await db.commit()


async def append_audit(
    db: aiosqlite.Connection,
    *,
    ts_utc: str,
    run_id: str,
    actor: str,
    action: str,
    station_code: Optional[str] = None,
    entity_type: str = "",
    entity_id: str = "",
    detail: Any = None,
) -> int:
    """追加一条审计记录，返回 audit_id。detail 统一序列化为 JSON 文本。"""
    detail_text = "" if detail is None else json.dumps(detail, ensure_ascii=False, sort_keys=True)
    cursor = await db.execute(
        """
        INSERT INTO audit_log
            (ts_utc, run_id, actor, action, station_code, entity_type, entity_id, detail)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (ts_utc, run_id, actor, action, station_code, entity_type, entity_id, detail_text),
    )
    return int(cursor.lastrowid)


async def fetch_report_lines(db: aiosqlite.Connection, report_id: str) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
        SELECT line_no, station_code, shift_no, shift_label, event_id, event_no,
               qty, wall_time, offset_minutes, utc_iso, window_id, basis
        FROM report_lines WHERE report_id = ? ORDER BY line_no
        """,
        (report_id,),
    )
    return [dict(row) for row in rows]


async def fetch_report_version(db: aiosqlite.Connection, report_id: str) -> Optional[dict[str, Any]]:
    row = await (
        await db.execute("SELECT * FROM report_versions WHERE report_id = ?", (report_id,))
    ).fetchone()
    return dict(row) if row else None


async def fetch_windows_for_caliber(
    db: aiosqlite.Connection, caliber_id: str
) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
        SELECT w.window_id, w.station_code, w.shift_no, w.label,
               w.start_epoch, w.end_epoch, w.basis, w.correction_id
        FROM shift_windows w
        JOIN caliber_windows cw ON cw.window_id = w.window_id
        WHERE cw.caliber_id = ?
        ORDER BY w.station_code, w.start_epoch, w.window_id
        """,
        (caliber_id,),
    )
    return [dict(row) for row in rows]


async def fetch_events(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
        SELECT event_id, station_code, event_no, qty, wall_time,
               offset_minutes, utc_epoch, utc_iso, status, note
        FROM events ORDER BY station_code, utc_epoch IS NULL, utc_epoch, event_id
        """
    )
    return [dict(row) for row in rows]


async def fetch_open_pending(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
        SELECT q.event_id, q.station_code, q.reason, q.candidates_json,
               q.status, q.opened_stage, e.wall_time, e.offset_minutes
        FROM review_queue q JOIN events e ON e.event_id = q.event_id
        WHERE q.status = 'OPEN'
        ORDER BY q.event_id
        """
    )
    result = [dict(row) for row in rows]
    for item in result:
        item["candidates"] = json.loads(item.pop("candidates_json"))
    return result


async def fetch_all_pending(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await db.execute_fetchall(
        """
        SELECT q.event_id, q.station_code, q.reason, q.candidates_json,
               q.status, q.opened_stage, q.resolved_at, q.resolved_signoff_id,
               e.wall_time, e.offset_minutes
        FROM review_queue q JOIN events e ON e.event_id = q.event_id
        ORDER BY q.opened_stage, q.event_id
        """
    )
    result = [dict(row) for row in rows]
    for item in result:
        item["candidates"] = json.loads(item.pop("candidates_json"))
    return result


async def fetch_audit(db: aiosqlite.Connection, run_id: Optional[str] = None) -> list[dict[str, Any]]:
    if run_id is None:
        rows = await db.execute_fetchall(
            "SELECT * FROM audit_log ORDER BY audit_id"
        )
    else:
        rows = await db.execute_fetchall(
            "SELECT * FROM audit_log WHERE run_id = ? ORDER BY audit_id",
            (run_id,),
        )
    return [dict(row) for row in rows]


async def audit_station_delta(
    db: aiosqlite.Connection, run_id: str
) -> dict[str, int]:
    """统计某次运行在各工位上的审计记录数（NULL 为全局记录）。"""
    rows = await db.execute_fetchall(
        "SELECT COALESCE(station_code, '<GLOBAL>') AS station, COUNT(*) AS n "
        "FROM audit_log WHERE run_id = ? GROUP BY station_code ORDER BY station",
        (run_id,),
    )
    return {row["station"]: int(row["n"]) for row in rows}


def ensure_output_dirs() -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
