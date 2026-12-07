"""站点事实库的行为锁定测试。

覆盖题面要求的关键不变量：

* 维度归属统一入口 ``resolve_dimension`` 的站点 + 半开时段语义；
* 收拢前后（两份内联重复查询 vs 统一入口）结果逐项一致；
* 日常回单给出事实 ID、实际归属与待补标记；
* 首报冻结快照在同段维度更正后仍读原对象，当前视图取新证据；
* 重复重算幂等、不新增归属行；
* 只影响下一个半开区间的修订不回写既有事实归属；
* 端到端情景脚本与对照短例可直接运行并通过。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from sqlite_utils import Database

from site_facts import (
    add_dimension,
    attribution_count,
    attribution_rows,
    init_schema,
    resolve_dimension,
)
from site_facts.scenario import main as scenario_main
from site_facts.scenario import run_scenario
from site_facts.workflows import (
    get_report_book,
    ingest_event,
    issue_report,
    recompute_all,
    recompute_site,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-12-08"
SITE = "S01"


@pytest.fixture
def db():
    database = Database(":memory:")
    init_schema(database)
    return database


def _seed_three_buckets(database: Database, site: str = SITE) -> None:
    add_dimension(
        database, "d-morning", site, "甲仓",
        f"{DAY}T09:00:00", f"{DAY}T10:00:00", rev=1,
    )
    add_dimension(
        database, "d-mid", site, "乙仓",
        f"{DAY}T10:00:00", f"{DAY}T12:00:00", rev=1,
    )
    add_dimension(
        database, "d-open", site, "丙仓",
        f"{DAY}T12:00:00", None, rev=1,
    )


def test_half_open_interval_boundaries(db):
    _seed_three_buckets(db)

    def dim_id_at(clock: str):
        row = resolve_dimension(db, SITE, f"{DAY}T{clock}")
        return row["dim_id"] if row else None

    # 起点含、终点不含。
    assert dim_id_at("08:59:59") is None          # 早于首段起点
    assert dim_id_at("09:00:00") == "d-morning"   # 首段起点包含
    assert dim_id_at("09:59:59") == "d-morning"
    assert dim_id_at("10:00:00") == "d-mid"       # 前段终点排除，后段起点包含
    assert dim_id_at("11:59:59") == "d-mid"
    assert dim_id_at("12:00:00") == "d-open"      # 中段终点排除，开放段起点包含
    assert dim_id_at("18:00:00") == "d-open"      # NULL 终点 = 向右开放
    assert resolve_dimension(db, SITE, "2026-12-09T00:00:00")["dim_id"] == "d-open"


def test_site_is_part_of_the_match(db):
    add_dimension(db, "d-a", "S-A", "A 仓", f"{DAY}T10:00:00", None)
    add_dimension(db, "d-b", "S-B", "B 仓", f"{DAY}T10:00:00", None)
    assert resolve_dimension(db, "S-A", f"{DAY}T10:00:00")["dim_id"] == "d-a"
    assert resolve_dimension(db, "S-B", f"{DAY}T10:00:00")["dim_id"] == "d-b"
    assert resolve_dimension(db, "S-OTHER", f"{DAY}T10:00:00") is None


def _legacy_daily_query(database: Database, site: str, event_time: str):
    """收拢前副本 A：日常逐行入仓里的内联维度查询。"""
    row = database.execute(
        """
        SELECT dim_id FROM dim_segment
        WHERE site = ?
          AND valid_from <= ?
          AND (valid_to IS NULL OR ? < valid_to)
        ORDER BY rev DESC, rowid DESC LIMIT 1
        """,
        (site, event_time, event_time),
    ).fetchone()
    return row[0] if row else None


def _legacy_site_batch_query(database: Database, site: str):
    """收拢前副本 B：夜间按站点批处理里的另一份内联维度查询。"""
    out = {}
    facts = database.execute(
        "SELECT fact_id, event_time FROM fact WHERE site = ? ORDER BY fact_id",
        (site,),
    ).fetchall()
    for fact_id, event_time in facts:
        row = database.execute(
            """
            SELECT dim_id FROM dim_segment
            WHERE site = ? AND valid_from <= ?
              AND (valid_to IS NULL OR ? < valid_to)
            ORDER BY rev DESC, rowid DESC LIMIT 1
            """,
            (site, event_time, event_time),
        ).fetchone()
        out[fact_id] = row[0] if row else None
    return out


def test_consolidation_matches_duplicated_queries(db):
    _seed_three_buckets(db)
    events = [
        ("f1", f"{DAY}T09:30:00", "d-morning"),
        ("f2", f"{DAY}T10:00:00", "d-mid"),
        ("f3", f"{DAY}T11:59:59", "d-mid"),
        ("f4", f"{DAY}T12:00:00", "d-open"),
        ("f5", f"{DAY}T18:00:00", "d-open"),
    ]
    for fact_id, event_time, _ in events:
        db.table("fact").insert(
            {
                "fact_id": fact_id, "site": SITE, "event_time": event_time,
                "detail": None, "frozen_report_version": None,
                "created_at": event_time,
            }
        )

    batch_before = _legacy_site_batch_query(db, SITE)
    for fact_id, event_time, expected in events:
        before_row = _legacy_daily_query(db, SITE, event_time)
        before_batch = batch_before[fact_id]
        after = resolve_dimension(db, SITE, event_time)
        after_dim = after["dim_id"] if after else None
        # 收拢前两份重复查询、收拢后统一入口、以及半开时段期望，四者一致。
        assert before_row == before_batch == after_dim == expected


def test_daily_receipt_has_fact_id_attribution_and_pending(db):
    t_e1 = f"{DAY}T10:00:00"
    t_e2 = f"{DAY}T10:30:00"
    add_dimension(db, "dim-old", SITE, "旧名仓", t_e1, t_e2, rev=1)

    receipt_e1 = ingest_event(db, "e1", SITE, t_e1)
    assert receipt_e1["fact_id"] == "e1"
    assert receipt_e1["dim_id"] == "dim-old"
    assert receipt_e1["object_name"] == "旧名仓"
    assert receipt_e1["pending"] is False
    assert receipt_e1["status"] == "matched"

    # e2 整点落在旧段半开终点之外，且没有别的段 → 待补。
    receipt_e2 = ingest_event(db, "e2", SITE, t_e2)
    assert receipt_e2["fact_id"] == "e2"
    assert receipt_e2["dim_id"] is None
    assert receipt_e2["object_name"] is None
    assert receipt_e2["pending"] is True
    assert receipt_e2["status"] == "pending"
    assert attribution_count(db) == 2


def test_first_report_frozen_attribution_survives_same_segment_correction(db):
    t_e1 = f"{DAY}T10:00:00"
    t_e2 = f"{DAY}T10:30:00"
    add_dimension(db, "dim-old", SITE, "旧名仓", t_e1, t_e2, rev=1)
    ingest_event(db, "e1", SITE, t_e1)
    r1 = issue_report(db, "R1", "first", issued_at=f"{DAY}T10:10:00")
    assert r1[0]["dim_id"] == "dim-old"
    assert r1[0]["object_name"] == "旧名仓"

    # 半夜补同一生效段的改名修订单（更高 rev 的重叠证据行）。
    add_dimension(
        db, "dim-renamed", SITE, "新名仓", t_e1, t_e2, rev=2,
        source="amendment",
    )
    # 当前视图按新证据归属；冻结的 R1 不变。
    assert resolve_dimension(db, SITE, t_e1)["dim_id"] == "dim-renamed"
    assert get_report_book(db, "R1")[0]["dim_id"] == "dim-old"

    # 同版次重复签发不得覆盖已冻结快照（报表不可变）。
    reissued = issue_report(db, "R1", "first", issued_at=f"{DAY}T23:00:00")
    assert [row["dim_id"] for row in reissued] == ["dim-old"]
    assert len(get_report_book(db, "R1")) == 1


def test_pending_fact_fills_after_backfill_and_recompute_is_idempotent(db):
    t_e2 = f"{DAY}T10:30:00"
    add_dimension(db, "dim-old", SITE, "旧名仓", f"{DAY}T10:00:00", t_e2)
    receipt = ingest_event(db, "e2", SITE, t_e2)
    assert receipt["pending"] is True
    assert attribution_rows(db)[0]["status"] == "pending"

    # 补 10:30 起的维度后，按站点批处理重算补齐；行仍只有一条。
    add_dimension(db, "dim-1030", SITE, "新维度仓", t_e2, f"{DAY}T11:00:00")
    site_receipts = recompute_site(db, SITE)
    assert site_receipts[0]["dim_id"] == "dim-1030"
    assert attribution_count(db) == 1

    signature = [
        (r["fact_id"], r["status"], r["dim_id"]) for r in attribution_rows(db)
    ]
    recompute_all(db)
    recompute_all(db)
    assert attribution_count(db) == 1  # 重复执行不新增归属行
    assert [
        (r["fact_id"], r["status"], r["dim_id"]) for r in attribution_rows(db)
    ] == signature


def test_next_half_open_revision_does_not_touch_existing_facts(db):
    t_e1 = f"{DAY}T10:00:00"
    t_e2 = f"{DAY}T10:30:00"
    add_dimension(db, "dim-fix", SITE, "更正段", t_e1, t_e2, rev=2)
    add_dimension(db, "dim-1030", SITE, "十点半段", t_e2, f"{DAY}T11:00:00")
    ingest_event(db, "e1", SITE, t_e1)
    ingest_event(db, "e2", SITE, t_e2)
    recompute_all(db)

    # 新增只覆盖 [11:00, 12:00) 的区间修订。
    add_dimension(
        db, "dim-next", SITE, "下一区间修订",
        f"{DAY}T11:00:00", f"{DAY}T12:00:00", rev=3,
    )
    recompute_all(db)

    assert resolve_dimension(db, SITE, t_e1)["dim_id"] == "dim-fix"
    assert resolve_dimension(db, SITE, t_e2)["dim_id"] == "dim-1030"
    assert resolve_dimension(db, SITE, f"{DAY}T11:30:00")["dim_id"] == "dim-next"
    assert attribution_count(db) == 2


def test_full_scenario_all_checks_pass():
    database = Database(":memory:")
    result = run_scenario(database)
    assert result.passed, [
        f"{check.group}/{check.name}: expected {check.expected} got {check.actual}"
        for check in result.checks
        if not check.ok
    ]
    assert result.passed_count >= 40
    assert result.receipts["e1"]["dim_id"].endswith("1000-1030")
    assert result.receipts["e2"]["pending"] is True
    assert result.counts["attribution_rows_final"] == 2
    assert result.counts["dimension_rows_final"] == 4
    assert result.counts["report_attribution_rows_final"] == 3
    r1 = {row["fact_id"]: row for row in result.r1_book}
    r2 = {row["fact_id"]: row for row in result.r2_book}
    assert r1["e1"]["dim_id"] == "dim-s01-old-segment-1000-1030"
    assert r2["e1"]["dim_id"] == "dim-s01-renamed-amendment-1000"
    assert r2["e2"]["dim_id"] == "dim-s01-dimension-from-1030"
    database.close()


def test_scenario_cli_runs_and_is_repeatable(tmp_path, capsys):
    db_path = tmp_path / "site_facts_demo.db"
    argv = ["--db", str(db_path)]
    assert scenario_main(argv) == 0
    assert db_path.exists()
    output = capsys.readouterr().out
    assert "全部核验通过" in output
    # 同一入口再次运行（默认重建库）依然成功，证明可重复调用。
    assert scenario_main(argv) == 0
    assert "全部核验通过" in capsys.readouterr().out


def test_compare_consolidation_example_script():
    script = REPO_ROOT / "examples" / "compare_consolidation.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "三方一致" in proc.stdout
    assert "收拢前后归属结果一致" in proc.stdout
