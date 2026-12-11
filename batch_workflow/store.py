"""Versioned batch workflow storage built on top of aiosqlite.

The module implements the invariants of the batch archive / quality-check /
publication lifecycle:

* archiving persists batch headers and detail rows first, as immutable versions;
* every QC run is bound to the exact detail-version set it was dispatched
  against and records the fingerprint/total the QC worker actually read;
* a QC result only authorizes publication of the very same detail version;
  a stale pass for v1 can never switch a batch to v2;
* publication reads the header and the visible details of one identical
  version inside a single transaction;
* every state transition is appended to ``workflow_events`` so that historical
  v1, official v2 and the mid-flow "pending verification" state stay queryable
  after a process restart.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

import aiosqlite

from .errors import (
    BatchWorkflowError,
    NotFoundError,
    QcNotPassedError,
    VersionAuthorizationError,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('initial', 'correction')),
    header_version_id TEXT,
    detail_version_id TEXT,
    received_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS batch_header_versions (
    header_version_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    declared_total INTEGER NOT NULL,
    header_ref TEXT,
    received_at TEXT NOT NULL,
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    UNIQUE(batch_id, version_no)
);

CREATE TABLE IF NOT EXISTS detail_versions (
    detail_version_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    total_amount INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    receipt_id TEXT NOT NULL REFERENCES receipts(receipt_id),
    UNIQUE(batch_id, version_no)
);

CREATE TABLE IF NOT EXISTS detail_rows (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    detail_version_id TEXT NOT NULL REFERENCES detail_versions(detail_version_id),
    line_no INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    visible INTEGER NOT NULL DEFAULT 1,
    row_ref TEXT,
    UNIQUE(detail_version_id, line_no)
);

CREATE TABLE IF NOT EXISTS qc_runs (
    qc_run_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    detail_version_id TEXT NOT NULL REFERENCES detail_versions(detail_version_id),
    header_version_id TEXT NOT NULL REFERENCES batch_header_versions(header_version_id),
    input_fingerprint TEXT NOT NULL,
    input_total INTEGER NOT NULL,
    declared_total INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'passed', 'failed')),
    read_fingerprint TEXT,
    observed_total INTEGER,
    fingerprint_match INTEGER,
    total_match INTEGER,
    verdict TEXT,
    reason TEXT,
    dispatched_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS qc_results (
    qc_result_id TEXT PRIMARY KEY,
    qc_run_id TEXT NOT NULL REFERENCES qc_runs(qc_run_id),
    batch_id TEXT NOT NULL,
    detail_version_id TEXT NOT NULL REFERENCES detail_versions(detail_version_id),
    detail_fingerprint TEXT NOT NULL,
    observed_total INTEGER NOT NULL,
    declared_total INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publications (
    publication_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    header_version_id TEXT NOT NULL REFERENCES batch_header_versions(header_version_id),
    detail_version_id TEXT NOT NULL REFERENCES detail_versions(detail_version_id),
    qc_run_id TEXT NOT NULL REFERENCES qc_runs(qc_run_id),
    qc_result_id TEXT NOT NULL REFERENCES qc_results(qc_result_id),
    fingerprint TEXT NOT NULL,
    published_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'superseded')),
    UNIQUE(batch_id, detail_version_id)
);

CREATE TABLE IF NOT EXISTS batch_current (
    batch_id TEXT PRIMARY KEY,
    publication_id TEXT NOT NULL REFERENCES publications(publication_id),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_report_entries (
    report_date TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    detail_version_id TEXT NOT NULL,
    header_version_id TEXT NOT NULL,
    qc_run_id TEXT,
    qc_status TEXT NOT NULL,
    qc_fingerprint TEXT,
    declared_total INTEGER NOT NULL,
    observed_total INTEGER,
    published INTEGER NOT NULL DEFAULT 0,
    generated_at TEXT NOT NULL,
    PRIMARY KEY (report_date, batch_id, version_no)
);

CREATE TABLE IF NOT EXISTS workflow_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    batch_id TEXT,
    event_type TEXT NOT NULL,
    detail_version_id TEXT,
    qc_run_id TEXT,
    publication_id TEXT,
    payload TEXT
);

CREATE INDEX IF NOT EXISTS idx_detail_rows_version
    ON detail_rows(detail_version_id);
CREATE INDEX IF NOT EXISTS idx_qc_runs_batch
    ON qc_runs(batch_id);
CREATE INDEX IF NOT EXISTS idx_qc_results_version
    ON qc_results(detail_version_id);
CREATE INDEX IF NOT EXISTS idx_publications_batch
    ON publications(batch_id);
CREATE INDEX IF NOT EXISTS idx_events_batch_type
    ON workflow_events(batch_id, event_type);
"""


@dataclass(frozen=True)
class DetailLineInput:
    """One archived detail row. ``visible=False`` rows are retained for audit
    but excluded from the canonical detail set that QC reads and publication
    exposes."""

    line_no: int
    amount: int
    visible: bool = True
    row_ref: Optional[str] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def compute_fingerprint(batch_id: str, lines: list[DetailLineInput]) -> str:
    """Canonical content fingerprint of the visible, line-ordered detail set."""
    visible = sorted(
        (line for line in lines if line.visible), key=lambda line: line.line_no
    )
    body = "\n".join(
        f"{line.line_no}|{line.amount}|{line.row_ref or ''}" for line in visible
    )
    digest = hashlib.sha256(
        f"batch-detail-set/v1\n{batch_id}\n{body}".encode("utf-8")
    ).hexdigest()
    return digest


def _row_to_dict(row: Optional[aiosqlite.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


class BatchWorkflowStore:
    """Async persistence facade for the versioned batch workflow."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    @classmethod
    async def connect(cls, db_path: str) -> "BatchWorkflowStore":
        db = await aiosqlite.connect(db_path, isolation_level=None)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        store = cls(db)
        await store.initialize()
        return store

    async def close(self) -> None:
        await self.db.close()

    @asynccontextmanager
    async def transaction(self, *, immediate: bool = False) -> AsyncIterator[None]:
        await self.db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield
            await self.db.execute("COMMIT")
        except BaseException:
            await self.db.execute("ROLLBACK")
            raise

    async def initialize(self) -> None:
        await self.db.executescript(SCHEMA)

    async def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[dict]:
        cursor = await self.db.execute(sql, params)
        return _row_to_dict(await cursor.fetchone())

    async def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict]:
        cursor = await self.db.execute(sql, params)
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def _record_event(
        self,
        event_type: str,
        *,
        batch_id: Optional[str] = None,
        detail_version_id: Optional[str] = None,
        qc_run_id: Optional[str] = None,
        publication_id: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> int:
        cursor = await self.db.execute(
            """
            INSERT INTO workflow_events (
                occurred_at, batch_id, event_type, detail_version_id,
                qc_run_id, publication_id, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                batch_id,
                event_type,
                detail_version_id,
                qc_run_id,
                publication_id,
                json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            ),
        )
        return int(cursor.lastrowid)

    # ------------------------------------------------------------------
    # Reception / archiving: details and header are persisted as a version
    # ------------------------------------------------------------------

    async def record_receipt(
        self,
        batch_id: str,
        lines: list[DetailLineInput],
        declared_total: int,
        *,
        kind: Optional[str] = None,
        header_ref: Optional[str] = None,
        note: Optional[str] = None,
        received_at: Optional[str] = None,
    ) -> dict[str, Any]:
        if not lines:
            raise BatchWorkflowError("归档明细不能为空")
        line_numbers = [line.line_no for line in lines]
        if len(set(line_numbers)) != len(line_numbers):
            raise BatchWorkflowError("明细行号不能重复")
        if any(not isinstance(line.amount, int) or isinstance(line.amount, bool)
               for line in lines):
            raise BatchWorkflowError("明细金额必须是整数")

        visible_lines = [line for line in lines if line.visible]
        if not visible_lines:
            raise BatchWorkflowError("至少需要一条可见明细")

        fingerprint = compute_fingerprint(batch_id, lines)
        total_amount = sum(line.amount for line in visible_lines)
        timestamp = received_at or utc_now_iso()

        async with self.transaction(immediate=True):
            next_row = await self._fetchone(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no "
                "FROM batch_header_versions WHERE batch_id = ?",
                (batch_id,),
            )
            version_no = int(next_row["next_no"])
            resolved_kind = kind or ("initial" if version_no == 1 else "correction")
            if resolved_kind not in ("initial", "correction"):
                raise BatchWorkflowError(f"未知接收类型: {resolved_kind}")

            receipt_id = f"R-{batch_id}-{version_no}"
            header_version_id = f"{batch_id}-H{version_no}"
            detail_version_id = f"{batch_id}-D{version_no}"

            await self.db.execute(
                """
                INSERT INTO receipts (
                    receipt_id, batch_id, kind, header_version_id,
                    detail_version_id, received_at, note
                ) VALUES (?, ?, ?, NULL, NULL, ?, ?)
                """,
                (receipt_id, batch_id, resolved_kind, timestamp, note),
            )
            await self.db.execute(
                """
                INSERT INTO batch_header_versions (
                    header_version_id, batch_id, version_no, declared_total,
                    header_ref, received_at, receipt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    header_version_id,
                    batch_id,
                    version_no,
                    declared_total,
                    header_ref,
                    timestamp,
                    receipt_id,
                ),
            )
            await self.db.execute(
                """
                INSERT INTO detail_versions (
                    detail_version_id, batch_id, version_no, fingerprint,
                    row_count, total_amount, created_at, receipt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    detail_version_id,
                    batch_id,
                    version_no,
                    fingerprint,
                    len(visible_lines),
                    total_amount,
                    timestamp,
                    receipt_id,
                ),
            )
            await self.db.executemany(
                """
                INSERT INTO detail_rows (
                    detail_version_id, line_no, amount, visible, row_ref
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        detail_version_id,
                        line.line_no,
                        line.amount,
                        1 if line.visible else 0,
                        line.row_ref,
                    )
                    for line in sorted(lines, key=lambda item: item.line_no)
                ],
            )
            await self.db.execute(
                "UPDATE receipts SET header_version_id = ?, detail_version_id = ? "
                "WHERE receipt_id = ?",
                (header_version_id, detail_version_id, receipt_id),
            )
            await self._record_event(
                "receipt_recorded",
                batch_id=batch_id,
                detail_version_id=detail_version_id,
                payload={
                    "receipt_id": receipt_id,
                    "kind": resolved_kind,
                    "version_no": version_no,
                    "header_version_id": header_version_id,
                    "declared_total": declared_total,
                    "detail_total": total_amount,
                    "fingerprint": fingerprint,
                    "visible_line_numbers": [
                        line.line_no for line in sorted(visible_lines,
                                                          key=lambda item: item.line_no)
                    ],
                },
            )

        return {
            "receipt_id": receipt_id,
            "batch_id": batch_id,
            "kind": resolved_kind,
            "version_no": version_no,
            "header_version_id": header_version_id,
            "detail_version_id": detail_version_id,
            "fingerprint": fingerprint,
            "declared_total": declared_total,
            "detail_total": total_amount,
            "received_at": timestamp,
        }

    async def get_detail_version(self, detail_version_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM detail_versions WHERE detail_version_id = ?",
            (detail_version_id,),
        )

    async def get_header_version(self, header_version_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM batch_header_versions WHERE header_version_id = ?",
            (header_version_id,),
        )

    async def get_receipt(self, receipt_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
        )

    async def visible_lines(self, detail_version_id: str) -> list[dict]:
        return await self._fetchall(
            """
            SELECT line_no, amount, row_ref
            FROM detail_rows
            WHERE detail_version_id = ? AND visible = 1
            ORDER BY line_no
            """,
            (detail_version_id,),
        )

    async def all_lines(self, detail_version_id: str) -> list[dict]:
        return await self._fetchall(
            """
            SELECT line_no, amount, visible, row_ref
            FROM detail_rows
            WHERE detail_version_id = ?
            ORDER BY line_no
            """,
            (detail_version_id,),
        )

    async def _resolve_detail_version(
        self,
        batch_id: str,
        *,
        version_no: Optional[int] = None,
        detail_version_id: Optional[str] = None,
    ) -> dict:
        if detail_version_id is not None:
            detail = await self.get_detail_version(detail_version_id)
            if detail is None or detail["batch_id"] != batch_id:
                raise NotFoundError(
                    f"批次 {batch_id} 找不到明细版本 {detail_version_id}"
                )
            return detail
        if version_no is not None:
            detail = await self._fetchone(
                "SELECT * FROM detail_versions WHERE batch_id = ? AND version_no = ?",
                (batch_id, version_no),
            )
        else:
            detail = await self._fetchone(
                "SELECT * FROM detail_versions WHERE batch_id = ? "
                "ORDER BY version_no DESC LIMIT 1",
                (batch_id,),
            )
        if detail is None:
            raise NotFoundError(f"批次 {batch_id} 尚未归档任何明细版本")
        return detail

    async def _header_for_detail(self, detail: dict) -> dict:
        receipt = await self.get_receipt(detail["receipt_id"])
        if receipt is None or not receipt["header_version_id"]:
            raise BatchWorkflowError(
                f"明细版本 {detail['detail_version_id']} 缺少对应批头接收记录"
            )
        header = await self.get_header_version(receipt["header_version_id"])
        if header is None:
            raise NotFoundError(
                f"批头版本 {receipt['header_version_id']} 不存在"
            )
        return header

    # ------------------------------------------------------------------
    # Quality check: dispatch binds the run to the real detail-set version
    # ------------------------------------------------------------------

    async def dispatch_qc(
        self,
        batch_id: str,
        *,
        version_no: Optional[int] = None,
        detail_version_id: Optional[str] = None,
    ) -> dict[str, Any]:
        detail = await self._resolve_detail_version(
            batch_id, version_no=version_no, detail_version_id=detail_version_id
        )
        header = await self._header_for_detail(detail)
        qc_run_id = f"QC-{batch_id}-V{detail['version_no']}"

        existing = await self._fetchone(
            "SELECT * FROM qc_runs WHERE qc_run_id = ?", (qc_run_id,)
        )
        if existing is not None:
            return existing

        timestamp = utc_now_iso()
        async with self.transaction(immediate=True):
            await self.db.execute(
                """
                INSERT INTO qc_runs (
                    qc_run_id, batch_id, version_no, detail_version_id,
                    header_version_id, input_fingerprint, input_total,
                    declared_total, status, dispatched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    qc_run_id,
                    batch_id,
                    detail["version_no"],
                    detail["detail_version_id"],
                    header["header_version_id"],
                    detail["fingerprint"],
                    detail["total_amount"],
                    header["declared_total"],
                    timestamp,
                ),
            )
            await self._record_event(
                "qc_dispatched",
                batch_id=batch_id,
                detail_version_id=detail["detail_version_id"],
                qc_run_id=qc_run_id,
                payload={
                    "status": "pending",
                    "detail_version_id": detail["detail_version_id"],
                    "header_version_id": header["header_version_id"],
                    "input_fingerprint": detail["fingerprint"],
                    "input_total": detail["total_amount"],
                    "declared_total": header["declared_total"],
                },
            )
        return await self.get_qc_run(qc_run_id)

    async def get_qc_run(self, qc_run_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM qc_runs WHERE qc_run_id = ?", (qc_run_id,)
        )

    async def get_qc_result(self, qc_result_id: str) -> Optional[dict]:
        return await self._fetchone(
            "SELECT * FROM qc_results WHERE qc_result_id = ?", (qc_result_id,)
        )

    async def read_qc_input(self, qc_run_id: str) -> dict[str, Any]:
        """The QC worker reads the bound detail set and records what it saw.

        The recomputed fingerprint and total are persisted on the run so the
        later result can be traced to the exact rows actually read.
        """
        run = await self.get_qc_run(qc_run_id)
        if run is None:
            raise NotFoundError(f"质检任务 {qc_run_id} 不存在")

        async with self.transaction():
            detail = await self.get_detail_version(run["detail_version_id"])
            header = await self.get_header_version(run["header_version_id"])
            if detail is None or header is None:
                raise NotFoundError(f"质检任务 {qc_run_id} 绑定的版本已缺失")

            rows = await self.visible_lines(detail["detail_version_id"])
            lines = [
                DetailLineInput(
                    line_no=row["line_no"],
                    amount=row["amount"],
                    row_ref=row["row_ref"],
                )
                for row in rows
            ]
            read_fingerprint = compute_fingerprint(run["batch_id"], lines)
            observed_total = sum(row["amount"] for row in rows)
            fingerprint_matches = (
                read_fingerprint == run["input_fingerprint"] == detail["fingerprint"]
            )
            fingerprint_match = int(fingerprint_matches)
            total_match = int(observed_total == header["declared_total"])
            started_at = run["started_at"] or utc_now_iso()

            await self.db.execute(
                """
                UPDATE qc_runs SET
                    status = 'running',
                    read_fingerprint = ?,
                    observed_total = ?,
                    fingerprint_match = ?,
                    total_match = ?,
                    started_at = ?
                WHERE qc_run_id = ?
                """,
                (
                    read_fingerprint,
                    observed_total,
                    fingerprint_match,
                    total_match,
                    started_at,
                    qc_run_id,
                ),
            )
            await self._record_event(
                "qc_input_read",
                batch_id=run["batch_id"],
                detail_version_id=run["detail_version_id"],
                qc_run_id=qc_run_id,
                payload={
                    "status": "running",
                    "read_fingerprint": read_fingerprint,
                    "observed_total": observed_total,
                    "declared_total": header["declared_total"],
                    "fingerprint_match": bool(fingerprint_match),
                    "total_match": bool(total_match),
                    "lines": [row["amount"] for row in rows],
                },
            )

        updated = await self.get_qc_run(qc_run_id)
        assert updated is not None
        return updated

    async def deliver_qc_result(
        self, qc_run_id: str, *, reason: Optional[str] = None
    ) -> dict[str, Any]:
        """Deliver the QC verdict. The verdict is derived from the recorded
        read snapshot: fingerprint of the read set must match the dispatched
        version and the observed total must equal the batch-header total."""
        run = await self.get_qc_run(qc_run_id)
        if run is None:
            raise NotFoundError(f"质检任务 {qc_run_id} 不存在")
        if run["read_fingerprint"] is None or run["observed_total"] is None:
            raise BatchWorkflowError(
                f"质检任务 {qc_run_id} 尚未真实读取明细集合，不能交付结果"
            )

        qc_result_id = f"QR-{qc_run_id}"
        existing_result = await self.get_qc_result(qc_result_id)
        if existing_result is not None:
            return existing_result

        passed = all(
            [
                run["fingerprint_match"] == 1,
                run["total_match"] == 1,
                run["read_fingerprint"] == run["input_fingerprint"],
                run["observed_total"] == run["declared_total"],
            ]
        )
        verdict = "pass" if passed else "fail"
        if reason is None:
            if passed:
                reason = (
                    f"明细合计 {run['observed_total']} 与批头总量 "
                    f"{run['declared_total']} 对平，指纹一致"
                )
            else:
                reason = (
                    f"质检未通过：observed={run['observed_total']}, "
                    f"declared={run['declared_total']}, "
                    f"fingerprint_match={run['fingerprint_match']}, "
                    f"total_match={run['total_match']}"
                )
        finished_at = utc_now_iso()

        async with self.transaction(immediate=True):
            await self.db.execute(
                """
                INSERT INTO qc_results (
                    qc_result_id, qc_run_id, batch_id, detail_version_id,
                    detail_fingerprint, observed_total, declared_total,
                    passed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    qc_result_id,
                    qc_run_id,
                    run["batch_id"],
                    run["detail_version_id"],
                    run["read_fingerprint"],
                    run["observed_total"],
                    run["declared_total"],
                    1 if passed else 0,
                    finished_at,
                ),
            )
            await self.db.execute(
                """
                UPDATE qc_runs SET
                    status = ?, verdict = ?, reason = ?, finished_at = ?
                WHERE qc_run_id = ?
                """,
                ("passed" if passed else "failed", verdict, reason,
                 finished_at, qc_run_id),
            )
            await self._record_event(
                "qc_result_delivered",
                batch_id=run["batch_id"],
                detail_version_id=run["detail_version_id"],
                qc_run_id=qc_run_id,
                payload={
                    "qc_result_id": qc_result_id,
                    "passed": passed,
                    "verdict": verdict,
                    "observed_total": run["observed_total"],
                    "declared_total": run["declared_total"],
                    "detail_fingerprint": run["read_fingerprint"],
                    "reason": reason,
                },
            )

        result = await self.get_qc_result(qc_result_id)
        assert result is not None
        return result

    async def run_qc(self, qc_run_id: str) -> dict[str, Any]:
        await self.read_qc_input(qc_run_id)
        return await self.deliver_qc_result(qc_run_id)

    # ------------------------------------------------------------------
    # Publication / version switching with strict authorization
    # ------------------------------------------------------------------

    async def publish_version(
        self,
        batch_id: str,
        *,
        detail_version_id: Optional[str] = None,
        version_no: Optional[int] = None,
        qc_run_id: Optional[str] = None,
    ) -> dict[str, Any]:
        detail = await self._resolve_detail_version(
            batch_id, version_no=version_no, detail_version_id=detail_version_id
        )
        header = await self._header_for_detail(detail)

        if qc_run_id is None:
            matching = await self._fetchone(
                """
                SELECT qr.qc_run_id AS qc_run_id
                FROM qc_results qr
                JOIN qc_runs qr2 ON qr.qc_run_id = qr2.qc_run_id
                WHERE qr.detail_version_id = ? AND qr.passed = 1
                ORDER BY qr.created_at DESC LIMIT 1
                """,
                (detail["detail_version_id"],),
            )
            if matching is None:
                raise QcNotPassedError(
                    f"批次 {batch_id} 的 {detail['detail_version_id']} 没有对平通过的质检结果"
                )
            qc_run_id = matching["qc_run_id"]

        async with self.transaction(immediate=True):
            run = await self.get_qc_run(qc_run_id)
            if run is None or run["batch_id"] != batch_id:
                raise NotFoundError(f"质检任务 {qc_run_id} 不属于批次 {batch_id}")

            if run["detail_version_id"] != detail["detail_version_id"]:
                raise VersionAuthorizationError(
                    f"质检 {qc_run_id} 真实读取的是 "
                    f"{run['detail_version_id']}（指纹 "
                    f"{str(run['input_fingerprint'])[:16]}…），"
                    f"而请求发布的是 {detail['detail_version_id']}（指纹 "
                    f"{detail['fingerprint'][:16]}…）；"
                    "旧版本质检结果可留查，但不能授权切换到新版本"
                )

            if run["header_version_id"] != header["header_version_id"]:
                raise VersionAuthorizationError(
                    f"质检 {qc_run_id} 核对的批头是 "
                    f"{run['header_version_id']}，与明细版本 "
                    f"{detail['detail_version_id']} 对应的 "
                    f"{header['header_version_id']} 不是同一版"
                )

            result = await self.get_qc_result(f"QR-{qc_run_id}")
            if result is None or not result["passed"]:
                raise QcNotPassedError(
                    f"质检 {qc_run_id} 没有通过结果，不能发布 "
                    f"{detail['detail_version_id']}"
                )

            if result["detail_fingerprint"] != detail["fingerprint"]:
                raise VersionAuthorizationError(
                    f"质检结果 {result['qc_result_id']} 记录的明细指纹与 "
                    f"{detail['detail_version_id']} 不一致，不能授权发布"
                )
            if result["observed_total"] != header["declared_total"]:
                raise QcNotPassedError(
                    f"质检观测合计 {result['observed_total']} 与批头总量 "
                    f"{header['declared_total']} 未对平，不能切换"
                )

            lines = await self.visible_lines(detail["detail_version_id"])
            lines_as_input = [
                DetailLineInput(
                    line_no=row["line_no"], amount=row["amount"],
                    row_ref=row["row_ref"],
                )
                for row in lines
            ]
            read_fingerprint = compute_fingerprint(batch_id, lines_as_input)
            read_total = sum(row["amount"] for row in lines)
            if read_fingerprint != detail["fingerprint"] or read_total != detail[
                "total_amount"
            ]:
                raise BatchWorkflowError(
                    "发布读取的明细集合与版本记录不一致，已中止发布"
                )

            existing_pub = await self._fetchone(
                "SELECT * FROM publications WHERE batch_id = ? "
                "AND detail_version_id = ?",
                (batch_id, detail["detail_version_id"]),
            )
            if existing_pub is not None:
                if existing_pub["qc_run_id"] != qc_run_id:
                    raise VersionAuthorizationError(
                        f"{detail['detail_version_id']} 已由 "
                        f"{existing_pub['qc_run_id']} 授权发布，不能更换授权"
                    )
                await self._upsert_current(existing_pub["publication_id"])
                await self._record_event(
                    "publication_reused",
                    batch_id=batch_id,
                    detail_version_id=detail["detail_version_id"],
                    qc_run_id=qc_run_id,
                    publication_id=existing_pub["publication_id"],
                )
                return existing_pub

            publication_id = f"P-{batch_id}-V{detail['version_no']}"
            published_at = utc_now_iso()
            await self.db.execute(
                """
                INSERT INTO publications (
                    publication_id, batch_id, version_no, header_version_id,
                    detail_version_id, qc_run_id, qc_result_id, fingerprint,
                    published_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                (
                    publication_id,
                    batch_id,
                    detail["version_no"],
                    header["header_version_id"],
                    detail["detail_version_id"],
                    qc_run_id,
                    result["qc_result_id"],
                    detail["fingerprint"],
                    published_at,
                ),
            )
            await self.db.execute(
                "UPDATE publications SET status = 'superseded' "
                "WHERE batch_id = ? AND status = 'active' "
                "AND publication_id != ?",
                (batch_id, publication_id),
            )
            await self._upsert_current(publication_id)
            await self._record_event(
                "version_published",
                batch_id=batch_id,
                detail_version_id=detail["detail_version_id"],
                qc_run_id=qc_run_id,
                publication_id=publication_id,
                payload={
                    "version_no": detail["version_no"],
                    "header_version_id": header["header_version_id"],
                    "fingerprint": detail["fingerprint"],
                    "declared_total": header["declared_total"],
                    "visible_amounts": [row["amount"] for row in lines],
                },
            )

        publication = await self._fetchone(
            "SELECT * FROM publications WHERE publication_id = ?",
            (publication_id,),
        )
        assert publication is not None
        return publication

    async def _upsert_current(self, publication_id: str) -> None:
        publication = await self._fetchone(
            "SELECT batch_id FROM publications WHERE publication_id = ?",
            (publication_id,),
        )
        assert publication is not None
        await self.db.execute(
            """
            INSERT INTO batch_current (batch_id, publication_id, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                publication_id = excluded.publication_id,
                updated_at = excluded.updated_at
            """,
            (publication["batch_id"], publication_id, utc_now_iso()),
        )

    async def read_published(self, batch_id: str) -> dict[str, Any]:
        """Read the active publication as one coherent same-version snapshot:
        the batch header and the visible detail rows always come from the
        exact version the publication points at."""
        async with self.transaction():
            current = await self._fetchone(
                "SELECT * FROM batch_current WHERE batch_id = ?", (batch_id,)
            )
            if current is None:
                raise NotFoundError(f"批次 {batch_id} 尚无已发布版本")
            publication = await self._fetchone(
                "SELECT * FROM publications WHERE publication_id = ?",
                (current["publication_id"],),
            )
            if publication is None:
                raise NotFoundError(
                    f"批次 {batch_id} 的当前发布记录 "
                    f"{current['publication_id']} 不存在"
                )
            header = await self.get_header_version(
                publication["header_version_id"]
            )
            detail = await self.get_detail_version(
                publication["detail_version_id"]
            )
            lines = await self.visible_lines(publication["detail_version_id"])
            qc_run = await self.get_qc_run(publication["qc_run_id"])
            qc_result = await self.get_qc_result(publication["qc_result_id"])

        return {
            "batch_id": batch_id,
            "publication": publication,
            "batch_header": header,
            "detail_version": detail,
            "visible_lines": lines,
            "qc_run": qc_run,
            "qc_result": qc_result,
        }

    # ------------------------------------------------------------------
    # History, audit trail and daily report
    # ------------------------------------------------------------------

    async def history_for_batch(self, batch_id: str) -> list[dict[str, Any]]:
        details = await self._fetchall(
            "SELECT * FROM detail_versions WHERE batch_id = ? ORDER BY version_no",
            (batch_id,),
        )
        history: list[dict[str, Any]] = []
        for detail in details:
            header = await self._header_for_detail(detail)
            receipt = await self.get_receipt(detail["receipt_id"])
            rows = await self.all_lines(detail["detail_version_id"])
            qc_runs = await self._fetchall(
                "SELECT * FROM qc_runs WHERE detail_version_id = ? "
                "ORDER BY dispatched_at",
                (detail["detail_version_id"],),
            )
            for run in qc_runs:
                run["result"] = await self.get_qc_result(f"QR-{run['qc_run_id']}")
            publication = await self._fetchone(
                "SELECT * FROM publications WHERE detail_version_id = ?",
                (detail["detail_version_id"],),
            )
            history.append(
                {
                    "batch_id": batch_id,
                    "version_no": detail["version_no"],
                    "receipt": receipt,
                    "batch_header": header,
                    "detail_version": detail,
                    "all_lines": rows,
                    "visible_lines": [row for row in rows if row["visible"] == 1],
                    "qc_runs": qc_runs,
                    "publication": publication,
                }
            )
        return history

    async def list_events(
        self,
        *,
        batch_id: Optional[str] = None,
        event_type: Optional[str] = None,
        detail_version_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM workflow_events WHERE 1 = 1"
        params: list[Any] = []
        if batch_id is not None:
            sql += " AND batch_id = ?"
            params.append(batch_id)
        if event_type is not None:
            sql += " AND event_type = ?"
            params.append(event_type)
        if detail_version_id is not None:
            sql += " AND detail_version_id = ?"
            params.append(detail_version_id)
        sql += " ORDER BY event_id"
        events = await self._fetchall(sql, tuple(params))
        for event in events:
            event["payload_data"] = json.loads(event.pop("payload") or "{}")
        return events

    async def midway_pending_trail(self, batch_id: str) -> list[dict[str, Any]]:
        """Return the durable audit records of QC dispatches that were once in
        the ``pending`` (待核) state. The append-only event stream keeps these
        queryable even after the same run later completes and publishes."""
        events = await self.list_events(
            batch_id=batch_id, event_type="qc_dispatched"
        )
        return [
            event
            for event in events
            if event["payload_data"].get("status") == "pending"
        ]

    async def build_daily_report(
        self, report_date: str, *, persist: bool = True
    ) -> list[dict[str, Any]]:
        details = await self._fetchall(
            "SELECT * FROM detail_versions ORDER BY batch_id, version_no"
        )
        rows: list[dict[str, Any]] = []
        generated_at = utc_now_iso()

        async with self.transaction(immediate=persist):
            for detail in details:
                header = await self._header_for_detail(detail)
                passing = await self._fetchone(
                    """
                    SELECT qr.* FROM qc_results qr
                    WHERE qr.detail_version_id = ? AND qr.passed = 1
                    ORDER BY qr.created_at DESC LIMIT 1
                    """,
                    (detail["detail_version_id"],),
                )
                latest_run = await self._fetchone(
                    """
                    SELECT * FROM qc_runs WHERE detail_version_id = ?
                    ORDER BY version_no DESC, dispatched_at DESC LIMIT 1
                    """,
                    (detail["detail_version_id"],),
                )
                publication = await self._fetchone(
                    "SELECT * FROM publications WHERE detail_version_id = ? "
                    "AND status = 'active'",
                    (detail["detail_version_id"],),
                )

                if passing is not None and passing["detail_fingerprint"] == detail[
                    "fingerprint"
                ]:
                    qc_status = "passed"
                    qc_run_id = passing["qc_run_id"]
                    qc_fingerprint = passing["detail_fingerprint"]
                    observed_total = passing["observed_total"]
                elif latest_run is not None and latest_run["status"] == "failed":
                    qc_status = "failed"
                    qc_run_id = latest_run["qc_run_id"]
                    qc_fingerprint = latest_run["read_fingerprint"]
                    observed_total = latest_run["observed_total"]
                elif latest_run is not None and latest_run["status"] in (
                    "pending",
                    "running",
                ):
                    qc_status = "pending"
                    qc_run_id = latest_run["qc_run_id"]
                    qc_fingerprint = latest_run["input_fingerprint"]
                    observed_total = latest_run["observed_total"]
                else:
                    qc_status = "none"
                    qc_run_id = None
                    qc_fingerprint = None
                    observed_total = None

                row = {
                    "report_date": report_date,
                    "batch_id": detail["batch_id"],
                    "version_no": detail["version_no"],
                    "detail_version_id": detail["detail_version_id"],
                    "header_version_id": header["header_version_id"],
                    "qc_run_id": qc_run_id,
                    "qc_status": qc_status,
                    "qc_fingerprint": qc_fingerprint,
                    "declared_total": header["declared_total"],
                    "observed_total": observed_total,
                    "published": 1 if publication is not None else 0,
                }
                rows.append(row)

                if persist:
                    await self.db.execute(
                        """
                        INSERT INTO daily_report_entries (
                            report_date, batch_id, version_no,
                            detail_version_id, header_version_id, qc_run_id,
                            qc_status, qc_fingerprint, declared_total,
                            observed_total, published, generated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(report_date, batch_id, version_no)
                        DO UPDATE SET
                            detail_version_id = excluded.detail_version_id,
                            header_version_id = excluded.header_version_id,
                            qc_run_id = excluded.qc_run_id,
                            qc_status = excluded.qc_status,
                            qc_fingerprint = excluded.qc_fingerprint,
                            declared_total = excluded.declared_total,
                            observed_total = excluded.observed_total,
                            published = excluded.published,
                            generated_at = excluded.generated_at
                        """,
                        (
                            row["report_date"],
                            row["batch_id"],
                            row["version_no"],
                            row["detail_version_id"],
                            row["header_version_id"],
                            row["qc_run_id"],
                            row["qc_status"],
                            row["qc_fingerprint"],
                            row["declared_total"],
                            row["observed_total"],
                            row["published"],
                            generated_at,
                        ),
                    )

        return rows

    async def verification_snapshot(self, report_date: str) -> dict[str, Any]:
        """Plain JSON-safe snapshot used by the post-restart double read."""
        batches: dict[str, Any] = {}
        batch_ids = [
            row["batch_id"]
            for row in await self._fetchall(
                "SELECT DISTINCT batch_id FROM receipts ORDER BY batch_id"
            )
        ]
        for batch_id in batch_ids:
            current = await self._fetchone(
                "SELECT * FROM batch_current WHERE batch_id = ?", (batch_id,)
            )
            published = None
            if current is not None:
                published = await self.read_published(batch_id)
            batches[batch_id] = {
                "current_publication_id": (
                    current["publication_id"] if current else None
                ),
                "published": published,
                "history": await self.history_for_batch(batch_id),
                "midway_pending_trail": await self.midway_pending_trail(batch_id),
                "events": await self.list_events(batch_id=batch_id),
            }
        return {
            "report_date": report_date,
            "report": await self.build_daily_report(report_date, persist=False),
            "batches": batches,
        }


@asynccontextmanager
async def open_store(db_path: str) -> AsyncIterator[BatchWorkflowStore]:
    store = await BatchWorkflowStore.connect(db_path)
    try:
        yield store
    finally:
        await store.close()


def report_text(rows: list[dict[str, Any]]) -> str:
    lines = ["日报（按明细版本标注质检状态，旧版通过不会记到新版本）"]
    for row in rows:
        state = {
            "passed": "通过",
            "failed": "不通过",
            "pending": "待核",
            "none": "未质检",
        }[row["qc_status"]]
        published = "已发布" if row["published"] else "未发布"
        observed = (
            str(row["observed_total"])
            if row["observed_total"] is not None
            else "-"
        )
        lines.append(
            f"  {row['batch_id']} v{row['version_no']} "
            f"({row['detail_version_id']}): 质检={state} "
            f"[{row['qc_run_id'] or '-'}] 观测合计={observed} "
            f"批头总量={row['declared_total']} {published}"
        )
    return "\n".join(lines)
