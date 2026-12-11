"""报表冻结、哈希与 CSV 出件工具。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Iterable, Sequence

import aiosqlite

from .storage import LEGACY_HEADER


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def four_column_csv(rows: Sequence[Sequence[Any]]) -> str:
    """按旧四列口径序列化（``\\n`` 行尾，UTF-8）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(LEGACY_HEADER)
    for row in rows:
        writer.writerow(list(row))
    return buffer.getvalue()


def write_csv(path: str | Path, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(list(row))
    return path


def read_csv_rows(path: str | Path) -> tuple[list[str], list[list[str]]]:
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        rows = list(reader)
    if not rows:
        return [], []
    return rows[0], rows[1:]


def canonical_lines_hash(lines: Sequence[dict[str, Any]]) -> str:
    payload = [
        [
            line["station_code"],
            line["shift_no"],
            line["event_no"],
            int(line["qty"]),
        ]
        for line in lines
    ]
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=False))


async def publish_report(
    db: aiosqlite.Connection,
    *,
    report_id: str,
    bundle: str,
    kind: str,
    title: str,
    issued_at: str,
    source: str,
    lines: Sequence[dict[str, Any]],
    caliber_id: str | None = None,
    scope_station: str | None = None,
    content_sha256: str = "",
) -> None:
    """插入一张不可变报表头及其明细；调用方负责 commit 与审计。

    触发器会阻止之后对 report_versions / report_lines 的 UPDATE/DELETE。
    """
    if not content_sha256:
        content_sha256 = canonical_lines_hash(lines)
    await db.execute(
        """
        INSERT INTO report_versions
            (report_id, bundle, scope_station, kind, caliber_id, title,
             issued_at, source, content_sha256, frozen)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            report_id,
            bundle,
            scope_station,
            kind,
            caliber_id,
            title,
            issued_at,
            source,
            content_sha256,
        ),
    )
    for line_no, line in enumerate(lines, start=1):
        await db.execute(
            """
            INSERT INTO report_lines
                (report_id, line_no, station_code, shift_no, shift_label,
                 event_id, event_no, qty, wall_time, offset_minutes, utc_iso,
                 window_id, basis)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                line_no,
                line["station_code"],
                line["shift_no"],
                line.get("shift_label", ""),
                line["event_id"],
                line["event_no"],
                int(line["qty"]),
                line.get("wall_time", ""),
                line.get("offset_minutes"),
                line.get("utc_iso", ""),
                line.get("window_id"),
                line.get("basis", "BASE"),
            ),
        )
