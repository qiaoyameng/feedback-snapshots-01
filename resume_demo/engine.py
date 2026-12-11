"""接续引擎：只追加事件 + 落库台账，保证重开不丢、不重、可追溯。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import aiosqlite

from .schema import init_schema

DEFAULT_DB_PATH = "test.db.resume"


@dataclass(frozen=True)
class Receipt:
    receipt_no: str
    item_id: str
    region: str
    qty: int
    fact_event_seq: int
    run_id: str
    status: str


@dataclass(frozen=True)
class ReportLine:
    item_id: str
    region: str
    qty: int
    fact_event_seq: int
    line_kind: str
    active: bool
    receipt_no: Optional[str]


@dataclass(frozen=True)
class Report:
    run_id: str
    kind: str
    parent_run: Optional[str]
    readable: bool
    note: str
    lines: tuple[ReportLine, ...]
    totals: dict[str, int]


def receipt_no(run_id: str, item_id: str, event_seq: int) -> str:
    return f"RC-{run_id}-{item_id}-E{event_seq}"


async def open_db(path: str | Path = DEFAULT_DB_PATH) -> aiosqlite.Connection:
    db = await aiosqlite.connect(str(path))
    db.row_factory = aiosqlite.Row
    await init_schema(db)
    return db


async def apply_event(
    db: aiosqlite.Connection,
    item_id: str,
    region: str,
    qty: int,
    kind: str,
) -> int:
    """追加一条业务事件并同步当前事实表，返回事件序号。"""
    cursor = await db.execute(
        "INSERT INTO item_events "
        "(item_id, region, qty, event_kind) VALUES (?, ?, ?, ?)",
        (item_id, region, qty, kind),
    )
    event_seq = cursor.lastrowid
    if kind == "UPSERT":
        await db.execute(
            """
            INSERT INTO items (item_id, region, qty, version)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(item_id) DO UPDATE SET
                region = excluded.region,
                qty = excluded.qty,
                version = items.version + 1
            """,
            (item_id, region, qty),
        )
    else:
        await db.execute("DELETE FROM items WHERE item_id = ?", (item_id,))
    await db.commit()
    return event_seq


async def save_watermark(
    db: aiosqlite.Connection, region: str, last_event_seq: int, run_id: str
) -> None:
    await db.execute(
        """
        INSERT INTO region_watermark (region, last_event_seq, updated_run)
        VALUES (?, ?, ?)
        ON CONFLICT(region) DO UPDATE SET
            last_event_seq = excluded.last_event_seq,
            updated_run = excluded.updated_run
        """,
        (region, last_event_seq, run_id),
    )
    await db.commit()


async def get_watermarks(db: aiosqlite.Connection) -> dict[str, int]:
    async with db.execute(
        "SELECT region, last_event_seq FROM region_watermark"
    ) as cursor:
        rows = await cursor.fetchall()
    return {row["region"]: row["last_event_seq"] for row in rows}


async def register_receipt(
    db: aiosqlite.Connection,
    receipt_no_text: str,
    item_id: str,
    region: str,
    qty: int,
    fact_event_seq: int,
    run_id: str,
    status: str = "PENDING",
) -> Receipt:
    await db.execute(
        """
        INSERT OR IGNORE INTO delivery_receipt
            (receipt_no, item_id, region, qty, fact_event_seq, run_id, status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (receipt_no_text, item_id, region, qty, fact_event_seq, run_id, status),
    )
    await db.commit()
    return await get_receipt(db, receipt_no_text)


async def ack_receipt(db: aiosqlite.Connection, receipt_no_text: str) -> None:
    await db.execute(
        """
        UPDATE delivery_receipt
        SET status = 'ACKED', acked_at = datetime('now')
        WHERE receipt_no = ?
        """,
        (receipt_no_text,),
    )
    await db.commit()


async def get_receipt(db: aiosqlite.Connection, receipt_no_text: str) -> Receipt:
    async with db.execute(
        "SELECT * FROM delivery_receipt WHERE receipt_no = ?", (receipt_no_text,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"receipt not found: {receipt_no_text}")
    return Receipt(
        row["receipt_no"],
        row["item_id"],
        row["region"],
        row["qty"],
        row["fact_event_seq"],
        row["run_id"],
        row["status"],
    )


async def list_receipts(db: aiosqlite.Connection) -> tuple[Receipt, ...]:
    async with db.execute(
        "SELECT * FROM delivery_receipt ORDER BY fact_event_seq, receipt_no"
    ) as cursor:
        rows = await cursor.fetchall()
    return tuple(
        Receipt(
            row["receipt_no"],
            row["item_id"],
            row["region"],
            row["qty"],
            row["fact_event_seq"],
            row["run_id"],
            row["status"],
        )
        for row in rows
    )


async def publish_facts(
    db: aiosqlite.Connection,
    run_id: str,
    facts: list[tuple[str, str, int, int]],
) -> Report:
    """登记一轮发布版：报表行、回执台账、已发布事实快照一次落库。

    facts 元素为 (item_id, region, qty, source_event_seq)。
    """
    await db.execute(
        "INSERT INTO report_run (run_id, kind, parent_run, readable, note) "
        "VALUES (?, 'BASE', NULL, 1, 'base scan before outage')",
        (run_id,),
    )
    for item_id, region, qty, event_seq in facts:
        await db.execute(
            """
            INSERT INTO report_line
                (run_id, item_id, region, qty, fact_event_seq,
                 line_kind, active, receipt_no)
            VALUES (?, ?, ?, ?, ?, 'FRESH', 1, ?)
            """,
            (run_id, item_id, region, qty, event_seq,
             receipt_no(run_id, item_id, event_seq)),
        )
        await db.execute(
            """
            INSERT INTO snapshot_facts
                (item_id, region, qty, source_event_seq, published_run, carry_status)
            VALUES (?, ?, ?, ?, ?, 'PUBLISHED')
            """,
            (item_id, region, qty, event_seq, run_id),
        )
        await db.execute(
            """
            INSERT OR IGNORE INTO delivery_receipt
                (receipt_no, item_id, region, qty, fact_event_seq, run_id, status)
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
            """,
            (receipt_no(run_id, item_id, event_seq),
             item_id, region, qty, event_seq, run_id),
        )
    await _refresh_totals(db, run_id)
    await db.commit()
    return await get_report(db, run_id)


async def _refresh_totals(db: aiosqlite.Connection, run_id: str) -> None:
    await db.execute("DELETE FROM region_totals WHERE run_id = ?", (run_id,))
    await db.execute(
        """
        INSERT INTO region_totals (run_id, region, total_qty)
        SELECT run_id, region, SUM(qty)
        FROM report_line
        WHERE run_id = ? AND active = 1
        GROUP BY run_id, region
        """,
        (run_id,),
    )


async def _load_report(db: aiosqlite.Connection, run_id: str) -> Report:
    async with db.execute(
        "SELECT * FROM report_run WHERE run_id = ?", (run_id,)
    ) as cursor:
        run_row = await cursor.fetchone()
    if run_row is None:
        raise KeyError(f"report run not found: {run_id}")
    async with db.execute(
        "SELECT * FROM report_line WHERE run_id = ? ORDER BY fact_event_seq, item_id",
        (run_id,),
    ) as cursor:
        line_rows = await cursor.fetchall()
    async with db.execute(
        "SELECT region, total_qty FROM region_totals WHERE run_id = ?", (run_id,)
    ) as cursor:
        total_rows = await cursor.fetchall()
    return Report(
        run_id=run_row["run_id"],
        kind=run_row["kind"],
        parent_run=run_row["parent_run"],
        readable=bool(run_row["readable"]),
        note=run_row["note"],
        lines=tuple(
            ReportLine(
                row["item_id"],
                row["region"],
                row["qty"],
                row["fact_event_seq"],
                row["line_kind"],
                bool(row["active"]),
                row["receipt_no"],
            )
            for row in line_rows
        ),
        totals={row["region"]: row["total_qty"] for row in total_rows},
    )


async def get_report(db: aiosqlite.Connection, run_id: str) -> Report:
    return await _load_report(db, run_id)


async def list_reports(db: aiosqlite.Connection) -> tuple[Report, ...]:
    async with db.execute(
        "SELECT run_id FROM report_run ORDER BY created_at, run_id"
    ) as cursor:
        rows = await cursor.fetchall()
    reports = []
    for row in rows:
        reports.append(await _load_report(db, row["run_id"]))
    return tuple(reports)


async def get_facts(db: aiosqlite.Connection) -> dict[str, tuple[str, int]]:
    async with db.execute("SELECT * FROM items ORDER BY item_id") as cursor:
        rows = await cursor.fetchall()
    return {row["item_id"]: (row["region"], row["qty"]) for row in rows}


async def get_history(
    db: aiosqlite.Connection, item_id: str
) -> tuple[aiosqlite.Row, ...]:
    """重开查询某一项的全部已发布版本（含历史版 A=4）。"""
    async with db.execute(
        "SELECT * FROM snapshot_facts WHERE item_id = ? ORDER BY source_event_seq",
        (item_id,),
    ) as cursor:
        return tuple(await cursor.fetchall())


async def build_continuity_report(
    db: aiosqlite.Connection,
    parent_run: str,
    new_run: str,
    *,
    readable: bool,
) -> Report:
    """从持久化台账重建接续版。

    同一 new_run 重开直接返回已发布结果，保证幂等。
    """
    try:
        return await _load_report(db, new_run)
    except KeyError:
        pass

    parent = await _load_report(db, parent_run)
    parent_by_item = {line.item_id: line for line in parent.lines}
    parent_event_keys = {
        (line.item_id, line.fact_event_seq) for line in parent.lines
    }

    async with db.execute(
        "SELECT * FROM delivery_receipt"
    ) as cursor:
        receipt_rows = await cursor.fetchall()
    acked_keys = {
        (row["item_id"], row["fact_event_seq"])
        for row in receipt_rows
        if row["status"] == "ACKED"
    }
    receipt_by_key = {
        (row["item_id"], row["fact_event_seq"]): row["receipt_no"]
        for row in receipt_rows
    }

    watermarks = await get_watermarks(db)
    region_max_seq: dict[str, int] = {}
    superseded_items: set[str] = set()

    async with db.execute(
        "SELECT * FROM item_events ORDER BY event_seq"
    ) as cursor:
        events = await cursor.fetchall()

    await db.execute(
        "INSERT INTO report_run (run_id, kind, parent_run, readable, note) "
        "VALUES (?, 'CONTINUATION', ?, ?, ?)",
        (
            new_run,
            parent_run,
            1 if readable else 0,
            "base view reused" if readable else "rebuilt from durable ledger",
        ),
    )

    # 父轮已发布事实一律先沿用落库，复用原回执号；
    # 被更正/撤回的稍后置为失效
    for old_line in parent.lines:
        await db.execute(
            """
            INSERT OR IGNORE INTO report_line
                (run_id, item_id, region, qty, fact_event_seq,
                 line_kind, active, receipt_no)
            VALUES (?, ?, ?, ?, ?, 'CARRIED', ?, ?)
            """,
            (
                new_run,
                old_line.item_id,
                old_line.region,
                old_line.qty,
                old_line.fact_event_seq,
                1 if old_line.active else 0,
                old_line.receipt_no,
            ),
        )

    for event in events:
        item_id = event["item_id"]
        event_seq = event["event_seq"]
        region = event["region"]
        kind = event["event_kind"]
        region_max_seq[region] = max(region_max_seq.get(region, 0), event_seq)
        if event_seq <= watermarks.get(region, 0):
            continue
        key = (item_id, event_seq)
        if key in acked_keys:
            # 下游已按回执号接收（含撤回），
            # 重开不得重复扣减或重复投递
            if kind == "WITHDRAW" and item_id in parent_by_item:
                superseded_items.add(item_id)
            continue
        if key in parent_event_keys:
            # 父轮已登记但未 ACK 的行，沿用其 PENDING 回执即可，
            # 不重复投递
            continue

        if kind == "UPSERT":
            line_kind = "CORRECTION" if item_id in parent_by_item else "FRESH"
            rcpt = receipt_no(new_run, item_id, event_seq)
            if key not in receipt_by_key:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO delivery_receipt
                        (receipt_no, item_id, region, qty, fact_event_seq,
                         run_id, status)
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
                    """,
                    (rcpt, item_id, region, event["qty"], event_seq, new_run),
                )
            await db.execute(
                """
                INSERT OR IGNORE INTO report_line
                    (run_id, item_id, region, qty, fact_event_seq,
                     line_kind, active, receipt_no)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (new_run, item_id, region, event["qty"], event_seq,
                 line_kind, rcpt),
            )
            await db.execute(
                """
                INSERT OR IGNORE INTO snapshot_facts
                    (item_id, region, qty, source_event_seq,
                     published_run, carry_status)
                VALUES (?, ?, ?, ?, ?, 'PUBLISHED')
                """,
                (item_id, region, event["qty"], event_seq, new_run),
            )
            if item_id in parent_by_item:
                old_line = parent_by_item[item_id]
                await db.execute(
                    """
                    UPDATE snapshot_facts
                    SET carry_status = 'SUPERSEDED',
                        superseded_by_event = ?
                    WHERE item_id = ? AND source_event_seq = ?
                    """,
                    (event_seq, item_id, old_line.fact_event_seq),
                )
                superseded_items.add(item_id)
        else:
            # 未被下游接收的撤回才需要补投递；
            # 本场景中撤回已 ACK，不会走到这里
            if key not in receipt_by_key:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO delivery_receipt
                        (receipt_no, item_id, region, qty, fact_event_seq,
                         run_id, status)
                    VALUES (?, ?, ?, 0, ?, ?, 'PENDING')
                    """,
                    (
                        f"RC-{new_run}-{item_id}-W{event_seq}",
                        item_id,
                        region,
                        event_seq,
                        new_run,
                    ),
                )
            if item_id in parent_by_item:
                old_line = parent_by_item[item_id]
                await db.execute(
                    """
                    UPDATE snapshot_facts
                    SET carry_status = 'SUPERSEDED',
                        superseded_by_event = ?
                    WHERE item_id = ? AND source_event_seq = ?
                    """,
                    (event_seq, item_id, old_line.fact_event_seq),
                )
                superseded_items.add(item_id)

    for item_id in superseded_items:
        await db.execute(
            """
            UPDATE report_line
            SET active = 0
            WHERE run_id = ? AND item_id = ? AND line_kind = 'CARRIED'
            """,
            (new_run, item_id),
        )

    for region, last_seq in region_max_seq.items():
        await save_watermark(db, region, last_seq, new_run)
    await _refresh_totals(db, new_run)
    await db.commit()
    return await _load_report(db, new_run)
