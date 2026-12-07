"""端到端情景：日常入仓 → 首报冻结 → 半夜补维度 → 夜核对照 → 幂等重算 → 下一区间修订。

运行本机版本（仓库根目录下）::

    .venv/bin/python -m site_facts.scenario
    .venv/bin/python -m site_facts.scenario --db /tmp/site_facts_demo.db

脚本把题面时间线原样跑一遍，并对每一项要求做断言式核验；全部通过时退出码 0，
否则退出码 1。核验覆盖：日常回单三要素（事实 ID / 实际归属 / 是否待补）、
首报书与当前事实的分别归属、前后两版报表的冻结内容、重复执行不新增归属行、
以及只影响下一个半开区间的修订。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlite_utils import Database

from .dimensions import resolve_dimension
from .store import connect, init_schema
from .workflows import (
    add_dimension,
    attribution_count,
    attribution_rows,
    dimension_count,
    get_report_book,
    ingest_event,
    issue_report,
    night_review,
    recompute_all,
    report_attribution_count,
)

SCENARIO_DATE = "2026-12-08"
SITE = "S01"

T_E1 = f"{SCENARIO_DATE}T10:00:00"          # 事件 e1
T_R1 = f"{SCENARIO_DATE}T10:10:00"          # 首份报表签发
T_E2 = f"{SCENARIO_DATE}T10:30:00"          # 事件 e2（恰为旧段半开终点）
T_1100 = f"{SCENARIO_DATE}T11:00:00"        # 下一个半开区间起点
T_1200 = f"{SCENARIO_DATE}T12:00:00"
T_1130 = f"{SCENARIO_DATE}T11:30:00"         # 下一区间内的探测时刻
T_NIGHT = "2026-12-09T00:20:00"              # 半夜补回修订单与新维度
T_R2 = "2026-12-09T00:40:00"                # 夜间复核版签发
T_RERUN_1 = "2026-12-09T00:45:00"
T_RERUN_2 = "2026-12-09T00:50:00"
T_REVISION = "2026-12-09T01:00:00"

DIM_OLD = "dim-s01-old-segment-1000-1030"
NAME_OLD = "一号仓·旧名"
DIM_FIX = "dim-s01-renamed-amendment-1000"
NAME_NEW = "一号仓·改名后（修订单）"
DIM_1030 = "dim-s01-dimension-from-1030"
NAME_1030 = "二号仓（10:30 起生效）"
DIM_NEXT = "dim-s01-next-interval-revision-1100-1200"
NAME_NEXT = "三号仓·下一区间修订"


@dataclass
class Check:
    group: str
    name: str
    expected: str
    actual: str
    ok: bool


@dataclass
class ScenarioResult:
    checks: list[Check] = field(default_factory=list)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    r1_book: list[dict[str, Any]] = field(default_factory=list)
    r2_book: list[dict[str, Any]] = field(default_factory=list)
    review: list[dict[str, Any]] = field(default_factory=list)
    probe_1130: Optional[dict[str, Any]] = None
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def passed_count(self) -> int:
        return sum(1 for check in self.checks if check.ok)


class CheckBook:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def expect(
        self, group: str, name: str, actual: Any, expected: Any
    ) -> bool:
        ok = actual == expected
        self.checks.append(
            Check(
                group=group,
                name=name,
                expected=_display(expected),
                actual=_display(actual),
                ok=ok,
            )
        )
        return ok


def _display(value: Any) -> str:
    if value is None:
        return "∅（无）"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, dict)):
        return str(value)
    return str(value)


def run_scenario(db: Database) -> ScenarioResult:
    """在给定 sqlite-utils Database 上完整重演题面时间线并收集逐项核验。"""
    init_schema(db)
    book = CheckBook()
    counts: dict[str, int] = {}

    # 阶段 0：白天只有旧名的一段，半开区间 [10:00, 10:30)。
    add_dimension(
        db,
        DIM_OLD,
        SITE,
        NAME_OLD,
        T_E1,
        T_E2,
        rev=1,
        source="initial",
        note="e1 入仓时唯一存在的旧名维度段",
        received_at=f"{SCENARIO_DATE}T08:00:00",
    )

    # 阶段 1：日常入仓逐行收 e1=10:00，即时回单采用旧名段。
    receipt_e1 = ingest_event(
        db,
        "e1",
        SITE,
        T_E1,
        detail="同站事件 e1（10:00）",
        at=f"{SCENARIO_DATE}T10:00:05",
    )
    book.expect("日常回单", "e1 回单事实 ID", receipt_e1["fact_id"], "e1")
    book.expect(
        "日常回单", "e1 实际使用的归属（dim_id）", receipt_e1["dim_id"], DIM_OLD
    )
    book.expect(
        "日常回单", "e1 实际使用的归属（对象名）",
        receipt_e1["object_name"], NAME_OLD,
    )
    book.expect("日常回单", "e1 是否待补", receipt_e1["pending"], False)

    # 阶段 2：首份报表 R1 签发，e1 被冻结进首报书。
    r1_issued = issue_report(
        db, "R1", "first", issued_at=T_R1, title="首份报表（白天·旧名维度）"
    )
    r1_e1 = next(row for row in r1_issued if row["fact_id"] == "e1")
    book.expect("首报 R1", "R1 冻结 e1 的 dim_id", r1_e1["dim_id"], DIM_OLD)
    book.expect("首报 R1", "R1 冻结 e1 的对象名", r1_e1["object_name"], NAME_OLD)
    fact_e1 = next(db.query("SELECT * FROM fact WHERE fact_id = 'e1'"))
    book.expect(
        "事实版次", "e1 当时已冻结的报表版次",
        fact_e1["frozen_report_version"], "R1",
    )
    book.expect("首报 R1", "首报书归属行数", len(r1_issued), 1)
    counts["report_attribution_after_r1"] = report_attribution_count(db)

    # 阶段 3：首报签发后才收 e2=10:30；整点恰为旧段半开终点（不含），故待补。
    receipt_e2 = ingest_event(
        db,
        "e2",
        SITE,
        T_E2,
        detail="同站事件 e2（10:30）",
        at=f"{SCENARIO_DATE}T10:30:05",
    )
    book.expect("日常回单", "e2 回单事实 ID", receipt_e2["fact_id"], "e2")
    book.expect("日常回单", "e2 实际使用的归属", receipt_e2["dim_id"], None)
    book.expect("日常回单", "e2 是否待补", receipt_e2["pending"], True)
    boundary_at_e2 = resolve_dimension(db, SITE, T_E2)
    book.expect(
        "半开时段", "10:30 整点不匹配 [10:00,10:30)（终点不含）",
        boundary_at_e2 is None, True,
    )

    # 阶段 4：半夜补回“实际 10:00 起已改名”的修订单（同一生效段的更正证据），
    # 以及 10:30 起生效的另一维度。
    add_dimension(
        db,
        DIM_FIX,
        SITE,
        NAME_NEW,
        T_E1,
        T_E2,
        rev=2,
        source="amendment",
        note="修订单：实际自 10:00 起已改名，更正同一生效段",
        received_at=T_NIGHT,
    )
    add_dimension(
        db,
        DIM_1030,
        SITE,
        NAME_1030,
        T_E2,
        T_1100,
        rev=1,
        source="backfill-segment",
        note="10:30 起生效的另一维度",
        received_at=T_NIGHT,
    )

    # 阶段 5：夜间复核——按站点批处理重算，并按首报书 / 当前事实分别给归属。
    review = night_review(db, first_report_version="R1")
    review_by = {row["fact_id"]: row for row in review}
    e1_review = review_by["e1"]
    e2_review = review_by["e2"]
    book.expect(
        "夜核对照·e1", "首报书 R1 的 e1 归属 dim_id",
        e1_review["first_dim_id"], DIM_OLD,
    )
    book.expect(
        "夜核对照·e1", "首报书 R1 的 e1 对象名",
        e1_review["first_object_name"], NAME_OLD,
    )
    book.expect(
        "夜核对照·e1", "现行 e1 转到更正段 dim_id",
        e1_review["current_dim_id"], DIM_FIX,
    )
    book.expect(
        "夜核对照·e1", "现行 e1 对象按新证据取名",
        e1_review["current_object_name"], NAME_NEW,
    )
    book.expect(
        "夜核对照·e1", "e1 首报与现行归属是否不同",
        e1_review["changed"], True,
    )
    book.expect(
        "夜核对照·e2", "首报书 R1 是否收录 e2",
        e2_review["first_book_present"], False,
    )
    book.expect(
        "夜核对照·e2", "首报书对 e2 的归属",
        e2_review["first_dim_id"], None,
    )
    book.expect(
        "夜核对照·e2", "现行 e2 只从符合其时刻的 10:30 段补齐",
        e2_review["current_dim_id"], DIM_1030,
    )
    book.expect(
        "夜核对照·e2", "现行 e2 对象名",
        e2_review["current_object_name"], NAME_1030,
    )
    book.expect(
        "夜核对照·e2", "e2 补齐后状态", e2_review["current_status"], "matched"
    )

    # 同一行用统一入口按“现行”直接查，与冻结书读法并列。
    current_e1 = resolve_dimension(db, SITE, T_E1)
    current_e2 = resolve_dimension(db, SITE, T_E2)
    book.expect(
        "统一入口·现行", "e1=10:00 现行解析到更正段",
        current_e1["dim_id"] if current_e1 else None, DIM_FIX,
    )
    book.expect(
        "统一入口·现行", "e2=10:30 现行解析到 10:30 段",
        current_e2["dim_id"] if current_e2 else None, DIM_1030,
    )
    r1_after_backfill = get_report_book(db, "R1")
    frozen_e1 = next(row for row in r1_after_backfill if row["fact_id"] == "e1")
    book.expect(
        "冻结书·首报", "补维度后再读 R1，冻结的 e1 仍指原维度",
        frozen_e1["dim_id"], DIM_OLD,
    )
    counts["attribution_after_night_review"] = attribution_count(db)
    book.expect(
        "归属行计数", "夜核重算后当前归属行数（每个事实一行）",
        counts["attribution_after_night_review"], 2,
    )

    # 阶段 6：签发夜间复核版 R2，冻结补维度后的当前视图（前后两版报表齐备）。
    r2_issued = issue_report(
        db,
        "R2",
        "night_review",
        issued_at=T_R2,
        title="夜间复核报表（补过历史维度后重算）",
    )
    r2_by = {row["fact_id"]: row for row in r2_issued}
    book.expect("后版报表 R2", "R2 收录 e1", "e1" in r2_by, True)
    book.expect("后版报表 R2", "R2 收录 e2", "e2" in r2_by, True)
    book.expect("后版报表 R2", "R2 冻结 e1 → 更正段", r2_by["e1"]["dim_id"], DIM_FIX)
    book.expect("后版报表 R2", "R2 冻结 e2 → 10:30 段", r2_by["e2"]["dim_id"], DIM_1030)
    fact_e2 = next(db.query("SELECT * FROM fact WHERE fact_id = 'e2'"))
    book.expect(
        "事实版次", "e2 首次冻结的报表版次",
        fact_e2["frozen_report_version"], "R2",
    )
    fact_e1_again = next(db.query("SELECT * FROM fact WHERE fact_id = 'e1'"))
    book.expect(
        "事实版次", "e1 的首冻版次仍为 R1（不被 R2 覆盖）",
        fact_e1_again["frozen_report_version"], "R1",
    )
    r1_after_r2 = get_report_book(db, "R1")
    book.expect("报表不可变", "签发 R2 后 R1 快照行数", len(r1_after_r2), 1)
    book.expect(
        "报表不可变", "签发 R2 后 R1 的 e1 仍为原维度",
        next(row for row in r1_after_r2 if row["fact_id"] == "e1")["dim_id"],
        DIM_OLD,
    )
    counts["report_attribution_after_r2"] = report_attribution_count(db)
    book.expect(
        "冻结快照计数", "两版报表冻结行总数（R1×1 + R2×2）",
        counts["report_attribution_after_r2"], 3,
    )

    # 阶段 7：按相同资料重复重算——只允许 upsert 刷新，不允许新增归属行。
    def attribution_signature() -> list[tuple[Any, ...]]:
        return [
            (row["fact_id"], row["status"], row["dim_id"],
             row["object_name"], row["rev"])
            for row in attribution_rows(db)
        ]

    signature_before = attribution_signature()
    recompute_all(db, at=T_RERUN_1)
    signature_run_1 = attribution_signature()
    count_run_1 = attribution_count(db)
    recompute_all(db, at=T_RERUN_2)
    signature_run_2 = attribution_signature()
    count_run_2 = attribution_count(db)
    book.expect("幂等重算", "第一次重复重算后归属行数", count_run_1, 2)
    book.expect("幂等重算", "第二次重复重算后归属行数", count_run_2, 2)
    book.expect(
        "幂等重算", "第一次重复重算的逐项归属签名",
        signature_run_1, signature_before,
    )
    book.expect(
        "幂等重算", "第二次重复重算的逐项归属签名",
        signature_run_2, signature_before,
    )
    counts["attribution_after_reruns"] = count_run_2
    counts["report_attribution_after_reruns"] = report_attribution_count(db)
    book.expect(
        "幂等重算", "重复重算不新增报表冻结行",
        counts["report_attribution_after_reruns"], 3,
    )

    # 阶段 8：追加一个只影响下一个半开区间 [11:00, 12:00) 的修订。
    add_dimension(
        db,
        DIM_NEXT,
        SITE,
        NAME_NEXT,
        T_1100,
        T_1200,
        rev=3,
        source="revision-next-interval",
        note="区间修订：仅作用于下一个半开区间 [11:00,12:00)",
        received_at=T_REVISION,
    )
    probe_1130 = resolve_dimension(db, SITE, T_1130)
    book.expect(
        "下一区间修订", "11:30 探测命中修订段",
        probe_1130["dim_id"] if probe_1130 else None, DIM_NEXT,
    )
    recompute_all(db, at=T_REVISION)
    current_e1_final = resolve_dimension(db, SITE, T_E1)
    current_e2_final = resolve_dimension(db, SITE, T_E2)
    book.expect(
        "下一区间修订", "修订后 e1(10:00) 仍采用更正段",
        current_e1_final["dim_id"] if current_e1_final else None, DIM_FIX,
    )
    book.expect(
        "下一区间修订", "修订后 e2(10:30) 仍采用 10:30 段",
        current_e2_final["dim_id"] if current_e2_final else None, DIM_1030,
    )
    count_after_revision = attribution_count(db)
    book.expect(
        "下一区间修订", "修订并重算后归属行数仍为 2（没有增加归属行）",
        count_after_revision, 2,
    )
    r2_final = get_report_book(db, "R2")
    r2_final_by = {row["fact_id"]: row for row in r2_final}
    book.expect(
        "报表不可变", "加入下一区间修订后 R2 的 e1 不变",
        r2_final_by["e1"]["dim_id"], DIM_FIX,
    )
    book.expect(
        "报表不可变", "加入下一区间修订后 R2 的 e2 不变",
        r2_final_by["e2"]["dim_id"], DIM_1030,
    )
    r1_final = get_report_book(db, "R1")
    book.expect(
        "报表不可变", "全部变更后 R1 的 e1 仍指原维度",
        next(row for row in r1_final if row["fact_id"] == "e1")["dim_id"],
        DIM_OLD,
    )
    counts["dimension_rows_final"] = dimension_count(db)
    counts["attribution_rows_final"] = count_after_revision
    counts["report_attribution_rows_final"] = report_attribution_count(db)

    return ScenarioResult(
        checks=book.checks,
        receipts={"e1": receipt_e1, "e2": receipt_e2},
        r1_book=r1_final,
        r2_book=r2_final,
        review=review,
        probe_1130=probe_1130,
        counts=counts,
    )


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    text_rows = [[_cell(value) for value in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in text_rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def border() -> str:
        return "+" + "+".join("-" * (width + 2) for width in widths) + "+"

    lines = [
        border(),
        "| " + " | ".join(
            header.ljust(widths[index]) for index, header in enumerate(headers)
        ) + " |",
        border(),
    ]
    for row in text_rows:
        lines.append(
            "| " + " | ".join(
                cell.ljust(widths[index]) for index, cell in enumerate(row)
            ) + " |"
        )
    lines.append(border())
    return "\n".join(lines)


def render_report(result: ScenarioResult, db_path: Optional[str] = None) -> str:
    out: list[str] = []
    out.append("=" * 78)
    out.append("站点事实库 · 日常入仓 + 补历史维度后重算 · 本机 sqlite-utils 全流程核验")
    if db_path:
        out.append(f"数据库文件：{db_path}")
    out.append("=" * 78)

    out.append("\n【1】日常回单（事实 ID / 实际使用的归属 / 是否待补）")
    out.append(
        _table(
            ["事实 ID", "事件时刻", "状态", "采用 dim_id", "归属对象", "待补"],
            [
                [
                    receipt["fact_id"],
                    receipt["event_time"],
                    receipt["status"],
                    receipt["dim_id"],
                    receipt["object_name"],
                    receipt["pending"],
                ]
                for receipt in result.receipts.values()
            ],
        )
    )

    out.append("\n【2】前后两版报表的冻结归属（签发后不再随维度更正改变）")
    report_rows: list[list[Any]] = []
    for row in result.r1_book:
        report_rows.append(
            ["R1 首报", row["fact_id"], row["event_time"], row["dim_id"], row["object_name"]]
        )
    for row in result.r2_book:
        report_rows.append(
            ["R2 夜间复核", row["fact_id"], row["event_time"], row["dim_id"], row["object_name"]]
        )
    out.append(_table(["报表版次", "事实 ID", "事件时刻", "冻结 dim_id", "冻结对象"], report_rows))

    out.append("\n【3】夜间复核：同一行按首报书与当前事实分别给归属")
    out.append(
        _table(
            ["事实", "事件时刻", "首报书 dim_id", "首报书对象", "现行 dim_id", "现行对象", "已更正"],
            [
                [
                    row["fact_id"],
                    row["event_time"],
                    row["first_dim_id"],
                    row["first_object_name"],
                    row["current_dim_id"],
                    row["current_object_name"],
                    row["changed"],
                ]
                for row in result.review
            ],
        )
    )

    out.append("\n【4】重复执行与下一区间修订的计数")
    out.append(
        _table(
            ["计数项", "值"],
            [[key, value] for key, value in result.counts.items()],
        )
    )
    if result.probe_1130:
        out.append(
            f"11:30 探测命中：{result.probe_1130['dim_id']} "
            f"（{result.probe_1130['object_name']}，"
            f"区间 {result.probe_1130['valid_from']} → {result.probe_1130['valid_to']}）"
        )

    out.append("\n【5】逐项核验清单")
    for check in result.checks:
        mark = "PASS" if check.ok else "FAIL"
        out.append(
            f"[{mark}] ({check.group}) {check.name}\n"
            f"        期望: {check.expected}\n"
            f"        实际: {check.actual}"
        )

    total = len(result.checks)
    passed = result.passed_count
    out.append("\n" + "=" * 78)
    if result.passed:
        out.append(f"全部核验通过：{passed}/{total} 项。重复重算未新增归属行，两版报表冻结符合预期。")
    else:
        out.append(f"核验失败：通过 {passed}/{total} 项，存在 {total - passed} 项不一致。")
    out.append("=" * 78)
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="站点事实库端到端情景核验（日常入仓 / 补维度重算 / 报表冻结 / 幂等）"
    )
    parser.add_argument(
        "--db",
        default="site_facts_demo.db",
        help="sqlite 数据库路径（默认 ./site_facts_demo.db；默认每次删除重建以保证对照可重复）",
    )
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="保留已存在的库文件（默认重建）",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if db_path.exists() and not args.keep_db:
        db_path.unlink()
    db = connect(db_path)
    try:
        result = run_scenario(db)
    finally:
        db.close()
    print(render_report(result, db_path=str(db_path)))
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
