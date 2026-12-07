"""老工位清单：批号版本化增量入账、分区覆盖采用与可用量同版本对账。

任务背景（GSB1109-PERSONAL-62850）
----------------------------------
老工位清单的全量资料同时给出 ``额定量 quota`` 与 ``预留量 reserved``；
日常增量只携带实际变更的一列，或通过 ``clears`` 明确清空旧预留。
两个分区的资料分开到达时，曾把后到的“半份全量”（只覆盖一个分区）
误当成完整全量，导致另一分区的父列被按缺省重算、派生可用量被改坏。

本模块的落地规则
----------------
1. 保留 sqlite-utils 的普通导入（``import sqlite_utils`` /
   ``from sqlite_utils import Database``），仓库内的 sqlite-utils 以普通
   包方式使用，不修改 sqlite_utils 自身代码。
2. 采用增量的三个键：``批号 seq``（版本先后，与物理到达顺序无关）、
   ``实际列``（载荷中真正出现的列；显式 null/clear 与缺列严格区分）、
   ``覆盖分区``（``covers``，未覆盖分区一律不写）。
3. 只有 ``mode == 'full'``、``manifest_complete`` 且覆盖分区集合恰好等于
   已知分区全集的“可证齐全全量”，才允许把缺失列解释为缺省值
   （本域数值缺省为 0，provenance=complete_full_default）。
   半份全量/增量中的缺列保持旧值，绝不按缺省覆盖。
4. 派生列 ``available = quota - coalesce(reserved, 0)`` 与父列在同一个
   ``Database.atomic()`` 事务内重算；投影行记录每个父列被采用的批号，
   并由 ``reconcile_database`` 直接从 ``cell_adoption`` 取同版本最新父列
   做 SQL 对账。
5. 内置三批倒序资料（到达序 03 -> 02 -> 01），其中仅
   ``PC-20261208-03`` 对 ``P2`` 的 ``reserved`` 一列做显式清空。
   跑完后从落地的 ``batch`` 原始记录重放到全新库，指纹必须一致；
   正序/倒序两种到达顺序的规范终态签名也必须一致。

直接运行：``.venv/bin/python workstation_ledger.py``
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import sqlite_utils
from sqlite_utils import Database
from sqlite_utils.utils import sqlite3

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "outputs"
DB_PATH = OUTPUT_DIR / "workstation_ledger.db"
REPLAY_DB_PATH = OUTPUT_DIR / "replay_workstation_ledger.db"
REPORT_MD_PATH = OUTPUT_DIR / "report.md"
REPORT_JSON_PATH = OUTPUT_DIR / "report.json"

# 已知分区注册表：判断一份全量是否“可证分区齐全”的唯一基准。
KNOWN_PARTITIONS: tuple[str, ...] = ("P1", "P2")
PARTITION_LABELS: dict[str, str] = {
    "P1": "一号分区",
    "P2": "二号分区",
}
PARENT_COLUMNS: tuple[str, ...] = ("quota", "reserved")
COLUMN_LABELS: dict[str, str] = {
    "quota": "额定量",
    "reserved": "预留量",
    "available": "可用量",
}
# 仅可证齐全全量在缺列时使用的缺省值。
COMPLETE_FULL_DEFAULTS: dict[str, int] = {"quota": 0, "reserved": 0}

# 重放指纹覆盖的业务表（自增 id 在相同重放序列下同样确定）。
FINGERPRINT_TABLES: tuple[str, ...] = (
    "batch",
    "cell_adoption",
    "partition_state",
    "adoption_step",
    "affected_calc",
    "arrival_snapshot",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batch (
    batch_no           TEXT PRIMARY KEY,
    seq                INTEGER NOT NULL,
    arrival_order      INTEGER NOT NULL,
    title              TEXT NOT NULL,
    mode               TEXT NOT NULL,
    manifest_complete  INTEGER NOT NULL,
    covers             TEXT NOT NULL,
    actual_columns     TEXT NOT NULL,
    clears             TEXT NOT NULL,
    payload            TEXT NOT NULL,
    source_file        TEXT
);

CREATE TABLE IF NOT EXISTS cell_adoption (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no       TEXT NOT NULL,
    seq            INTEGER NOT NULL,
    arrival_order  INTEGER NOT NULL,
    partition      TEXT NOT NULL,
    column_name    TEXT NOT NULL,
    op             TEXT NOT NULL,
    value          INTEGER,
    provenance     TEXT NOT NULL,
    UNIQUE (batch_no, partition, column_name)
);

CREATE TABLE IF NOT EXISTS partition_state (
    partition           TEXT PRIMARY KEY,
    quota               INTEGER,
    reserved            INTEGER,
    reserved_effective  INTEGER NOT NULL DEFAULT 0,
    available           INTEGER,
    quota_batch         TEXT,
    quota_op            TEXT,
    reserved_batch      TEXT,
    reserved_op         TEXT,
    projection_rev      INTEGER NOT NULL,
    reconcile_ok        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS adoption_step (
    step_no             INTEGER NOT NULL,
    batch_no            TEXT NOT NULL,
    seq                 INTEGER NOT NULL,
    phase               TEXT NOT NULL,
    partition           TEXT NOT NULL,
    quota               INTEGER,
    reserved            INTEGER,
    reserved_effective  INTEGER,
    available           INTEGER,
    quota_batch         TEXT,
    reserved_batch      TEXT,
    formula             TEXT,
    PRIMARY KEY (step_no, phase, partition)
);

CREATE TABLE IF NOT EXISTS affected_calc (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    step_no             INTEGER NOT NULL,
    batch_no            TEXT NOT NULL,
    seq                 INTEGER NOT NULL,
    partition           TEXT NOT NULL,
    calc_type           TEXT NOT NULL,
    before_available    INTEGER,
    after_available     INTEGER,
    before_formula      TEXT,
    after_formula       TEXT,
    parents_before      TEXT,
    parents_after       TEXT,
    detail              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS arrival_snapshot (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    arrival_order       INTEGER NOT NULL,
    batch_no            TEXT NOT NULL,
    phase               TEXT NOT NULL,
    partition           TEXT NOT NULL,
    quota               INTEGER,
    reserved            INTEGER,
    reserved_effective  INTEGER,
    available           INTEGER,
    quota_batch         TEXT,
    reserved_batch      TEXT,
    formula             TEXT
);

CREATE TABLE IF NOT EXISTS reconciliation (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    scope               TEXT NOT NULL,
    partition           TEXT NOT NULL,
    quota_value         INTEGER,
    reserved_value      INTEGER,
    reserved_effective  INTEGER,
    available_stored    INTEGER,
    available_recomputed INTEGER,
    quota_batch         TEXT,
    reserved_batch      TEXT,
    matched             INTEGER NOT NULL,
    detail              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""


class ReconciliationError(RuntimeError):
    """派生可用量与同版本父列对账失败时抛出。"""


@dataclass
class Batch:
    """一批工位清单资料。

    ``rows`` 只包含本批实际出现的列；值为 ``None`` 表示载荷显式为空。
    ``clears`` 是业务上的“明确清空旧预留”指令：{分区: [列名]}。
    """

    batch_no: str
    seq: int
    arrival_order: int
    title: str
    mode: str  # "full"（全量）或 "delta"（日常增量）
    manifest_complete: bool
    covers: list[str]
    rows: dict[str, dict[str, Any]]
    clears: dict[str, list[str]] = None  # type: ignore[assignment]
    source_file: str | None = None

    def __post_init__(self) -> None:
        if self.clears is None:  # type: ignore[truthy-bool]
            self.clears = {}

    def actual_columns(self) -> dict[str, list[str]]:
        """每个覆盖分区中实际出现的列（含显式 null 列）。"""
        return {partition: sorted(columns.keys()) for partition, columns in self.rows.items()}


# ---------------------------------------------------------------------------
# 三批倒序资料（唯一事实来源；data/ 下的 JSON 由它写出并可回读重放）
# ---------------------------------------------------------------------------


def build_batches() -> list[Batch]:
    """按批号版次升序返回三批资料（01 基线 -> 02 半份全量 -> 03 清空增量）。"""
    baseline = Batch(
        batch_no="PC-20261208-01",
        seq=1,
        arrival_order=1,
        title="老工位清单全量基线（两分区齐全，额定量+预留量）",
        mode="full",
        manifest_complete=True,
        covers=["P1", "P2"],
        rows={
            "P1": {"quota": 120, "reserved": 30},
            "P2": {"quota": 90, "reserved": 20},
        },
        clears={},
        source_file="PC-20261208-01.json",
    )
    half_full = Batch(
        batch_no="PC-20261208-02",
        seq=2,
        arrival_order=2,
        title="二号分区补报全量（仅覆盖 P2 的半份全量，两列齐全）",
        mode="full",
        manifest_complete=False,
        covers=["P2"],
        rows={"P2": {"quota": 96, "reserved": 24}},
        clears={},
        source_file="PC-20261208-02.json",
    )
    clear_delta = Batch(
        batch_no="PC-20261208-03",
        seq=3,
        arrival_order=3,
        title="日常增量：仅实际携带 reserved 一列，并明确清空 P2 旧预留",
        mode="delta",
        manifest_complete=False,
        covers=["P2"],
        rows={"P2": {"reserved": None}},
        clears={"P2": ["reserved"]},
        source_file="PC-20261208-03.json",
    )
    return [baseline, half_full, clear_delta]


def reverse_feed(version_batches: list[Batch] | None = None) -> list[Batch]:
    """三批倒序到达：版次 03 先到、01 最后到（arrival_order 重新编号）。"""
    source = version_batches or build_batches()
    feed: list[Batch] = []
    for arrival_index, batch in enumerate(reversed(source), start=1):
        feed.append(
            Batch(
                batch_no=batch.batch_no,
                seq=batch.seq,
                arrival_order=arrival_index,
                title=batch.title,
                mode=batch.mode,
                manifest_complete=batch.manifest_complete,
                covers=list(batch.covers),
                rows=copy.deepcopy(batch.rows),
                clears=copy.deepcopy(batch.clears),
                source_file=batch.source_file,
            )
        )
    return feed


def chronological_feed(version_batches: list[Batch] | None = None) -> list[Batch]:
    """正序到达（版次升序），用于顺序无关性对照。"""
    source = version_batches or build_batches()
    feed = []
    for batch in source:
        feed.append(
            Batch(
                batch_no=batch.batch_no,
                seq=batch.seq,
                arrival_order=batch.seq,
                title=batch.title,
                mode=batch.mode,
                manifest_complete=batch.manifest_complete,
                covers=list(batch.covers),
                rows=copy.deepcopy(batch.rows),
                clears=copy.deepcopy(batch.clears),
                source_file=batch.source_file,
            )
        )
    return feed


def write_source_materials(data_dir: Path | str, batches: list[Batch] | None = None) -> list[Path]:
    """把三批资料写成 data/PC-20261208-0{1,2,3}.json（“做三批资料”的落盘）。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for batch in batches or build_batches():
        path = data_dir / f"{batch.batch_no}.json"
        path.write_text(
            json.dumps(asdict(batch), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(path)
    return written


def load_source_batches(data_dir: Path | str) -> list[Batch]:
    """回读资料文件并按批号版次降序排列，即“倒序资料”的到达序列。"""
    data_dir = Path(data_dir)
    paths = sorted(data_dir.glob("PC-*.json"))
    batches: list[Batch] = []
    for path in paths:
        batch = Batch(**json.loads(path.read_text(encoding="utf-8")))
        if not batch.source_file:
            batch.source_file = path.name
        batches.append(batch)
    batches.sort(key=lambda batch: batch.seq, reverse=True)
    for arrival_index, batch in enumerate(batches, start=1):
        batch.arrival_order = arrival_index
    return batches


# ---------------------------------------------------------------------------
# 采用规则与投影
# ---------------------------------------------------------------------------


def decide_adoptions(
    batch: Batch, known_partitions: tuple[str, ...] = KNOWN_PARTITIONS
) -> list[dict[str, Any]]:
    """按“批号 + 实际列 + 覆盖分区”产出本批的单元格采用决策。

    缺列默认只在可证齐全全量时生效；显式清空/显式 null 记为 clear。
    """
    complete_provable = (
        batch.mode == "full"
        and bool(batch.manifest_complete)
        and set(batch.covers) == set(known_partitions)
    )
    decisions: list[dict[str, Any]] = []
    for partition in batch.covers:
        columns = batch.rows.get(partition, {}) or {}
        clear_columns = set(batch.clears.get(partition, []) or [])
        for column in PARENT_COLUMNS:
            base = {
                "batch_no": batch.batch_no,
                "seq": batch.seq,
                "arrival_order": batch.arrival_order,
                "partition": partition,
                "column_name": column,
            }
            if column in clear_columns:
                decisions.append(
                    {**base, "op": "clear", "value": None, "provenance": "explicit_clear"}
                )
            elif column in columns:
                raw_value = columns[column]
                if raw_value is None:
                    decisions.append(
                        {**base, "op": "clear", "value": None, "provenance": "explicit_null"}
                    )
                else:
                    decisions.append(
                        {
                            **base,
                            "op": "set",
                            "value": int(raw_value),
                            "provenance": "payload",
                        }
                    )
            elif complete_provable:
                decisions.append(
                    {
                        **base,
                        "op": "default",
                        "value": COMPLETE_FULL_DEFAULTS[column],
                        "provenance": "complete_full_default",
                    }
                )
            # 其余情况：列缺失且本批不是可证齐全全量 -> 不产生决策，旧值保留。
    return decisions


def formula_of(state: dict[str, Any]) -> str:
    if state["quota"] is None:
        return "可用量待定：缺少额定量父列"
    reserved_effective = state["reserved_effective"]
    if state["reserved"] is None and state["reserved_batch"]:
        return f'{state["quota"]} - 0（预留已清空）= {state["available"]}'
    return f'{state["quota"]} - {reserved_effective} = {state["available"]}'


def project_states(decisions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """把采用决策按批号版次折叠为当前分区投影；可用量在此同版本派生。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    ordered = sorted(
        decisions,
        key=lambda decision: (
            decision["seq"],
            decision["partition"],
            decision["column_name"],
        ),
    )
    for decision in ordered:
        latest[(decision["partition"], decision["column_name"])] = decision

    states: dict[str, dict[str, Any]] = {}
    for partition in KNOWN_PARTITIONS:
        quota_decision = latest.get((partition, "quota"))
        reserved_decision = latest.get((partition, "reserved"))
        quota = quota_decision["value"] if quota_decision else None
        reserved = reserved_decision["value"] if reserved_decision else None
        # 清空决策的 value 为 None；参与可用量计算时预留有效量按 0。
        reserved_effective = reserved if reserved is not None else 0
        available = None if quota is None else quota - reserved_effective
        states[partition] = {
            "partition": partition,
            "quota": quota,
            "reserved": reserved,
            "reserved_effective": reserved_effective,
            "available": available,
            "quota_batch": quota_decision["batch_no"] if quota_decision else None,
            "quota_op": quota_decision["op"] if quota_decision else None,
            "reserved_batch": reserved_decision["batch_no"] if reserved_decision else None,
            "reserved_op": reserved_decision["op"] if reserved_decision else None,
            "populated": quota_decision is not None or reserved_decision is not None,
            "formula": "",
        }
        states[partition]["formula"] = formula_of(states[partition])
    return states


def reconcile_states(
    states: dict[str, dict[str, Any]], decisions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """纯 Python 对账：投影值必须等于同版本最新父列的重算结果。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for decision in sorted(
        decisions, key=lambda item: (item["seq"], item["partition"], item["column_name"])
    ):
        latest[(decision["partition"], decision["column_name"])] = decision
    records = []
    for partition in KNOWN_PARTITIONS:
        state = states[partition]
        quota_decision = latest.get((partition, "quota"))
        reserved_decision = latest.get((partition, "reserved"))
        quota_value = quota_decision["value"] if quota_decision else None
        reserved_value = reserved_decision["value"] if reserved_decision else None
        expected = (
            None
            if quota_value is None
            else quota_value - (reserved_value if reserved_value is not None else 0)
        )
        matched = state["available"] == expected
        records.append(
            {
                "partition": partition,
                "matched": bool(matched),
                "expected_available": expected,
                "stored_available": state["available"],
                "quota_batch": quota_decision["batch_no"] if quota_decision else None,
                "reserved_batch": reserved_decision["batch_no"] if reserved_decision else None,
            }
        )
    return records


def reconcile_state_records(
    states: dict[str, dict[str, Any]],
    decisions: list[dict[str, Any]],
    scope: str,
) -> list[dict[str, Any]]:
    """生成与 reconciliation 表同构的对账记录（用于每个版次步骤的落库审计）。"""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for decision in sorted(
        decisions, key=lambda item: (item["seq"], item["partition"], item["column_name"])
    ):
        latest[(decision["partition"], decision["column_name"])] = decision
    records = []
    for partition in KNOWN_PARTITIONS:
        state = states[partition]
        quota_decision = latest.get((partition, "quota"))
        reserved_decision = latest.get((partition, "reserved"))
        quota_value = quota_decision["value"] if quota_decision else None
        reserved_value = reserved_decision["value"] if reserved_decision else None
        expected = (
            None
            if quota_value is None
            else quota_value - (reserved_value if reserved_value is not None else 0)
        )
        matched = state["available"] == expected
        detail = (
            f"[{scope}] {partition}: 父列版本 quota="
            f"{quota_decision['batch_no'] if quota_decision else None}"
            f"({quota_decision['op'] if quota_decision else '无'},"
            f"value={quota_value}) / reserved="
            f"{reserved_decision['batch_no'] if reserved_decision else None}"
            f"({reserved_decision['op'] if reserved_decision else '无'},"
            f"value={reserved_value})；可用量 投影={state['available']}，"
            f"同版本父列重算={expected} -> {'对账一致' if matched else '对账不一致'}"
        )
        records.append(
            {
                "scope": scope,
                "partition": partition,
                "quota_value": quota_value,
                "reserved_value": reserved_value,
                "reserved_effective": (
                    reserved_value if reserved_value is not None else 0
                )
                if quota_value is not None
                else None,
                "available_stored": state["available"],
                "available_recomputed": expected,
                "quota_batch": quota_decision["batch_no"] if quota_decision else None,
                "reserved_batch": reserved_decision["batch_no"]
                if reserved_decision
                else None,
                "matched": int(matched),
                "detail": detail,
            }
        )
    return records


def build_affected(
    step_no: int,
    batch: Batch,
    decisions: list[dict[str, Any]],
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """逐分区比较版次采用前后，生成“实际受影响计算”。"""
    affected: list[dict[str, Any]] = []
    batch_decisions_by_partition: dict[str, list[dict[str, Any]]] = {}
    for decision in decisions:
        batch_decisions_by_partition.setdefault(decision["partition"], []).append(decision)

    for partition in KNOWN_PARTITIONS:
        previous = before[partition]
        current = after[partition]
        partition_decisions = batch_decisions_by_partition.get(partition, [])
        parents_before = {
            "quota": previous["quota_batch"],
            "reserved": previous["reserved_batch"],
            "reserved_op": previous["reserved_op"],
        }
        parents_after = {
            "quota": current["quota_batch"],
            "reserved": current["reserved_batch"],
            "reserved_op": current["reserved_op"],
        }
        base = {
            "step_no": step_no,
            "batch_no": batch.batch_no,
            "seq": batch.seq,
            "partition": partition,
            "before_available": previous["available"],
            "after_available": current["available"],
            "before_formula": previous["formula"],
            "after_formula": current["formula"],
            "parents_before": json.dumps(parents_before, ensure_ascii=False),
            "parents_after": json.dumps(parents_after, ensure_ascii=False),
        }

        if not partition_decisions:
            affected.append(
                {
                    **base,
                    "calc_type": "untouched",
                    "detail": (
                        f"{PARTITION_LABELS[partition]}不在本批覆盖分区 {batch.covers} 内，"
                        "父列与可用量均不重算，保持原采用版次。"
                    ),
                }
            )
            continue

        clear_here = any(
            decision["column_name"] == "reserved" and decision["op"] == "clear"
            for decision in partition_decisions
        )
        if previous["available"] is None and current["available"] is not None:
            calc_type = "available_established"
        elif previous["available"] != current["available"]:
            calc_type = "available_changed"
        elif clear_here:
            calc_type = "clear_applied"
        else:
            calc_type = "parent_adopted"

        if clear_here:
            detail = (
                f"本批明确清空 {PARTITION_LABELS[partition]} 的预留量列"
                f"（{batch.batch_no}，op=clear）；预留父列版次切换为 "
                f"{current['reserved_batch']}，额定量沿用 {current['quota_batch']} 的 "
                f"{current['quota']}；可用量按同版本父列重算："
                f"{previous['available']} -> {current['available']}（{current['formula']}）。"
            )
        else:
            changed_parents = []
            for column, label in COLUMN_LABELS.items():
                if column == "available":
                    continue
                if previous[f"{column}_batch"] != current[f"{column}_batch"] or (
                    previous[column] != current[column]
                ):
                    previous_value = "—" if previous[column] is None else previous[column]
                    current_value = "—" if current[column] is None else current[column]
                    changed_parents.append(
                        f"{label} {previous_value}（{previous[f'{column}_batch'] or '无版次'}）"
                        f" -> {current_value}（{current[f'{column}_batch'] or '无版次'}）"
                    )
            parent_text = "；".join(changed_parents) or "父列值未变"
            detail = (
                f"本批覆盖 {PARTITION_LABELS[partition]} 并按实际列采用：{parent_text}；"
                f"派生可用量同事务重算：{previous['available']} -> "
                f"{current['available']}（{current['formula']}）。"
            )

        affected.append({**base, "calc_type": calc_type, "detail": detail})
    return affected


# ---------------------------------------------------------------------------
# SQLite 台账（全部通过 sqlite-utils 普通 API 落库）
# ---------------------------------------------------------------------------


def init_schema(db: Database) -> None:
    db.executescript(SCHEMA_SQL)


def batch_record(batch: Batch) -> dict[str, Any]:
    return {
        "batch_no": batch.batch_no,
        "seq": batch.seq,
        "arrival_order": batch.arrival_order,
        "title": batch.title,
        "mode": batch.mode,
        "manifest_complete": int(batch.manifest_complete),
        "covers": json.dumps(batch.covers, ensure_ascii=False),
        "actual_columns": json.dumps(batch.actual_columns(), ensure_ascii=False),
        "clears": json.dumps(batch.clears, ensure_ascii=False),
        "payload": json.dumps(batch.rows, ensure_ascii=False),
        "source_file": batch.source_file,
    }


def insert_arrival_snapshots(
    db: Database, batch: Batch, phase: str, states: dict[str, dict[str, Any]]
) -> None:
    rows = []
    for partition in KNOWN_PARTITIONS:
        state = states[partition]
        rows.append(
            {
                "arrival_order": batch.arrival_order,
                "batch_no": batch.batch_no,
                "phase": phase,
                "partition": partition,
                "quota": state["quota"],
                "reserved": state["reserved"],
                "reserved_effective": state["reserved_effective"],
                "available": state["available"],
                "quota_batch": state["quota_batch"],
                "reserved_batch": state["reserved_batch"],
                "formula": state["formula"],
            }
        )
    db["arrival_snapshot"].insert_all(rows)


def insert_step_snapshots(
    db: Database,
    step_no: int,
    batch: Batch,
    phase: str,
    states: dict[str, dict[str, Any]],
) -> None:
    rows = []
    for partition in KNOWN_PARTITIONS:
        state = states[partition]
        rows.append(
            {
                "step_no": step_no,
                "batch_no": batch.batch_no,
                "seq": batch.seq,
                "phase": phase,
                "partition": partition,
                "quota": state["quota"],
                "reserved": state["reserved"],
                "reserved_effective": state["reserved_effective"],
                "available": state["available"],
                "quota_batch": state["quota_batch"],
                "reserved_batch": state["reserved_batch"],
                "formula": state["formula"],
            }
        )
    db["adoption_step"].insert_all(rows)


def reconcile_database(db: Database, scope: str) -> list[dict[str, Any]]:
    """从 cell_adoption 取每个父列的最新版次，与 partition_state 同版本对账。"""
    sql = """
        SELECT
            ps.partition              AS partition,
            ps.quota                  AS stored_quota,
            ps.reserved               AS stored_reserved,
            ps.available              AS stored_available,
            ps.quota_batch            AS stored_quota_batch,
            ps.reserved_batch         AS stored_reserved_batch,
            (SELECT ca.value FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'quota'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS q_value,
            (SELECT ca.batch_no FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'quota'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS q_batch,
            (SELECT ca.op FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'quota'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS q_op,
            (SELECT ca.value FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'reserved'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS r_value,
            (SELECT ca.batch_no FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'reserved'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS r_batch,
            (SELECT ca.op FROM cell_adoption ca
              WHERE ca.partition = ps.partition AND ca.column_name = 'reserved'
              ORDER BY ca.seq DESC, ca.id DESC LIMIT 1) AS r_op
        FROM partition_state ps
        ORDER BY ps.partition
    """
    cursor = db.execute(sql)
    columns = [column[0] for column in cursor.description]
    records = []
    for raw in cursor.fetchall():
        row = dict(zip(columns, raw))
        expected = (
            None
            if row["q_value"] is None
            else row["q_value"] - (row["r_value"] if row["r_value"] is not None else 0)
        )
        matched = (
            row["q_value"] == row["stored_quota"]
            and row["q_batch"] == row["stored_quota_batch"]
            and row["r_value"] == row["stored_reserved"]
            and row["r_batch"] == row["stored_reserved_batch"]
            and row["stored_available"] == expected
        )
        detail = (
            f'{row["partition"]}: 父列版本 quota={row["q_batch"]}({row["q_op"]},'
            f'value={row["q_value"]}) / reserved={row["r_batch"]}({row["r_op"]},'
            f'value={row["r_value"]})；可用量 台账存储={row["stored_available"]}，'
            f'同版本父列重算={expected} -> {"对账一致" if matched else "对账不一致"}'
        )
        records.append(
            {
                "scope": scope,
                "partition": row["partition"],
                "quota_value": row["q_value"],
                "reserved_value": row["r_value"],
                "reserved_effective": (
                    row["r_value"] if row["r_value"] is not None else 0
                )
                if row["q_value"] is not None
                else None,
                "available_stored": row["stored_available"],
                "available_recomputed": expected,
                "quota_batch": row["q_batch"],
                "reserved_batch": row["r_batch"],
                "matched": int(matched),
                "detail": detail,
            }
        )
    return records


def run_pipeline(
    feed: list[Batch], db: Database, scope: str = "canonical"
) -> dict[str, Any]:
    """把一批（按任意到达顺序给出的）资料入账并完成版次投影与对账。

    每个物理到达的“原始落地 + 到达前后快照”在一个 atomic 事务内；
    版次采用轨迹、受影响计算、当前投影与对账在收尾事务内完成。
    """
    init_schema(db)
    arrival_trace: list[dict[str, Any]] = []
    decisions_arrived: list[dict[str, Any]] = []

    for batch in feed:
        with db.atomic():
            db["batch"].insert(batch_record(batch), pk="batch_no")
            before_arrival = project_states(decisions_arrived)
            insert_arrival_snapshots(db, batch, "before", before_arrival)
            batch_decisions = decide_adoptions(batch)
            for decision in batch_decisions:
                db["cell_adoption"].insert(decision)
            decisions_arrived.extend(batch_decisions)
            after_arrival = project_states(decisions_arrived)
            insert_arrival_snapshots(db, batch, "after", after_arrival)

        arrival_trace.append(
            {
                "arrival_order": batch.arrival_order,
                "batch": asdict(batch),
                "rule": {
                    "mode": batch.mode,
                    "manifest_complete": batch.manifest_complete,
                    "covers": list(batch.covers),
                    "actual_columns": batch.actual_columns(),
                    "clears": copy.deepcopy(batch.clears),
                    "complete_provable": (
                        batch.mode == "full"
                        and batch.manifest_complete
                        and set(batch.covers) == set(KNOWN_PARTITIONS)
                    ),
                },
                "before": before_arrival,
                "after": after_arrival,
            }
        )

    # 按批号版次升序折叠，生成规范的“入库前后值 + 受影响计算”轨迹。
    steps: list[dict[str, Any]] = []
    fold_decisions: list[dict[str, Any]] = []
    for step_no, batch in enumerate(sorted(feed, key=lambda item: item.seq), start=1):
        before_step = project_states(fold_decisions)
        step_decisions = decide_adoptions(batch)
        after_step = project_states(fold_decisions + step_decisions)
        affected = build_affected(
            step_no, batch, step_decisions, before_step, after_step
        )
        step_checks = reconcile_states(after_step, fold_decisions + step_decisions)
        step_records = reconcile_state_records(
            after_step, fold_decisions + step_decisions, f"step-{step_no}"
        )
        if not all(record["matched"] == 1 for record in step_records):
            raise ReconciliationError(
                f"步骤 {step_no}（{batch.batch_no}）可用量同版本对账失败"
            )

        with db.atomic():
            insert_step_snapshots(db, step_no, batch, "before", before_step)
            insert_step_snapshots(db, step_no, batch, "after", after_step)
            for row in affected:
                db["affected_calc"].insert(row)
            for record in step_records:
                db["reconciliation"].insert(record)

        steps.append(
            {
                "step_no": step_no,
                "batch": asdict(batch),
                "decisions": step_decisions,
                "before": before_step,
                "after": after_step,
                "affected": affected,
                "checks": step_checks,
                "reconciliation": step_records,
            }
        )
        fold_decisions.extend(step_decisions)

    final_states = project_states(fold_decisions)
    with db.atomic():
        for revision, partition in enumerate(KNOWN_PARTITIONS, start=1):
            state = final_states[partition]
            db["partition_state"].upsert(
                {
                    "partition": partition,
                    "quota": state["quota"],
                    "reserved": state["reserved"],
                    "reserved_effective": state["reserved_effective"],
                    "available": state["available"],
                    "quota_batch": state["quota_batch"],
                    "quota_op": state["quota_op"],
                    "reserved_batch": state["reserved_batch"],
                    "reserved_op": state["reserved_op"],
                    "projection_rev": revision,
                    "reconcile_ok": 1,
                },
                pk="partition",
            )
        reconciliation = reconcile_database(db, scope)
        for record in reconciliation:
            db["reconciliation"].insert(record)
        db["run_meta"].insert(
            {"key": f"scope_{scope}", "value": "reconciled"}, pk="key", replace=True
        )

    if not all(record["matched"] == 1 for record in reconciliation):
        raise ReconciliationError("可用量与父列同版本对账失败，详见 reconciliation 表")

    return {
        "db": db,
        "arrival_trace": arrival_trace,
        "steps": steps,
        "final_states": [final_states[partition] for partition in KNOWN_PARTITIONS],
        "decisions": fold_decisions,
        "reconciliation": reconciliation,
        "all_matched": all(record["matched"] == 1 for record in reconciliation),
    }


def batches_from_db(db: Database) -> list[Batch]:
    """从落地的 batch 原始表重建资料序列（按物理到达序），用于重放。"""
    cursor = db.execute(
        """
        SELECT batch_no, seq, arrival_order, title, mode, manifest_complete,
               covers, clears, payload, source_file
        FROM batch ORDER BY arrival_order
        """
    )
    columns = [column[0] for column in cursor.description]
    batches = []
    for raw in cursor.fetchall():
        row = dict(zip(columns, raw))
        batches.append(
            Batch(
                batch_no=row["batch_no"],
                seq=row["seq"],
                arrival_order=row["arrival_order"],
                title=row["title"],
                mode=row["mode"],
                manifest_complete=bool(row["manifest_complete"]),
                covers=json.loads(row["covers"]),
                rows=json.loads(row["payload"]),
                clears=json.loads(row["clears"]),
                source_file=row["source_file"],
            )
        )
    return batches


def fingerprint(db: Database) -> str:
    """对业务表做确定性规范化哈希，用于重放一致性比对。"""
    digest = hashlib.sha256()
    for table in FINGERPRINT_TABLES:
        info = db.execute(f'PRAGMA table_info("{table}")').fetchall()
        column_names = [column[1] for column in info]
        cursor = db.execute(f'SELECT * FROM "{table}" ORDER BY "{column_names[0]}"')
        rows = [dict(zip(column_names, raw)) for raw in cursor.fetchall()]
        digest.update(table.encode("utf-8"))
        digest.update(
            json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        )
    return digest.hexdigest()


def projection_signature(db: Database) -> str:
    """只取规范投影/版次轨迹的签名，用于比较不同到达顺序的终态。"""
    payload: dict[str, Any] = {}
    for name, sql, order in (
        (
            "partition_state",
            "SELECT partition, quota, reserved, reserved_effective, available, "
            "quota_batch, quota_op, reserved_batch, reserved_op, reconcile_ok "
            "FROM partition_state",
            "partition",
        ),
        (
            "adoption_step",
            "SELECT step_no, batch_no, seq, phase, partition, quota, reserved, "
            "reserved_effective, available, quota_batch, reserved_batch, formula "
            "FROM adoption_step",
            "step_no, phase, partition",
        ),
        (
            "affected_calc",
            "SELECT step_no, batch_no, seq, partition, calc_type, before_available, "
            "after_available, before_formula, after_formula, detail FROM affected_calc",
            "step_no, partition",
        ),
        (
            "cell_adoption_canonical",
            "SELECT batch_no, seq, partition, column_name, op, value, provenance "
            "FROM cell_adoption",
            "seq, partition, column_name",
        ),
    ):
        cursor = db.execute(f"{sql} ORDER BY {order}")
        columns = [column[0] for column in cursor.description]
        payload[name] = [dict(zip(columns, raw)) for raw in cursor.fetchall()]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# 事故错误口径对照（纯模拟，只写报告，不进入正式台账）
# ---------------------------------------------------------------------------


def naive_buggy_contrast(version_batches: list[Batch]) -> dict[str, Any]:
    """复现“后到的半份全量被当成全部”的典型错误口径。

    错误规则：任何 mode=full 的批次都被当作齐全全量整表替换；未覆盖分区与
    缺失列一律按缺省 0 重算可用量；增量把清空简单写成 0。
    """
    registry = list(KNOWN_PARTITIONS)
    state: dict[str, dict[str, Any]] = {
        partition: {
            "quota": None,
            "reserved": None,
            "available": None,
            "source": None,
        }
        for partition in registry
    }
    steps = []
    for batch in sorted(version_batches, key=lambda item: item.seq):
        before = copy.deepcopy(state)
        notes: list[str] = []
        if batch.mode == "full":
            new_state = {
                partition: {"quota": 0, "reserved": 0, "available": 0, "source": "缺省0"}
                for partition in registry
            }
            for partition in batch.covers:
                columns = batch.rows.get(partition, {}) or {}
                quota = columns.get("quota", 0)
                reserved = columns.get("reserved", 0)
                if "reserved" in batch.clears.get(partition, []):
                    reserved = 0
                new_state[partition] = {
                    "quota": quota,
                    "reserved": reserved,
                    "available": int(quota) - int(reserved),
                    "source": batch.batch_no,
                }
            state = new_state
            notes.append(
                "把本批（覆盖 %s）当作分区齐全的全量整表替换；未覆盖分区/缺失列"
                "按缺省 0 处理并触发可用量重算。" % batch.covers
            )
        else:
            for partition in batch.covers:
                row = state.setdefault(
                    partition,
                    {"quota": 0, "reserved": 0, "available": 0, "source": None},
                )
                for column, value in (batch.rows.get(partition, {}) or {}).items():
                    if column not in PARENT_COLUMNS:
                        continue
                    if value is None or column in batch.clears.get(partition, []):
                        row[column] = 0
                    else:
                        row[column] = int(value)
                row["available"] = int(row["quota"] or 0) - int(row["reserved"] or 0)
                row["source"] = batch.batch_no
            notes.append("增量按实际列覆盖；显式清空被直接落成 0。")
        steps.append(
            {
                "batch_no": batch.batch_no,
                "seq": batch.seq,
                "mode": batch.mode,
                "covers": list(batch.covers),
                "before": before,
                "after": copy.deepcopy(state),
                "notes": notes,
            }
        )
    return {
        "feed": "chronological PC-20261208-01 -> 02 -> 03",
        "steps": steps,
        "final": copy.deepcopy(state),
    }


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------


def _display_value(value: Any) -> str:
    return "—" if value is None else str(value)


def _reserved_display(state: dict[str, Any]) -> str:
    if state["reserved"] is not None:
        return str(state["reserved"])
    if state.get("reserved_op") == "clear" or state.get("reserved_batch"):
        return "NULL·已清空"
    return "—"


def md_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("\n", "<br>") for cell in row) + " |")
    return "\n".join(lines)


def _state_table(states: dict[str, dict[str, Any]]) -> str:
    rows = []
    for partition in KNOWN_PARTITIONS:
        state = states[partition]
        rows.append(
            [
                f"{partition} {PARTITION_LABELS[partition]}",
                _display_value(state["quota"]),
                _reserved_display(state),
                _display_value(state["reserved_effective"] if state["populated"] else None),
                _display_value(state["available"]),
                state["quota_batch"] or "—",
                f'{state["reserved_batch"] or "—"}'
                + (f'（{state["reserved_op"]}）' if state.get("reserved_op") else ""),
            ]
        )
    return md_table(
        ["分区", "额定量", "预留量(原值)", "预留有效", "可用量", "额定采用版次", "预留采用版次"],
        rows,
    )


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 老工位清单增量入账与可用量同版本对账报告")
    lines.append("")
    lines.append(
        f"- 题目编号：`{report['question_id']}`　资料批次：3 批倒序（到达序 03→02→01）"
    )
    env = report["environment"]
    lines.append(
        f"- 运行环境：Python {env['python']} / SQLite {env['sqlite']} / "
        f"sqlite-utils {env['sqlite_utils']}（保留普通 `import sqlite_utils` 导入）"
    )
    lines.append(f"- 确定性基准日期：{report['baseline_date']}（资料与结果不含墙钟随机量）")
    lines.append("")

    lines.append("## 1. 规则实现要点")
    lines.append("")
    for rule in report["rules"]:
        lines.append(f"- {rule}")
    lines.append("")

    lines.append("## 2. 三批倒序资料（按物理到达顺序）")
    lines.append("")
    feed_rows = []
    for batch in report["reverse_feed"]:
        feed_rows.append(
            [
                batch["arrival_order"],
                f"`{batch['batch_no']}`",
                f"v{batch['seq']}",
                "全量" if batch["mode"] == "full" else "日常增量",
                "是" if batch["manifest_complete"] else "否",
                "、".join(batch["covers"]),
                json.dumps(batch["actual_columns"], ensure_ascii=False),
                json.dumps(batch["clears"], ensure_ascii=False) if batch["clears"] else "—",
                batch["title"],
            ]
        )
    lines.append(
        md_table(
            [
                "到达序",
                "批号",
                "版次",
                "类型",
                "可证齐全",
                "覆盖分区",
                "实际列",
                "显式清空列",
                "说明",
            ],
            feed_rows,
        )
    )
    lines.append("")
    lines.append(
        "三批资料源文件已落盘于 `data/PC-20261208-01.json`、"
        "`data/PC-20261208-02.json`、`data/PC-20261208-03.json`；"
        "加载时按批号版次降序读取，形成上述倒序到达序列。"
    )
    lines.append("")

    lines.append("## 3. 入库前后值（按批号版次采用）")
    lines.append("")
    lines.append(
        "引擎不按物理到达顺序覆盖，而是把已到资料按批号 `seq` 升序折叠后采用。"
        "以下每一步对应一个版次批次的规范采用轨迹（`adoption_step` 表同步落库）。"
    )
    lines.append("")
    for step in report["adoption_steps"]:
        batch = step["batch"]
        rule = next(
            trace["rule"]
            for trace in report["arrival_trace"]
            if trace["batch"]["batch_no"] == batch["batch_no"]
        )
        lines.append(
            f"### 步骤 {step['step_no']}　采用 `{batch['batch_no']}`（版次 v{batch['seq']}）"
        )
        lines.append("")
        lines.append(f"资料：{batch['title']}")
        lines.append("")
        lines.append(
            "采用判定："
            f"覆盖分区 `{rule['covers']}`；实际列 `{json.dumps(rule['actual_columns'], ensure_ascii=False)}`；"
            f"显式清空 `{json.dumps(rule['clears'], ensure_ascii=False) if rule['clears'] else '无'}`；"
            f"可证齐全全量={rule['complete_provable']}。"
        )
        lines.append("")
        lines.append("入库前投影：")
        lines.append("")
        lines.append(_state_table(step["before"]))
        lines.append("")
        lines.append("入库后投影：")
        lines.append("")
        lines.append(_state_table(step["after"]))
        lines.append("")

    lines.append("## 4. 采用版次总表（单元格级）")
    lines.append("")
    cell_rows = []
    for decision in sorted(
        report["cell_versions"], key=lambda item: (item["partition"], item["column_name"], item["seq"])
    ):
        op_label = {
            "set": "按实际列写入",
            "clear": "明确清空",
            "default": "齐全全量缺省",
        }[decision["op"]]
        cell_rows.append(
            [
                f'{decision["partition"]} {PARTITION_LABELS[decision["partition"]]}',
                COLUMN_LABELS[decision["column_name"]],
                f"`{decision['batch_no']}`",
                f"v{decision['seq']}",
                op_label,
                _display_value(decision["value"]),
                decision["provenance"],
            ]
        )
    lines.append(
        md_table(
            ["分区", "父列", "采用批号", "版次", "操作", "采用值", "来源"],
            cell_rows,
        )
    )
    lines.append("")

    lines.append("## 5. 实际受影响计算")
    lines.append("")
    affected_rows = []
    for step in report["adoption_steps"]:
        for item in step["affected"]:
            if item["calc_type"] == "untouched":
                continue
            affected_rows.append(
                [
                    step["step_no"],
                    f"`{item['batch_no']}`",
                    f'{item["partition"]} {PARTITION_LABELS[item["partition"]]}',
                    item["calc_type"],
                    _display_value(item["before_available"]),
                    _display_value(item["after_available"]),
                    item["after_formula"],
                    item["detail"],
                ]
            )
    lines.append(
        md_table(
            ["步骤", "批号", "分区", "计算类型", "前可用量", "后可用量", "重算公式", "影响说明"],
            affected_rows,
        )
    )
    lines.append("")
    guard_rows = []
    for step in report["adoption_steps"]:
        for item in step["affected"]:
            if item["calc_type"] == "untouched":
                guard_rows.append(
                    [
                        step["step_no"],
                        f"`{item['batch_no']}`",
                        item["partition"],
                        item["detail"],
                    ]
                )
    lines.append("未受影响的分区-批次守卫记录（证明半份全量不会重算另一分区）：")
    lines.append("")
    lines.append(md_table(["步骤", "批号", "分区", "守卫结论"], guard_rows))
    lines.append("")

    lines.append("## 6. 派生可用量与父列同版本对账")
    lines.append("")
    recon_rows = []
    for record in report["reconciliation"]["records"]:
        recon_rows.append(
            [
                record["partition"],
                f"`{record['quota_batch']}` / `{record['reserved_batch']}`",
                _display_value(record["quota_value"]),
                _reserved_display(
                    {
                        "reserved": record["reserved_value"],
                        "reserved_op": "clear" if record["reserved_value"] is None else "set",
                        "reserved_batch": record["reserved_batch"],
                    }
                ),
                _display_value(record["reserved_effective"]),
                _display_value(record["available_stored"]),
                _display_value(record["available_recomputed"]),
                "✅ 一致" if record["matched"] == 1 else "❌ 不一致",
            ]
        )
    lines.append(
        md_table(
            [
                "分区",
                "父列采用版次(额定/预留)",
                "额定量",
                "预留量",
                "预留有效",
                "台账可用量",
                "同版本重算",
                "对账",
            ],
            recon_rows,
        )
    )
    lines.append("")
    step_recon_rows = []
    for step in report["adoption_steps"]:
        step_matches = {
            record["partition"]: record["matched"] for record in step["reconciliation"]
        }
        step_recon_rows.append(
            [
                f'步骤 {step["step_no"]} `{step["batch"]["batch_no"]}`',
                "✅ 一致" if step_matches.get("P1") == 1 else "❌ 不一致",
                "✅ 一致" if step_matches.get("P2") == 1 else "❌ 不一致",
            ]
        )
    lines.append(
        "每个版次步骤入库后投影的同版本对账（记录写入 `reconciliation` 表，"
        "scope=`step-N`）："
    )
    lines.append("")
    lines.append(md_table(["版次步骤", "P1 一号分区", "P2 二号分区"], step_recon_rows))
    lines.append("")
    lines.append(
        f'对账结论：**{"全部一致" if report["reconciliation"]["all_matched"] else "存在不一致"}**'
        "——`partition_state.available` 与直接从 `cell_adoption` 取同版次父列的"
        "重算结果逐分区相等；父列版次引用同时落库；三个版次步骤的过程对账同样全部一致。"
    )
    lines.append("")

    lines.append("## 7. 倒序到达的物理投影与顺序无关性")
    lines.append("")
    arrival_rows = []
    for trace in report["arrival_trace"]:
        for partition in KNOWN_PARTITIONS:
            state = trace["after"][partition]
            arrival_rows.append(
                [
                    trace["arrival_order"],
                    f"`{trace['batch']['batch_no']}`",
                    partition,
                    _display_value(state["quota"]),
                    _reserved_display(state),
                    _display_value(state["available"]),
                    f'{state["quota_batch"] or "—"} / {state["reserved_batch"] or "—"}',
                ]
            )
    lines.append("每次物理到达后，按当时已到批次的批号版次折叠出的投影：")
    lines.append("")
    lines.append(
        md_table(
            ["到达序", "本批批号", "分区", "额定", "预留", "可用", "父版次(额/预)"],
            arrival_rows,
        )
    )
    lines.append("")
    order_info = report["order_independence"]
    lines.append(
        f"正序（01→02→03）与倒序（03→02→01）两种到达序列的规范投影签名："
        f"`{order_info['reverse_signature'][:16]}…` vs "
        f"`{order_info['chronological_signature'][:16]}…` → "
        f'**{"完全一致" if order_info["consistent"] else "不一致"}**。'
    )
    lines.append("")

    lines.append("## 8. 事故口径对照：半份全量被当成全部")
    lines.append("")
    buggy = report["buggy_contrast"]
    buggy_step_rows = []
    for step in buggy["steps"]:
        for partition in KNOWN_PARTITIONS:
            before = step["before"][partition]
            after = step["after"][partition]
            buggy_step_rows.append(
                [
                    f"`{step['batch_no']}`",
                    partition,
                    f'{_display_value(before["quota"])} / {_display_value(before["reserved"])} / {_display_value(before["available"])}',
                    f'{_display_value(after["quota"])} / {_display_value(after["reserved"])} / {_display_value(after["available"])}',
                    "；".join(step["notes"]),
                ]
            )
    lines.append(
        "用典型错误口径（任一 full 都整表替换、未覆盖分区与缺列按 0 缺省重算）"
        "按资料正序复现历史事故，表中数值为 `额定 / 预留 / 可用`："
    )
    lines.append("")
    lines.append(md_table(["批次", "分区", "前(额/预/可)", "后(额/预/可)", "错误行为"], buggy_step_rows))
    lines.append("")
    divergence_rows = []
    correct_final = {state["partition"]: state for state in report["final_state"]}
    for partition in KNOWN_PARTITIONS:
        correct = correct_final[partition]
        wrong = buggy["final"][partition]
        divergence_rows.append(
            [
                partition,
                f'{correct["quota"]} / {_reserved_display(correct)} / {correct["available"]}'
                f'（额←{correct["quota_batch"]}，预←{correct["reserved_batch"]}）',
                f'{_display_value(wrong["quota"])} / {_display_value(wrong["reserved"])} / {_display_value(wrong["available"])}'
                f'（来源 {wrong["source"]}）',
                f'可用量偏差 {correct["available"] - (wrong["available"] or 0):+d}',
            ]
        )
    lines.append(
        md_table(
            ["分区", "本方案正确终态（倒序/正序一致）", "错误口径终态（事故复现）", "可用量偏差"],
            divergence_rows,
        )
    )
    lines.append("")
    lines.append(
        "关键伤害：`PC-20261208-02` 是只覆盖 P2 的半份全量，却被错误口径当成两分区齐全的"
        "全量；P1 的父列被按缺省 0 抹掉，可用量由正确的 90 被重算为 0。本方案的覆盖分区"
        "闸门与“可证齐全才允许缺省”规则使 P1 在该批完全不受影响（见第 5 节守卫记录）。"
    )
    lines.append("")

    lines.append("## 9. 重放一致性")
    lines.append("")
    replay = report["replay"]
    lines.append(
        f"- 主库业务表指纹：`{replay['canonical_fingerprint']}`"
    )
    lines.append(
        f"- 从主库 `batch` 落地原始记录重建全新库后的指纹：`{replay['replay_fingerprint']}`"
    )
    lines.append(f'- 参与比对的表：`{", ".join(replay["compared_tables"])}`')
    lines.append(
        f'- 重放结果：**{"一致（重放成功）" if replay["consistent"] else "不一致"}**'
    )
    lines.append("")

    lines.append("## 10. 产物与复跑")
    lines.append("")
    lines.append("```sh")
    lines.append(".venv/bin/python workstation_ledger.py")
    lines.append("```")
    lines.append("")
    lines.append("- 台账数据库：`outputs/workstation_ledger.db`")
    lines.append("- 重放数据库：`outputs/replay_workstation_ledger.db`")
    lines.append("- 结构化结果：`outputs/report.json`")
    lines.append("- 本报告：`outputs/report.md`")
    lines.append("- 三批资料：`data/PC-20261208-01.json` … `data/PC-20261208-03.json`")
    lines.append("- 回归测试：`.venv/bin/python -m pytest -q -o addopts= tests/test_workstation_ledger.py`")
    lines.append("")
    return "\n".join(lines) + "\n"


def print_summary(report: dict[str, Any]) -> None:
    print("=" * 72)
    print("老工位清单三批倒序资料入账完成")
    print("=" * 72)
    print("倒序到达序列：")
    for batch in report["reverse_feed"]:
        clear_note = (
            f"，清空 {batch['clears']}" if batch["clears"] else ""
        )
        print(
            f"  #{batch['arrival_order']} {batch['batch_no']} "
            f"v{batch['seq']} [{batch['mode']}] 覆盖{batch['covers']}{clear_note}"
        )
    print("-" * 72)
    print("采用版次后的终态（额定量 / 预留量 / 可用量）：")
    for state in report["final_state"]:
        reserved = (
            "NULL(已清空)"
            if state["reserved"] is None and state["reserved_batch"]
            else state["reserved"]
        )
        print(
            f"  {state['partition']} {PARTITION_LABELS[state['partition']]}: "
            f"额定={state['quota']}（{state['quota_batch']}）  "
            f"预留={reserved}（{state['reserved_batch']},"
            f"{state['reserved_op']}）  可用={state['available']}"
        )
    print("-" * 72)
    print("实际受影响计算（仅变化项）：")
    for step in report["adoption_steps"]:
        for item in step["affected"]:
            if item["calc_type"] == "untouched":
                continue
            print(
                f"  步骤{step['step_no']} {item['batch_no']} {item['partition']}: "
                f"可用 {item['before_available']} -> {item['after_available']} | {item['after_formula']}"
            )
    print("-" * 72)
    print(
        "同版本对账：",
        "全部一致" if report["reconciliation"]["all_matched"] else "存在不一致",
        f"（{len(report['reconciliation']['records'])} 个分区）",
    )
    print(
        "顺序无关性（倒序 vs 正序签名）：",
        "一致" if report["order_independence"]["consistent"] else "不一致",
    )
    print(
        "重放一致性（主库 vs 从 batch 原始记录重建）：",
        "一致" if report["replay"]["consistent"] else "不一致",
    )
    print("-" * 72)
    print(f"报告：{REPORT_MD_PATH}")
    print(f"JSON：{REPORT_JSON_PATH}")
    print(f"台账：{DB_PATH}")
    print("=" * 72)


# ---------------------------------------------------------------------------
# 端到端编排
# ---------------------------------------------------------------------------

RULE_TEXT = [
    "全量资料必须同时给出额定量 quota 与预留量 reserved；日常增量只写载荷中实际出现的列，"
    "或用 clears 明确清空旧预留；缺列与显式清空严格区分。",
    "采用键为批号版次 seq、实际列、覆盖分区：按批号升序折叠，未覆盖分区不写，"
    "载荷缺列不写；物理到达顺序（本例为倒序 03→02→01）不决定采用结果。",
    "只有 mode=full、manifest_complete 且覆盖分区集合等于已知分区全集的可证齐全全量，"
    "才能把缺失列解释为缺省（quota/reserved 缺省 0）；半份全量与增量的缺列保留旧值。",
    "派生可用量 available = quota - coalesce(reserved, 0) 在 atomic 事务内与父列同版本重算；"
    "投影记录父列采用批号，并由 SQL 从 cell_adoption 最新版次逐分区对账。",
    "三批资料中仅 PC-20261208-03 对 P2 的 reserved 一列执行显式清空；"
    "其余批次不产生任何清空。",
    "重放从主库 batch 落地原始记录重建全新 SQLite 库，业务表指纹必须一致；"
    "正序/倒序到达的规范投影签名也必须一致。",
]


def _environment() -> dict[str, str]:
    try:
        from importlib.metadata import version

        sqlite_utils_version = version("sqlite-utils")
    except Exception:  # pragma: no cover - 环境兜底
        sqlite_utils_version = getattr(sqlite_utils, "__version__", "unknown")
    return {
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "sqlite_utils": sqlite_utils_version,
        "import_style": "import sqlite_utils / from sqlite_utils import Database（普通导入）",
    }


def run_all(
    data_dir: Path | str = DATA_DIR,
    output_dir: Path | str = OUTPUT_DIR,
) -> dict[str, Any]:
    data_dir = Path(data_dir)
    output_dir = Path(output_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    version_batches = build_batches()
    write_source_materials(data_dir, version_batches)
    feed = load_source_batches(data_dir)
    if [batch.seq for batch in feed] != [3, 2, 1]:
        raise RuntimeError("资料加载后不是预期的三批倒序 [03,02,01]")

    db_path = output_dir / "workstation_ledger.db"
    if db_path.exists():
        db_path.unlink()
    db = Database(str(db_path))
    result = run_pipeline(feed, db, scope="canonical")
    canonical_fingerprint = fingerprint(db)
    reverse_signature = projection_signature(db)

    chronological = chronological_feed(version_batches)
    memory_db = Database(memory=True)
    run_pipeline(chronological, memory_db, scope="chronological")
    chronological_signature = projection_signature(memory_db)
    order_consistent = reverse_signature == chronological_signature
    memory_db.close()

    replay_path = output_dir / "replay_workstation_ledger.db"
    if replay_path.exists():
        replay_path.unlink()
    replay_db = Database(str(replay_path))
    landed_feed = batches_from_db(db)
    run_pipeline(landed_feed, replay_db, scope="replay")
    replay_fingerprint = fingerprint(replay_db)
    replay_consistent = canonical_fingerprint == replay_fingerprint
    replay_db.close()
    db.close()

    buggy_contrast = naive_buggy_contrast(version_batches)

    report = {
        "question_id": "GSB1109-PERSONAL-62850",
        "baseline_date": "2026-12-08",
        "environment": _environment(),
        "rules": RULE_TEXT,
        "known_partitions": [
            {"code": partition, "label": PARTITION_LABELS[partition]}
            for partition in KNOWN_PARTITIONS
        ],
        "source_material_dir": str(data_dir),
        "source_files": [path.name for path in sorted(data_dir.glob("PC-*.json"))],
        "reverse_feed": [
            {**asdict(batch), "actual_columns": batch.actual_columns()} for batch in feed
        ],
        "arrival_trace": result["arrival_trace"],
        "adoption_steps": result["steps"],
        "cell_versions": result["decisions"],
        "final_state": result["final_states"],
        "reconciliation": {
            "records": result["reconciliation"],
            "all_matched": result["all_matched"],
        },
        "order_independence": {
            "consistent": order_consistent,
            "reverse_signature": reverse_signature,
            "chronological_signature": chronological_signature,
        },
        "replay": {
            "consistent": replay_consistent,
            "canonical_fingerprint": canonical_fingerprint,
            "replay_fingerprint": replay_fingerprint,
            "compared_tables": list(FINGERPRINT_TABLES),
            "replay_source": "canonical 库 batch 表落地的原始批次记录",
        },
        "buggy_contrast": buggy_contrast,
        "artifacts": {
            "database": str(db_path),
            "replay_database": str(replay_path),
            "report_markdown": str(output_dir / "report.md"),
            "report_json": str(output_dir / "report.json"),
        },
    }

    report_json_path = output_dir / "report.json"
    report_md_path = output_dir / "report.md"
    report_json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report_md_path.write_text(render_markdown(report), encoding="utf-8")

    if not (
        result["all_matched"] and replay_consistent and order_consistent
    ):
        raise ReconciliationError(
            "端到端校验未通过：对账/重放/顺序一致性存在失败，详见 report.json"
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=str(DATA_DIR), help="三批资料 JSON 目录")
    parser.add_argument("--output-dir", default=str(OUTPUT_DIR), help="报告与台账输出目录")
    args = parser.parse_args(argv)
    report = run_all(data_dir=args.data_dir, output_dir=args.output_dir)
    print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
