"""Builders for the real SQLite regression worlds.

Seeding uses the synchronous ``sqlite3`` driver inside one transaction so the
100,000-row batch is fast and deterministic.  Every analyzer/read path under
test then goes through the async ``databases`` + ``aiosqlite`` stack against
the same database file.
"""

from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import shutil
import sqlite3
import tempfile
from typing import Any, Optional

from . import schema


@dataclasses.dataclass
class WindowExpected:
    window_id: str
    group_id: str
    row_count: int
    detail_count: int
    non_null_count: int
    null_count: int
    zero_count: int
    amount_total: Optional[int]


@dataclasses.dataclass
class World:
    workdir: pathlib.Path
    db_path: pathlib.Path
    url: str
    receipts_dir: pathlib.Path
    artifacts_dir: pathlib.Path
    batch_receipt_path: pathlib.Path
    batch_specs: list[dict[str, Any]]
    expected: dict[str, WindowExpected]
    owns_workdir: bool

    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db_path.as_posix()}"


def create_world(
    workdir: Optional[str | pathlib.Path] = None, *, with_batch: bool = True
) -> World:
    if workdir is None:
        workdir_path = pathlib.Path(tempfile.mkdtemp(prefix="gsb-settlement-"))
        owns = True
    else:
        workdir_path = pathlib.Path(workdir)
        workdir_path.mkdir(parents=True, exist_ok=True)
        owns = False

    db_path = workdir_path / "acceptance.db"
    receipts_dir = workdir_path / "receipts"
    artifacts_dir = workdir_path / "artifacts"

    if db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            stale = pathlib.Path(str(db_path) + suffix)
            with contextlib.suppress(OSError):
                stale.unlink()
    receipts_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    for stale_receipt in receipts_dir.glob("*.json"):
        with contextlib.suppress(OSError):
            stale_receipt.unlink()
    mutation_dir = receipts_dir.parent / "mutation"
    if mutation_dir.exists():
        shutil.rmtree(mutation_dir, ignore_errors=True)

    seed_connection = sqlite3.connect(db_path)
    try:
        seed_connection.executescript(schema.SCHEMA_SQL)
        seed_connection.executemany(
            "INSERT INTO groups(group_id, window_id, label, scenario) VALUES (?, ?, ?, ?)",
            schema.SMALL_GROUPS,
        )
        seed_connection.executemany(
            "INSERT INTO details(group_id, window_id, amount, signed) VALUES (?, ?, ?, 1)",
            schema.SMALL_DETAILS,
        )
        seed_connection.execute(
            """
            INSERT INTO signoffs(
                batch_id, window_id, group_id, signed_count, amount_total,
                amount_known, has_null_amount, receipt_id, confirmed_at
            ) VALUES (
                :batch_id, :window_id, :group_id, :signed_count, :amount_total,
                :amount_known, :has_null_amount, :receipt_id, :confirmed_at
            )
            """,
            schema.LEGACY_SIGNOFF,
        )
        seed_connection.commit()
    finally:
        seed_connection.close()

    world = World(
        workdir=workdir_path,
        db_path=db_path,
        url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        receipts_dir=receipts_dir,
        artifacts_dir=artifacts_dir,
        batch_receipt_path=receipts_dir / f"batch-{schema.BATCH_ID}.json",
        batch_specs=schema.batch_window_specs(),
        expected={},
        owns_workdir=owns,
    )
    if with_batch:
        seed_batch(world)
    return world


def seed_batch(world: World) -> dict[str, WindowExpected]:
    """Insert the exact 100,000-row segmented batch and compute expectations."""
    connection = sqlite3.connect(world.db_path)
    expected: dict[str, WindowExpected] = {}
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        group_rows = [
            (spec["group_id"], spec["window_id"], f"batch window {spec['window_id']}", "batch_segment")
            for spec in world.batch_specs
        ]
        connection.executemany(
            "INSERT OR IGNORE INTO groups(group_id, window_id, label, scenario) VALUES (?, ?, ?, ?)",
            group_rows,
        )

        for spec in world.batch_specs:
            window_id = str(spec["window_id"])
            group_id = str(spec["group_id"])
            row_count = int(spec["row_count"])
            kind = str(spec["kind"])
            window_index = int(spec["window_index"])

            rows: list[tuple[str, str, Optional[int]]] = []
            total = 0
            non_null = 0
            null_count = 0
            zero_count = 0

            for index in range(row_count):
                if kind == "null_one" and index == row_count - 1:
                    amount: Optional[int] = None
                elif kind == "zero_one":
                    amount = 0
                else:
                    amount = schema.normal_amount(index, window_index)

                rows.append((group_id, window_id, amount))
                if amount is None:
                    null_count += 1
                else:
                    non_null += 1
                    total += amount
                    if amount == 0:
                        zero_count += 1

            connection.executemany(
                "INSERT INTO details(group_id, window_id, amount, signed) VALUES (?, ?, ?, 1)",
                rows,
            )
            expected[window_id] = WindowExpected(
                window_id=window_id,
                group_id=group_id,
                row_count=row_count,
                detail_count=row_count,
                non_null_count=non_null,
                null_count=null_count,
                zero_count=zero_count,
                amount_total=None if non_null == 0 else total,
            )
        connection.commit()
    finally:
        connection.close()

    world.expected = expected
    return expected


def insert_detail_via_sync(
    world: World, group_id: str, window_id: str, amount: Optional[int]
) -> int:
    """Convenience seeding helper used by mutation worlds (sync driver)."""
    connection = sqlite3.connect(world.db_path)
    try:
        cursor = connection.execute(
            "INSERT INTO details(group_id, window_id, amount, signed) VALUES (?, ?, ?, 1)",
            (group_id, window_id, amount),
        )
        connection.commit()
        return int(cursor.lastrowid)
    finally:
        connection.close()
