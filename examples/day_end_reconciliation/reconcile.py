"""Batch reconciliation across two independently committed WAL databases.

The batch is split into partitions.  Every partition database owns:

* ``batch_manifest`` - how many rows this partition was asked to load
* ``daily_rows`` - the rows that are actually present
* ``partition_successes`` - append-only results for completed attempts

A partition therefore reports from its own rows whether it is ``loaded`` or
``pending``.  A success result may be reused by recovery only when it belongs
to the same batch, matches the manifest, and its row signature still matches
the rows actually present.

There is deliberately no shared transaction: each partition commits in WAL
mode on its own, so an interrupted coordinator must never assume that the other
partition arrived.  The coordinator rebuilds its summary from the durable
per-partition ledgers after every process exit.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlite_utils import Database
from sqlite_utils.db import quote_identifier

DATA_TABLE = "daily_rows"
MANIFEST_TABLE = "batch_manifest"
LEDGER_TABLE = "partition_successes"
VIEW_TABLE = "batch_reconciliation"

COMPLETED = "completed"
EMPTY_SIGNATURE = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True)
class PartitionSpec:
    name: str
    path: pathlib.Path
    rows: int


@dataclass(frozen=True)
class PartitionReport:
    name: str
    expected_rows: int
    actual_rows: int
    status: str
    success_batch_id: str | None
    imported_rows: int
    detail: str
    actual_signature: str = ""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def partition_paths(workdir: pathlib.Path) -> dict[str, pathlib.Path]:
    return {
        "a": workdir / "partition_a.db",
        "b": workdir / "partition_b.db",
    }


def open_partition(path: pathlib.Path) -> Database:
    """Open one partition, keeping its own WAL file and write connection.

    The caller owns the connection and should close it.  Each partition is
    written through its own connection - never by attaching both files to a
    single transaction, which cannot commit two WAL files atomically.
    """
    db = Database(str(path))
    db.enable_wal()
    db.execute("PRAGMA busy_timeout = 5000")
    _create_schema(db)
    return db


def _create_schema(db: Database) -> None:
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS {quote_identifier(MANIFEST_TABLE)} (
            batch_id TEXT NOT NULL,
            part TEXT NOT NULL,
            expected_rows INTEGER NOT NULL,
            row_signature TEXT NOT NULL,
            written_at TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY (batch_id, part)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS {quote_identifier(DATA_TABLE)} (
            row_id INTEGER NOT NULL,
            batch_id TEXT NOT NULL,
            part TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            memo TEXT NOT NULL,
            PRIMARY KEY (batch_id, part, row_id)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS {quote_identifier(LEDGER_TABLE)} (
            batch_id TEXT NOT NULL,
            part TEXT NOT NULL,
            status TEXT NOT NULL,
            imported_rows INTEGER NOT NULL,
            expected_rows INTEGER NOT NULL,
            row_signature TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            detail TEXT NOT NULL,
            PRIMARY KEY (batch_id, part, status)
        )
    """)
    # Recreated on every open so an edited view definition cannot go stale.
    db.execute(f"DROP VIEW IF EXISTS {quote_identifier(VIEW_TABLE)}")
    db.execute(f"""
        CREATE VIEW {quote_identifier(VIEW_TABLE)} AS
        SELECT
            m.batch_id,
            m.part,
            m.expected_rows,
            (
                SELECT COUNT(*)
                FROM {quote_identifier(DATA_TABLE)} AS d
                WHERE d.batch_id = m.batch_id AND d.part = m.part
            ) AS actual_rows,
            m.row_signature AS expected_signature,
            (
                SELECT s.row_signature
                FROM {quote_identifier(LEDGER_TABLE)} AS s
                WHERE s.batch_id = m.batch_id
                  AND s.part = m.part
                  AND s.status = 'completed'
            ) AS success_signature,
            CASE
                WHEN (
                    SELECT COUNT(*)
                    FROM {quote_identifier(DATA_TABLE)} AS d
                    WHERE d.batch_id = m.batch_id AND d.part = m.part
                ) = m.expected_rows
                AND (
                    SELECT s.row_signature
                    FROM {quote_identifier(LEDGER_TABLE)} AS s
                    WHERE s.batch_id = m.batch_id
                      AND s.part = m.part
                      AND s.status = 'completed'
                ) = m.row_signature
                THEN 'loaded'
                ELSE 'pending'
            END AS content_status,
            (
                SELECT s.status
                FROM {quote_identifier(LEDGER_TABLE)} AS s
                WHERE s.batch_id = m.batch_id
                  AND s.part = m.part
                  AND s.status = 'completed'
            ) AS success_status,
            m.written_at,
            m.completed_at
        FROM {quote_identifier(MANIFEST_TABLE)} AS m
    """)


def rows_for_partition(
    batch_id: str, part: str, count: int, start_at: int = 1
) -> list[dict[str, Any]]:
    """Deterministic rows, so the completed view can be compared exactly."""
    return [
        {
            "row_id": row_id,
            "batch_id": batch_id,
            "part": part,
            "amount_cents": 100 * row_id + start_at,
            "memo": f"{part}-{row_id:02d}",
        }
        for row_id in range(start_at, start_at + count)
    ]


def row_signature(rows: Sequence[dict[str, Any]]) -> str:
    """Stable fingerprint of the actual batch rows, independent of row order."""
    canonical = "\n".join(
        json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for row in sorted(
            rows,
            key=lambda row: (
                row.get("row_id"),
                row.get("batch_id"),
                row.get("part"),
            ),
        )
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def stored_signature(db: Database, batch_id: str, part: str) -> str:
    rows = list(
        db[DATA_TABLE].rows_where(
            "batch_id = ? AND part = ?", [batch_id, part], order_by="row_id"
        )
    )
    return row_signature(rows)


def record_manifest(
    db: Database,
    batch_id: str,
    part: str,
    expected_rows: int,
    signature: str | None = None,
) -> None:
    """Declare what this partition must contain for the batch.

    ``signature`` is the fingerprint of the rows the coordinator intends to
    load.  It is written before loading starts, so the partition can later
    prove its actual rows match the batch it was assigned.
    """
    db[MANIFEST_TABLE].upsert(
        {
            "batch_id": batch_id,
            "part": part,
            "expected_rows": expected_rows,
            "row_signature": signature or EMPTY_SIGNATURE,
            "written_at": utc_now(),
            "completed_at": None,
        },
        pk=("batch_id", "part"),
    )


def _record_success(
    db: Database,
    batch_id: str,
    part: str,
    imported_rows: int,
    expected_rows: int,
    signature: str,
    detail: str,
) -> None:
    db[LEDGER_TABLE].insert(
        {
            "batch_id": batch_id,
            "part": part,
            "status": COMPLETED,
            "imported_rows": imported_rows,
            "expected_rows": expected_rows,
            "row_signature": signature,
            "ended_at": utc_now(),
            "detail": detail,
        },
        pk=("batch_id", "part", "status"),
        replace=True,
    )


def _actual_rows(db: Database, batch_id: str, part: str) -> int:
    return db.execute(
        f"""
        SELECT COUNT(*) FROM {quote_identifier(DATA_TABLE)}
        WHERE batch_id = ? AND part = ?
        """,
        [batch_id, part],
    ).fetchone()[0]


def report_partition(db: Database, batch_id: str, part: str) -> PartitionReport:
    """Report from this partition's actual rows, not from a coordinator guess."""
    manifest = db.execute(
        f"""
        SELECT expected_rows, row_signature
        FROM {quote_identifier(MANIFEST_TABLE)}
        WHERE batch_id = ? AND part = ?
        """,
        [batch_id, part],
    ).fetchone()
    expected = int(manifest[0]) if manifest is not None else 0
    expected_signature = str(manifest[1]) if manifest is not None else EMPTY_SIGNATURE
    actual = _actual_rows(db, batch_id, part)
    actual_signature = stored_signature(db, batch_id, part)
    success = db.execute(
        f"""
        SELECT imported_rows, row_signature, detail
        FROM {quote_identifier(LEDGER_TABLE)}
        WHERE batch_id = ? AND part = ? AND status = 'completed'
        """,
        [batch_id, part],
    ).fetchone()
    imported = int(success[0]) if success is not None else 0
    success_signature = str(success[1]) if success is not None else ""
    detail = str(success[2]) if success is not None else "no completed success"

    # "loaded" is a claim about the batch this partition was assigned: the
    # manifest must be present, the row count must match and the actual rows
    # must carry the expected fingerprint.
    signature_matches = (
        expected_signature != EMPTY_SIGNATURE
        and actual_signature == expected_signature
    )
    if (
        manifest is not None
        and actual == expected
        and (signature_matches or expected_signature == EMPTY_SIGNATURE)
    ):
        status = "loaded"
    elif actual > 0:
        status = "partial"
    else:
        status = "pending"

    # Only a same-batch success whose count and row signature still match the
    # manifest and the surviving data may be reused by recovery.
    success_batch_id = None
    if (
        status == "loaded"
        and success is not None
        and imported == expected
        and success_signature == actual_signature
        and success_signature == expected_signature
    ):
        success_batch_id = f"{batch_id}:{part}"

    return PartitionReport(
        name=part,
        expected_rows=expected,
        actual_rows=actual,
        status=status,
        success_batch_id=success_batch_id,
        imported_rows=imported,
        detail=detail,
        actual_signature=actual_signature,
    )


def load_partition(
    db: Database, batch_id: str, part: str, rows: Sequence[dict[str, Any]]
) -> PartitionReport:
    """Replace the batch rows and commit its success in one transaction.

    The data, the manifest completion marker and the success ledger entry
    commit together in this partition's WAL.  If anything fails, none of the
    three is visible.
    """
    expected = len(rows)
    signature = row_signature(rows)
    record_manifest(db, batch_id, part, expected, signature)
    with db.atomic():
        db.execute(
            f"""
            DELETE FROM {quote_identifier(DATA_TABLE)}
            WHERE batch_id = ? AND part = ?
            """,
            [batch_id, part],
        )
        if rows:
            db[DATA_TABLE].insert_all(rows, pk=("batch_id", "part", "row_id"))
        actual = _actual_rows(db, batch_id, part)
        actual_signature = stored_signature(db, batch_id, part)
        if actual != expected:
            raise RuntimeError(
                f"{part}: actual rows {actual} do not match manifest {expected}"
            )
        if actual_signature != signature:
            raise RuntimeError(
                f"{part}: row signature {actual_signature} does not match "
                f"manifest {signature}"
            )
        db.execute(
            f"""
            UPDATE {quote_identifier(MANIFEST_TABLE)}
            SET completed_at = ?
            WHERE batch_id = ? AND part = ?
            """,
            [utc_now(), batch_id, part],
        )
        _record_success(
            db, batch_id, part, actual, expected, actual_signature, "committed in WAL"
        )
    return report_partition(db, batch_id, part)


def run_partitions(
    batch_id: str,
    partitions: Iterable[tuple[PartitionSpec, Database]],
    *,
    abort_after: str | None = None,
) -> None:
    """Load pending partitions, reusing only matching completed successes.

    ``abort_after`` is the controlled interruption point: after that
    partition commits, the function raises ``ProcessInterrupted`` immediately.
    The caller can simulate a hard process exit by invoking this in a child
    process with ``abort_after="a"``.
    """
    for spec, db in partitions:
        report = report_partition(db, batch_id, spec.name)
        if report.success_batch_id is not None:
            continue
        rows = rows_for_partition(batch_id, spec.name, spec.rows)
        load_partition(db, batch_id, spec.name, rows)
        if abort_after == spec.name:
            raise ProcessInterrupted(spec.name)


class ProcessInterrupted(RuntimeError):
    """The controlled interruption point, after one partition committed."""


def reusable_successes(
    batch_id: str, partitions: Iterable[tuple[PartitionSpec, Database]]
) -> dict[str, str]:
    """Success results recovery is allowed to reuse for this exact batch."""
    reusable: dict[str, str] = {}
    for spec, db in partitions:
        report = report_partition(db, batch_id, spec.name)
        if report.success_batch_id is not None:
            reusable[spec.name] = report.success_batch_id
    return reusable


def delivery_summary(
    batch_id: str,
    partitions: Iterable[tuple[PartitionSpec, Database]],
    expected_parts: Sequence[str],
) -> dict[str, Any]:
    """Gate summarized delivery on every expected part of the same batch.

    A partition is counted only when its own report is ``loaded`` and its
    reusable success names this batch.  Missing parts, stale successes and
    partial data all become blockers, so an interrupted run cannot be
    delivered as if the batch were complete.
    """
    reports = [report_partition(db, batch_id, spec.name) for spec, db in partitions]
    by_name = {report.name: report for report in reports}
    blockers: list[str] = []
    for part in expected_parts:
        report = by_name.get(part)
        if report is None:
            blockers.append(f"{part}: partition missing")
        elif report.status != "loaded":
            blockers.append(
                f"{part}: {report.status} ({report.actual_rows}/{report.expected_rows})"
            )
        elif report.success_batch_id is None:
            blockers.append(f"{part}: loaded without a reusable success")
    return {
        "batch_id": batch_id,
        "ready": not blockers,
        "blockers": blockers,
        "parts": [
            {
                "part": report.name,
                "expected_rows": report.expected_rows,
                "actual_rows": report.actual_rows,
                "status": report.status,
                "reusable_success": report.success_batch_id,
            }
            for report in reports
        ],
    }


def write_view(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
