#!/usr/bin/env python3
"""短例：维度查询“收拢前后”对照（无后续维度更正，仅按站点 + 半开时段找归属）。

背景：收拢前，“日常逐行入仓”和“夜间按站点批处理重算”各自内联了一份
``站点 + 半开时段`` 查询。本短例在同一份小资料上同时跑：

* 收拢前副本 A：日常逐行入仓里的内联查询；
* 收拢前副本 B：夜间按站点批处理里的内联查询；
* 收拢后入口：``site_facts.resolve_dimension``（两份重复查询收拢后的唯一入口）。

三者对每个事件给出的归属必须逐项一致；脚本末尾断言并以退出码反映结果。

运行（仓库根目录）::

    .venv/bin/python examples/compare_consolidation.py
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许直接从 examples/ 目录运行：把仓库根目录放进 sys.path。
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlite_utils import Database  # noqa: E402

from site_facts import add_dimension, init_schema, resolve_dimension  # noqa: E402

DAY = "2026-12-08"
SITE = "S-DEMO"

# 无更正的三段半开维度：[09:00,10:00)、[10:00,12:00)、[12:00, +∞)。
SEGMENTS = [
    ("d-morning", "甲仓（09:00–10:00）", f"{DAY}T09:00:00", f"{DAY}T10:00:00"),
    ("d-mid", "乙仓（10:00–12:00）", f"{DAY}T10:00:00", f"{DAY}T12:00:00"),
    ("d-open", "丙仓（12:00 起开放）", f"{DAY}T12:00:00", None),
]

# 覆盖起点含、终点不含边界的事件时刻。
EVENTS = [
    ("f1", f"{DAY}T09:30:00", "d-morning"),
    ("f2", f"{DAY}T10:00:00", "d-mid"),       # 前段终点 = 本段起点
    ("f3", f"{DAY}T11:59:59", "d-mid"),
    ("f4", f"{DAY}T12:00:00", "d-open"),      # 中段终点不含，开放段起点含
    ("f5", f"{DAY}T18:00:00", "d-open"),
]


# ---------------------------------------------------------------------------
# 收拢前：两份各自维护的重复维度查询（演示用“旧代码”副本）。
# ---------------------------------------------------------------------------

def legacy_daily_row_lookup(db: Database, site: str, event_time: str):
    """副本 A：日常入仓逐行处理时内联的“选当前有效维度”查询。"""
    row = db.execute(
        """
        SELECT dim_id, object_name
        FROM dim_segment
        WHERE site = ?
          AND valid_from <= ?
          AND (valid_to IS NULL OR ? < valid_to)
        ORDER BY rev DESC, rowid DESC
        LIMIT 1
        """,
        (site, event_time, event_time),
    ).fetchone()
    return {"dim_id": row[0], "object_name": row[1]} if row else None


def legacy_site_batch_lookup(db: Database, site: str) -> dict[str, dict]:
    """副本 B：夜间按站点批处理时，该站点批次内使用的另一份内联查询。"""
    result: dict[str, dict] = {}
    facts = db.execute(
        "SELECT fact_id, event_time FROM fact WHERE site = ? "
        "ORDER BY event_time, fact_id",
        (site,),
    ).fetchall()
    for fact_id, event_time in facts:
        row = db.execute(
            # 同一段半开谓词在“按站点批处理”代码里又内联抄了一遍。
            "SELECT dim_id, object_name FROM dim_segment "
            "WHERE site = ? "
            "AND valid_from <= ? "
            "AND (valid_to IS NULL OR ? < valid_to) "
            "ORDER BY rev DESC, rowid DESC LIMIT 1",
            (site, event_time, event_time),
        ).fetchone()
        result[fact_id] = (
            {"dim_id": row[0], "object_name": row[1]} if row else None
        )
    return result


def _cell(value) -> str:
    return "—" if value is None else str(value)


def main() -> int:
    db = Database(":memory:")
    init_schema(db)
    for dim_id, name, start, end in SEGMENTS:
        add_dimension(db, dim_id, SITE, name, start, end, rev=1, source="demo")
    for fact_id, event_time, _expected in EVENTS:
        db.table("fact").insert(
            {
                "fact_id": fact_id,
                "site": SITE,
                "event_time": event_time,
                "detail": "收拢对照短例事件",
                "frozen_report_version": None,
                "created_at": event_time,
            }
        )

    batch_before = legacy_site_batch_lookup(db, SITE)

    headers = ["事实", "事件时刻", "收拢前·逐行副本 A", "收拢前·站点批副本 B",
               "收拢后·统一入口", "期望段", "三方一致"]
    widths = [len(h) for h in headers]
    table_rows = []
    all_consistent = True
    for fact_id, event_time, expected_dim in EVENTS:
        before_row = legacy_daily_row_lookup(db, SITE, event_time)
        before_batch = batch_before[fact_id]
        after = resolve_dimension(db, SITE, event_time)
        after_cell = after["dim_id"] if after else None

        a_dim = before_row["dim_id"] if before_row else None
        b_dim = before_batch["dim_id"] if before_batch else None
        consistent = a_dim == b_dim == after_cell == expected_dim
        all_consistent = all_consistent and consistent

        cells = [
            fact_id,
            event_time[11:],
            _cell(a_dim),
            _cell(b_dim),
            _cell(after_cell),
            expected_dim,
            "一致" if consistent else "不一致",
        ]
        table_rows.append(cells)
        for index, cell in enumerate(cells):
            widths[index] = max(widths[index], len(str(cell)))

    border = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    print("站点 + 半开时段归属：收拢前后短例对照（无维度更正）")
    print(border)
    print("| " + " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)) + " |")
    print(border)
    for row in table_rows:
        print("| " + " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(row)) + " |")
    print(border)

    print("\n对照结论：")
    print("  - 收拢前两份内联查询（逐行入仓 A / 站点批处理 B）结果完全相同；")
    print("  - 收拢后两条工作线统一调用 site_facts.resolve_dimension，结果与收拢前逐项一致；")
    print("  - 半开边界符合预期：10:00 归入 [10:00,12:00)，12:00 归入开放段，11:59:59 仍在中段。")

    if not all_consistent:
        print("\n[FAIL] 收拢前后存在不一致的归属项。")
        return 1
    print("\n[PASS] 短例对照通过：收拢前后归属结果一致，维度查询已收拢为单一入口。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
