"""并行分片复算引擎。

数据流::

    数据集
      └─ version_view（按报表截止时刻裁剪）
           └─ plan_*_shards（分片位置可换：station / round_robin / hash /
                            pair_split / pair_together）
                └─ joblib.Parallel(delayed(process_shard))
                     ├─ consume='list'                → 有序结果列表
                     └─ consume='generator_unordered'   → 完成序生成器
           └─ reduce_report（键控合并跨分片事实 → 资格判定 → 日报/名单/溯源）

确定性保证：

1. 分片任务只返回原始事实行，不做任何去重或计数；跨站重复登记在消费端
   按 ``(stat_date, member_id)`` 全局合并。
2. 归并使用字典键 + 排序后的引用列表，与分片数、进程数、结果到达顺序无关。
3. 所有输出行在落盘/指纹前按稳定键排序；指纹基于规范化 JSON。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
from joblib import Parallel, delayed

from .dataio import version_view

DRILL_MEMBER_ID = "M-1001"
DRILL_DAY = "2025-07-03"
BOUNDARY_DAY = "2025-07-02"
DRILL_SPLIT_REG_NOS = ("REG-0703-1001-A", "REG-0703-1001-B")
DRILL_APPROVAL_ID = "APR-20250812-M1001-REVOKE"
DRILL_ONLY_SERVICE_ID = "SVC-0703-1001-A"

#: 主复算使用的“新 Joblib 并行设置”：loky 进程后端、2 进程、按站分 2 片，
#: 恰好把演练成员 7 月 3 日的两站记录分到两个并行分片。
DEFAULT_PRIMARY_CONFIG: dict[str, Any] = {
    "name": "primary_joblib_loky_n2_station_shards",
    "engine": "joblib",
    "backend": "loky",
    "n_jobs": 2,
    "n_shards": 2,
    "strategy": "station",
    "consume": "list",
    "delay": False,
    "seed": 0,
}

#: 不变性矩阵：覆盖串行基线、n_jobs=1/2/3/4、不同分片策略与消费入口，
#: 其中两个配置在 worker 内加入按分片变化的延迟，强制改变分片完成先后。
DEFAULT_MATRIX_CONFIGS: list[dict[str, Any]] = [
    {"name": "serial_direct_reference", "engine": "serial_direct"},
    {
        "name": "joblib_n1_station2_list",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 1,
        "n_shards": 2,
        "strategy": "station",
        "consume": "list",
        "delay": False,
        "seed": 0,
    },
    {
        "name": "joblib_n2_station2_list_primary",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 2,
        "n_shards": 2,
        "strategy": "station",
        "consume": "list",
        "delay": False,
        "seed": 0,
    },
    {
        "name": "joblib_n4_roundrobin4_list",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 4,
        "n_shards": 4,
        "strategy": "round_robin",
        "consume": "list",
        "delay": False,
        "seed": 0,
    },
    {
        "name": "joblib_n2_hash4_unordered_delay",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 2,
        "n_shards": 4,
        "strategy": "hash",
        "consume": "generator_unordered",
        "delay": True,
        "seed": 7,
    },
    {
        "name": "joblib_n3_pair_split2_unordered_delay",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 3,
        "n_shards": 2,
        "strategy": "pair_split",
        "consume": "generator_unordered",
        "delay": True,
        "seed": 0,
    },
    {
        "name": "joblib_n2_pair_together2_list",
        "engine": "joblib",
        "backend": "loky",
        "n_jobs": 2,
        "n_shards": 2,
        "strategy": "pair_together",
        "consume": "list",
        "delay": False,
        "seed": 0,
    },
]


# ---------------------------------------------------------------------------
# 规范化与指纹
# ---------------------------------------------------------------------------

def canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint(obj: Any) -> str:
    """对任意可 JSON 化结果计算稳定 SHA-256 指纹。"""
    return sha256_text(canonical_json(obj))


# ---------------------------------------------------------------------------
# 分片规划（全部在父进程完成，纯函数、确定性）
# ---------------------------------------------------------------------------

def _stable_bucket(key: str, n_shards: int, seed: int = 0) -> int:
    digest = hashlib.sha256(f"{seed}|{key}".encode("utf-8")).hexdigest()
    return int(digest[:16], 16) % n_shards


def plan_registration_shards(
    registrations: list[dict[str, str]],
    n_shards: int,
    strategy: str = "station",
    seed: int = 0,
) -> list[list[dict[str, str]]]:
    """把版本可见的有效登记划分成 ``n_shards`` 个分片。

    支持的分片位置策略：

    * ``station``：按排序后的站号映射到分片（默认 2 站 2 片时，
      ST-01 与 ST-02 必然分居两片，复现演练叙述）。
    * ``round_robin``：按登记发生号排序后轮询。
    * ``hash``：登记发生号的稳定哈希取模（受 ``seed`` 影响换位置）。
    * ``pair_split``：强制演练成员 7 月 3 日的两站记录分居 0/1 片。
    * ``pair_together``：强制上述两条记录落入同一片（验证合并不依赖拆分）。

    返回列表长度恒为 ``n_shards``（允许空片），下标即分片号。
    """
    n_shards = max(1, int(n_shards))
    shards: list[list[dict[str, str]]] = [[] for _ in range(n_shards)]
    ordered = sorted(registrations, key=lambda row: row["registration_no"])

    if strategy == "round_robin":
        for index, row in enumerate(ordered):
            shards[index % n_shards].append(row)
    elif strategy == "station":
        stations = sorted({row["station_id"] for row in ordered})
        station_bucket = {station: index % n_shards for index, station in enumerate(stations)}
        for row in ordered:
            shards[station_bucket[row["station_id"]]].append(row)
    elif strategy == "hash":
        for row in ordered:
            shards[_stable_bucket(row["registration_no"], n_shards, seed)].append(row)
    elif strategy in ("pair_split", "pair_together"):
        pair_rows = [
            row for row in ordered if row["registration_no"] in DRILL_SPLIT_REG_NOS
        ]
        other_rows = [
            row for row in ordered if row["registration_no"] not in DRILL_SPLIT_REG_NOS
        ]
        if strategy == "pair_split" and n_shards >= 2:
            forced = {DRILL_SPLIT_REG_NOS[0]: 0, DRILL_SPLIT_REG_NOS[1]: 1}
        else:
            forced = {number: 0 for number in DRILL_SPLIT_REG_NOS}
        for row in pair_rows:
            shards[forced[row["registration_no"]] % n_shards].append(row)
        for index, row in enumerate(other_rows):
            shards[(index + 1) % n_shards].append(row)
    else:
        raise ValueError(f"未知分片策略: {strategy!r}")
    return shards


def plan_service_shards(
    services: list[dict[str, str]], n_shards: int
) -> list[list[dict[str, str]]]:
    """服务回执按服务号排序后轮询分片，与登记分片号对齐。"""
    n_shards = max(1, int(n_shards))
    shards: list[list[dict[str, str]]] = [[] for _ in range(n_shards)]
    ordered = sorted(services, key=lambda row: row["service_id"])
    for index, row in enumerate(ordered):
        shards[index % n_shards].append(row)
    return shards


# ---------------------------------------------------------------------------
# Joblib 分片任务（模块级函数，可被 loky 序列化）
# ---------------------------------------------------------------------------

def process_shard(
    shard_id: int,
    registration_rows: list[dict[str, str]],
    service_rows: list[dict[str, str]],
    delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """单个并行分片的映射任务：原样回传本分片的事实行。

    不在 worker 内做成员去重或覆盖率计数——跨分片事实必须由消费端
    统一合并，才能保证“两站两条登记落在两个分片”时仍计一人。
    """
    if delay_seconds and delay_seconds > 0:
        time.sleep(float(delay_seconds))
    return {
        "shard_id": int(shard_id),
        "worker_pid": os.getpid(),
        "registration_facts": [dict(row) for row in registration_rows],
        "service_facts": [dict(row) for row in service_rows],
    }


def _shard_delays(config: dict[str, Any], n_shards: int) -> list[float]:
    explicit = config.get("delays")
    if isinstance(explicit, list):
        return [float(value) for value in explicit] + [0.0] * max(0, n_shards - len(explicit))
    if config.get("delay"):
        return [0.02 + 0.05 * ((shard_id * 5 + 1) % max(1, n_shards))
                for shard_id in range(n_shards)]
    return [0.0 for _ in range(n_shards)]


def consume_shards(
    view: dict[str, Any], config: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """用仓库自带的 Joblib 并行结果消费入口执行分片映射并收回分片结果。

    返回按 ``shard_id`` 排序的分片载荷列表（排序仅用于日志与溯源，
    归并本身不依赖顺序）以及分片元信息。
    """
    n_shards = int(config.get("n_shards", 2))
    strategy = str(config.get("strategy", "station"))
    seed = int(config.get("seed", 0))
    registration_shards = plan_registration_shards(
        view["registrations"], n_shards, strategy, seed
    )
    service_shards = plan_service_shards(view["service_receipts"], n_shards)
    delays = _shard_delays(config, len(registration_shards))

    tasks = [
        delayed(process_shard)(
            shard_id,
            registration_shards[shard_id],
            service_shards[shard_id],
            delays[shard_id],
        )
        for shard_id in range(len(registration_shards))
    ]

    arrival_order: list[int] = []
    if config.get("engine", "joblib") == "serial_direct":
        payloads = [
            process_shard(
                shard_id,
                registration_shards[shard_id],
                service_shards[shard_id],
                0.0,
            )
            for shard_id in range(len(registration_shards))
        ]
        consume_mode = "in_process_direct"
        arrival_order = [payload["shard_id"] for payload in payloads]
    elif config.get("consume", "list") == "generator_unordered":
        # 仓库已有消费入口的“完成即产出”模式：到达顺序可能与分片号不同，
        # 归并端按键合并，故结果不受完成先后影响。
        parallel = Parallel(
            n_jobs=int(config.get("n_jobs", 2)),
            backend=str(config.get("backend", "loky")),
            return_as="generator_unordered",
            verbose=0,
        )
        payloads = list(parallel(tasks))
        consume_mode = "generator_unordered"
        arrival_order = [payload["shard_id"] for payload in payloads]
    else:
        parallel = Parallel(
            n_jobs=int(config.get("n_jobs", 2)),
            backend=str(config.get("backend", "loky")),
            return_as="list",
            verbose=0,
        )
        payloads = list(parallel(tasks))
        consume_mode = "list_ordered"
        arrival_order = [payload["shard_id"] for payload in payloads]

    payloads.sort(key=lambda payload: payload["shard_id"])

    placement = [
        {
            "shard_id": shard_id,
            "registration_nos": [row["registration_no"] for row in registration_shards[shard_id]],
            "service_ids": [row["service_id"] for row in service_shards[shard_id]],
        }
        for shard_id in range(len(registration_shards))
    ]
    meta = {
        "config_name": config.get("name", ""),
        "engine": config.get("engine", "joblib"),
        "backend": config.get("backend", "loky") if config.get("engine") != "serial_direct" else "in_process",
        "n_jobs": config.get("n_jobs", 1 if config.get("engine") == "serial_direct" else 2),
        "n_shards": len(registration_shards),
        "strategy": strategy,
        "seed": seed,
        "consume": consume_mode,
        "arrival_order": arrival_order,
        "delay_enabled": bool(config.get("delay")),
        "shard_placement": placement,
        "worker_pids": sorted({payload["worker_pid"] for payload in payloads}),
    }
    return payloads, meta


# ---------------------------------------------------------------------------
# 资格判定与确定性归约
# ---------------------------------------------------------------------------

def active_rule(rules: list[dict[str, str]], day: str) -> dict[str, str] | None:
    """选择统计日当天适用、且已在版本截止前公布的最新规则。

    适用条件 ``applicable_from <= day``；多条命中时按适用日、公布时刻、
    规则号取最大，保证唯一确定。
    """
    applicable = [rule for rule in rules if rule["applicable_from"] <= day]
    if not applicable:
        return None
    return max(
        applicable,
        key=lambda rule: (
            rule["applicable_from"],
            rule["published_at"],
            rule["rule_id"],
        ),
    )


def deciding_approval(
    approvals: list[dict[str, str]], member_id: str, day: str
) -> dict[str, str] | None:
    """取该成员在统计日已生效的最新审批记录。

    资格变化的日期以审批记录所载 ``effective_date`` 为准（而非更正资料的
    入档时刻）；审批是否对当前报表版本可见则由 ``archived_at`` 截止过滤
    在 ``version_view`` 中完成。
    """
    applicable = [
        approval
        for approval in approvals
        if approval["member_id"] == member_id
        and approval["effective_date"] <= day
    ]
    if not applicable:
        return None
    return max(
        applicable,
        key=lambda approval: (
            approval["effective_date"],
            approval["approved_at"],
            approval["approval_id"],
        ),
    )


def _coverage_rate(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


@dataclass
class Report:
    version: dict[str, Any]
    config: dict[str, Any]
    shard_meta: dict[str, Any]
    daily: list[dict[str, Any]] = field(default_factory=list)
    member_cells: list[dict[str, Any]] = field(default_factory=list)
    source_days: list[dict[str, Any]] = field(default_factory=list)

    def fingerprints(self) -> dict[str, str]:
        return fingerprint_report(self)


def fingerprint_report(report: Report) -> dict[str, str]:
    """三份产物各自的稳定指纹：覆盖率表、成员名单、来源记录。"""
    return {
        "coverage_by_day": fingerprint(report.daily),
        "member_cells": fingerprint(report.member_cells),
        "source_records": fingerprint(report.source_days),
    }


def reduce_report(
    view: dict[str, Any],
    payloads: list[dict[str, Any]],
    shard_meta: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> Report:
    """消费分片载荷并完成全局去重、资格判定与报表组装。"""
    version = view["version"]

    # key=(stat_date, member_id) -> 合并后的登记/服务来源引用
    cells: dict[tuple[str, str], dict[str, Any]] = {}

    def cell_for(day: str, member_id: str) -> dict[str, Any]:
        key = (day, member_id)
        cell = cells.get(key)
        if cell is None:
            cell = {
                "stat_date": day,
                "member_id": member_id,
                "registration_refs": [],
                "service_refs": [],
            }
            cells[key] = cell
        return cell

    for payload in payloads:
        for row in payload["registration_facts"]:
            cell = cell_for(row["stat_date"], row["member_id"])
            cell["registration_refs"].append(
                {
                    "registration_no": row["registration_no"],
                    "business_key": row["business_key"],
                    "station_id": row["station_id"],
                    "archived_at": row["archived_at"],
                    "status": row["status"],
                }
            )
        for row in payload["service_facts"]:
            cell = cell_for(row["service_date"], row["member_id"])
            cell["service_refs"].append(
                {
                    "service_id": row["service_id"],
                    "receipt_no": row["receipt_no"],
                    "station_id": row["station_id"],
                    "issued_at": row["issued_at"],
                    "archived_at": row["archived_at"],
                }
            )

    for cell in cells.values():
        cell["registration_refs"].sort(key=lambda ref: ref["registration_no"])
        cell["service_refs"].sort(key=lambda ref: ref["service_id"])

    days = sorted(
        {
            row["stat_date"]
            for payload in payloads
            for row in payload["registration_facts"]
        }
    )

    daily_rows: list[dict[str, Any]] = []
    member_rows: list[dict[str, Any]] = []
    source_days: list[dict[str, Any]] = []

    for day in days:
        day_cells = [
            cell
            for cell in cells.values()
            if cell["stat_date"] == day and cell["registration_refs"]
        ]
        member_ids = sorted(cell["member_id"] for cell in day_cells)

        denominator_members: list[str] = []
        numerator_members: list[str] = []

        for member_id in member_ids:
            cell = cells[(day, member_id)]
            rule = active_rule(view["rules"], day)
            approval = deciding_approval(view["approvals"], member_id, day)

            rule_eligible = (
                rule is not None and rule["eligibility_basis"] == "valid_registration"
            )
            revoked = (
                approval is not None
                and approval["change_type"] == "revoke_eligibility"
            )
            eligible = bool(rule_eligible and not revoked)
            has_service = bool(cell["service_refs"])
            in_numerator = eligible and has_service

            if eligible:
                denominator_members.append(member_id)
            if in_numerator:
                numerator_members.append(member_id)

            if not rule_eligible:
                decision = "no_applicable_rule"
            elif revoked:
                decision = "revoked_by_approval"
            elif has_service:
                decision = "eligible_served"
            else:
                decision = "eligible_no_service"

            member_rows.append(
                {
                    "version_id": version["version_id"],
                    "stat_date": day,
                    "member_id": member_id,
                    "in_sample": True,
                    "eligible": eligible,
                    "in_denominator": eligible,
                    "has_service": has_service,
                    "in_numerator": in_numerator,
                    "stations": sorted(
                        {ref["station_id"] for ref in cell["registration_refs"]}
                    ),
                    "registration_count": len(cell["registration_refs"]),
                    "service_count": len(cell["service_refs"]),
                    "registration_refs": cell["registration_refs"],
                    "service_refs": cell["service_refs"],
                    "eligibility_rule_id": rule["rule_id"] if rule else None,
                    "approval_id": approval["approval_id"] if approval else None,
                    "decision": decision,
                }
            )

        denominator = len(denominator_members)
        numerator = len(numerator_members)
        rate = _coverage_rate(numerator, denominator)
        daily_rows.append(
            {
                "version_id": version["version_id"],
                "label_zh": version["label_zh"],
                "stat_date": day,
                "cutoff_at": version["cutoff_at"],
                "denominator": denominator,
                "numerator": numerator,
                "coverage_rate": rate,
                "coverage_rate_text": f"{rate:.2%}" if rate is not None else "—",
                "denominator_members": denominator_members,
                "numerator_members": numerator_members,
            }
        )

        source_days.append(
            {
                "version_id": version["version_id"],
                "stat_date": day,
                "cutoff_at": version["cutoff_at"],
                "input_registrations": sorted(
                    [row for row in view["registrations"] if row["stat_date"] == day],
                    key=lambda row: row["registration_no"],
                ),
                "input_service_receipts": sorted(
                    [
                        row
                        for row in view["service_receipts"]
                        if row["service_date"] == day
                    ],
                    key=lambda row: row["service_id"],
                ),
                "visible_eligibility_rules": sorted(
                    [rule["rule_id"] for rule in view["rules"]]
                ),
                "visible_approval_records": sorted(
                    [approval["approval_id"] for approval in view["approvals"]]
                ),
                "member_decisions": [
                    {
                        "member_id": row["member_id"],
                        "eligible": row["eligible"],
                        "in_denominator": row["in_denominator"],
                        "in_numerator": row["in_numerator"],
                        "decision": row["decision"],
                        "eligibility_rule_id": row["eligibility_rule_id"],
                        "approval_id": row["approval_id"],
                        "registration_nos": [
                            ref["registration_no"] for ref in row["registration_refs"]
                        ],
                        "service_ids": [
                            ref["service_id"] for ref in row["service_refs"]
                        ],
                    }
                    for row in member_rows
                    if row["stat_date"] == day
                ],
            }
        )

    member_rows.sort(key=lambda row: (row["stat_date"], row["member_id"]))
    source_days.sort(key=lambda row: row["stat_date"])

    return Report(
        version=version,
        config=config or {},
        shard_meta=shard_meta,
        daily=daily_rows,
        member_cells=member_rows,
        source_days=source_days,
    )


def run_report(
    dataset: dict[str, Any],
    version: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> Report:
    """按给定并行配置复算一个报表版本。"""
    config = dict(config or DEFAULT_PRIMARY_CONFIG)
    view = version_view(dataset, version)
    payloads, shard_meta = consume_shards(view, config)
    return reduce_report(view, payloads, shard_meta, config)


def compute_report_serial(
    dataset: dict[str, Any], version: dict[str, Any]
) -> Report:
    """不经 Joblib 的直接归并基线（“原样复算”的对照基准）。"""
    view = version_view(dataset, version)
    payload = {
        "shard_id": 0,
        "worker_pid": os.getpid(),
        "registration_facts": list(view["registrations"]),
        "service_facts": list(view["service_receipts"]),
    }
    meta = {
        "config_name": "serial_direct_reference",
        "engine": "serial_direct",
        "backend": "in_process",
        "n_jobs": 1,
        "n_shards": 1,
        "strategy": "all",
        "seed": 0,
        "consume": "single_payload",
        "delay_enabled": False,
        "shard_placement": [
            {
                "shard_id": 0,
                "registration_nos": [
                    row["registration_no"] for row in view["registrations"]
                ],
                "service_ids": [row["service_id"] for row in view["service_receipts"]],
            }
        ],
        "worker_pids": [os.getpid()],
    }
    return reduce_report(view, [payload], meta, dict(DEFAULT_MATRIX_CONFIGS[0]))


# ---------------------------------------------------------------------------
# 两版对比
# ---------------------------------------------------------------------------

def _cell_index(report: Report) -> dict[tuple[str, str], dict[str, Any]]:
    return {(row["stat_date"], row["member_id"]): row for row in report.member_cells}


def build_comparison(
    july_report: Report, august_report: Report
) -> dict[str, Any]:
    """构建 7 月签发版 vs 8 月更正版的逐日与逐成员变化对照。"""
    july_daily = {row["stat_date"]: row for row in july_report.daily}
    aug_daily = {row["stat_date"]: row for row in august_report.daily}
    july_cells = _cell_index(july_report)
    aug_cells = _cell_index(august_report)

    days = sorted(set(july_daily) | set(aug_daily))
    day_rows: list[dict[str, Any]] = []

    for day in days:
        jd = july_daily.get(day)
        ad = aug_daily.get(day)
        j_denom = set(jd["denominator_members"]) if jd else set()
        j_num = set(jd["numerator_members"]) if jd else set()
        a_denom = set(ad["denominator_members"]) if ad else set()
        a_num = set(ad["numerator_members"]) if ad else set()

        j_rate = jd["coverage_rate"] if jd else None
        a_rate = ad["coverage_rate"] if ad else None
        day_rows.append(
            {
                "stat_date": day,
                "july_denominator": len(j_denom),
                "july_numerator": len(j_num),
                "july_rate": j_rate,
                "july_rate_text": f"{j_rate:.2%}" if j_rate is not None else "—",
                "august_denominator": len(a_denom),
                "august_numerator": len(a_num),
                "august_rate": a_rate,
                "august_rate_text": f"{a_rate:.2%}" if a_rate is not None else "—",
                "delta_denominator": len(a_denom) - len(j_denom),
                "delta_numerator": len(a_num) - len(j_num),
                "delta_rate_pp": round((a_rate - j_rate) * 100, 2)
                if j_rate is not None and a_rate is not None
                else None,
                "removed_from_denominator": sorted(j_denom - a_denom),
                "added_to_denominator": sorted(a_denom - j_denom),
                "removed_from_numerator": sorted(j_num - a_num),
                "added_to_numerator": sorted(a_num - j_num),
            }
        )

    member_keys = sorted(set(july_cells) | set(aug_cells))
    member_rows: list[dict[str, Any]] = []
    changed_rows: list[dict[str, Any]] = []

    for key in member_keys:
        day, member_id = key
        jc = july_cells.get(key)
        ac = aug_cells.get(key)

        def flat(cell: dict[str, Any] | None, prefix: str) -> dict[str, Any]:
            if cell is None:
                return {
                    f"{prefix}_present": False,
                    f"{prefix}_eligible": None,
                    f"{prefix}_in_denominator": False,
                    f"{prefix}_in_numerator": False,
                    f"{prefix}_decision": "not_sampled_at_cutoff",
                    f"{prefix}_approval_id": None,
                    f"{prefix}_registration_nos": "",
                    f"{prefix}_service_ids": "",
                }
            return {
                f"{prefix}_present": True,
                f"{prefix}_eligible": cell["eligible"],
                f"{prefix}_in_denominator": cell["in_denominator"],
                f"{prefix}_in_numerator": cell["in_numerator"],
                f"{prefix}_decision": cell["decision"],
                f"{prefix}_approval_id": cell["approval_id"],
                f"{prefix}_registration_nos": ";".join(
                    ref["registration_no"] for ref in cell["registration_refs"]
                ),
                f"{prefix}_service_ids": ";".join(
                    ref["service_id"] for ref in cell["service_refs"]
                ),
            }

        row: dict[str, Any] = {"stat_date": day, "member_id": member_id}
        row.update(flat(jc, "july"))
        row.update(flat(ac, "august"))

        if jc is None and ac is not None:
            late = any(
                ref["archived_at"] > july_report.version["cutoff_at"]
                for ref in ac["registration_refs"]
            )
            change_type = (
                "added_sample_late_archived_registration"
                if late
                else "added_sample"
            )
        elif jc is not None and ac is None:
            change_type = "removed_sample"
        elif jc["in_denominator"] and not ac["in_denominator"]:
            if ac["approval_id"]:
                change_type = "removed_from_denominator_by_approval_correction"
            else:
                change_type = "removed_from_denominator"
        elif not jc["in_denominator"] and ac["in_denominator"]:
            change_type = "added_to_denominator"
        elif jc["in_numerator"] != ac["in_numerator"]:
            change_type = "numerator_role_changed"
        else:
            change_type = "unchanged"

        row["change_type"] = change_type
        member_rows.append(row)
        if change_type != "unchanged":
            changed_rows.append(row)

    return {
        "july_version_id": july_report.version["version_id"],
        "august_version_id": august_report.version["version_id"],
        "daily_comparison": day_rows,
        "member_comparison": member_rows,
        "member_changes": changed_rows,
    }


# ---------------------------------------------------------------------------
# 不变性矩阵
# ---------------------------------------------------------------------------

def run_matrix(
    dataset: dict[str, Any],
    versions: list[dict[str, Any]],
    configs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在多种并行设置下复算两个版本，比对覆盖率/名单/来源指纹。"""
    configs = list(configs or DEFAULT_MATRIX_CONFIGS)
    matrix: dict[str, Any] = {
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "joblib_version": joblib.__version__,
        "joblib_file": str(Path(joblib.__file__).resolve()),
        "configs": [config["name"] for config in configs],
        "versions": {},
        "all_consistent": True,
    }

    for version in versions:
        reference = compute_report_serial(dataset, version)
        reference_fingerprints = reference.fingerprints()
        version_entry: dict[str, Any] = {
            "version_id": version["version_id"],
            "reference": {
                "config_name": "serial_direct_reference",
                "fingerprints": reference_fingerprints,
                "coverage_snapshot": [
                    {
                        "stat_date": row["stat_date"],
                        "denominator": row["denominator"],
                        "numerator": row["numerator"],
                        "coverage_rate": row["coverage_rate"],
                    }
                    for row in reference.daily
                ],
            },
            "runs": [],
            "all_consistent": True,
        }

        for config in configs:
            if config.get("engine") == "serial_direct":
                report = reference
                fingerprints = reference_fingerprints
            else:
                report = run_report(dataset, version, config)
                fingerprints = report.fingerprints()
            matches = fingerprints == reference_fingerprints
            version_entry["runs"].append(
                {
                    "config_name": config["name"],
                    "config": _jsonable_config(config),
                    "fingerprints": fingerprints,
                    "matches_serial_reference": matches,
                    "coverage_snapshot": [
                        {
                            "stat_date": row["stat_date"],
                            "denominator": row["denominator"],
                            "numerator": row["numerator"],
                            "coverage_rate": row["coverage_rate"],
                        }
                        for row in report.daily
                    ],
                    "shard_meta": {
                        key: value
                        for key, value in report.shard_meta.items()
                        if key != "shard_placement"
                    },
                }
            )
            if not matches:
                version_entry["all_consistent"] = False
                matrix["all_consistent"] = False

        matrix["versions"][version["version_id"]] = version_entry

    return matrix


def _jsonable_config(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != "delays"}


# ---------------------------------------------------------------------------
# 演练场景断言
# ---------------------------------------------------------------------------

def _daily_row(report: Report, day: str) -> dict[str, Any] | None:
    return next((row for row in report.daily if row["stat_date"] == day), None)


def _member_row(
    report: Report, day: str, member_id: str
) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in report.member_cells
            if row["stat_date"] == day and row["member_id"] == member_id
        ),
        None,
    )


def evaluate_drill(
    july_report: Report,
    august_report: Report,
    comparison: dict[str, Any],
    matrix: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """把任务叙述中的关键事实转成可机读、可断言的检查项。"""
    checks: list[dict[str, Any]] = []

    def add(check_id: str, description: str, actual: Any, expected: Any, ok: bool) -> None:
        checks.append(
            {
                "check_id": check_id,
                "description_zh": description,
                "actual": actual,
                "expected": expected,
                "passed": bool(ok),
            }
        )

    j_day = _daily_row(july_report, DRILL_DAY)
    a_day = _daily_row(august_report, DRILL_DAY)
    j_member = _member_row(july_report, DRILL_DAY, DRILL_MEMBER_ID)
    a_member = _member_row(august_report, DRILL_DAY, DRILL_MEMBER_ID)
    j_boundary = _member_row(july_report, BOUNDARY_DAY, DRILL_MEMBER_ID)
    a_boundary = _member_row(august_report, BOUNDARY_DAY, DRILL_MEMBER_ID)

    add(
        "july_0703_cell",
        "7月签发版 2025-07-03 格为 分母4、分子3、覆盖率75.00%",
        None if j_day is None else {
            "denominator": j_day["denominator"],
            "numerator": j_day["numerator"],
            "coverage_rate": j_day["coverage_rate"],
        },
        {"denominator": 4, "numerator": 3, "coverage_rate": 0.75},
        j_day is not None
        and j_day["denominator"] == 4
        and j_day["numerator"] == 3
        and j_day["coverage_rate"] == 0.75,
    )

    add(
        "july_drill_member_qualified_served",
        "7月签发版中 M-1001 在 7月3日 为合格且服务过的成员",
        None if j_member is None else {
            "eligible": j_member["eligible"],
            "in_denominator": j_member["in_denominator"],
            "in_numerator": j_member["in_numerator"],
            "stations": j_member["stations"],
            "registration_nos": [
                ref["registration_no"] for ref in j_member["registration_refs"]
            ],
            "service_ids": [ref["service_id"] for ref in j_member["service_refs"]],
        },
        {
            "eligible": True,
            "in_denominator": True,
            "in_numerator": True,
            "stations": ["ST-01", "ST-02"],
            "registration_nos": list(DRILL_SPLIT_REG_NOS),
            "service_ids": [DRILL_ONLY_SERVICE_ID],
        },
        j_member is not None
        and j_member["eligible"] is True
        and j_member["in_denominator"] is True
        and j_member["in_numerator"] is True
        and j_member["stations"] == ["ST-01", "ST-02"]
        and [ref["registration_no"] for ref in j_member["registration_refs"]]
        == list(DRILL_SPLIT_REG_NOS)
        and [ref["service_id"] for ref in j_member["service_refs"]]
        == [DRILL_ONLY_SERVICE_ID],
    )

    add(
        "august_0703_cell_removes_member_both",
        "8月更正版 2025-07-03 格为 分母3、分子2、覆盖率66.67%，M-1001 同时移出分子与分母",
        None if a_day is None or a_member is None else {
            "denominator": a_day["denominator"],
            "numerator": a_day["numerator"],
            "coverage_rate": a_day["coverage_rate"],
            "member_eligible": a_member["eligible"],
            "member_in_denominator": a_member["in_denominator"],
            "member_in_numerator": a_member["in_numerator"],
            "approval_id": a_member["approval_id"],
            "decision": a_member["decision"],
        },
        {
            "denominator": 3,
            "numerator": 2,
            "coverage_rate": 0.666667,
            "member_eligible": False,
            "member_in_denominator": False,
            "member_in_numerator": False,
            "approval_id": DRILL_APPROVAL_ID,
            "decision": "revoked_by_approval",
        },
        a_day is not None
        and a_day["denominator"] == 3
        and a_day["numerator"] == 2
        and a_day["coverage_rate"] == 0.666667
        and a_member is not None
        and a_member["eligible"] is False
        and a_member["in_denominator"] is False
        and a_member["in_numerator"] is False
        and a_member["approval_id"] == DRILL_APPROVAL_ID
        and a_member["decision"] == "revoked_by_approval",
    )

    add(
        "boundary_0702_still_participates_july",
        "7月签发版 M-1001 的 2025-07-02 登记仍参与（合格且有服务）",
        None if j_boundary is None else {
            "in_denominator": j_boundary["in_denominator"],
            "in_numerator": j_boundary["in_numerator"],
            "registration_nos": [
                ref["registration_no"] for ref in j_boundary["registration_refs"]
            ],
        },
        {"in_denominator": True, "in_numerator": True,
         "registration_nos": ["REG-0702-1001-B"]},
        j_boundary is not None
        and j_boundary["in_denominator"] is True
        and j_boundary["in_numerator"] is True
        and [ref["registration_no"] for ref in j_boundary["registration_refs"]]
        == ["REG-0702-1001-B"],
    )

    add(
        "boundary_0702_still_participates_august",
        "8月更正版 M-1001 的 2025-07-02 登记仍参与（撤销生效日为 7月3日）",
        None if a_boundary is None else {
            "in_denominator": a_boundary["in_denominator"],
            "in_numerator": a_boundary["in_numerator"],
            "approval_id": a_boundary["approval_id"],
            "decision": a_boundary["decision"],
        },
        {"in_denominator": True, "in_numerator": True,
         "approval_id": None, "decision": "eligible_served"},
        a_boundary is not None
        and a_boundary["in_denominator"] is True
        and a_boundary["in_numerator"] is True
        and a_boundary["approval_id"] is None
        and a_boundary["decision"] == "eligible_served",
    )

    m1002_july_01 = _member_row(july_report, "2025-07-01", "M-1002")
    add(
        "dual_station_duplicate_counted_once",
        "M-1002 在 7月1日两站的相同有效登记只计一人，且两条来源记录都保留",
        None if m1002_july_01 is None else {
            "member_rows_for_day": sum(
                1
                for row in july_report.member_cells
                if row["stat_date"] == "2025-07-01" and row["member_id"] == "M-1002"
            ),
            "registration_count": m1002_july_01["registration_count"],
            "stations": m1002_july_01["stations"],
            "in_numerator": m1002_july_01["in_numerator"],
            "service_count": m1002_july_01["service_count"],
        },
        {
            "member_rows_for_day": 1,
            "registration_count": 2,
            "stations": ["ST-01", "ST-02"],
            "in_numerator": True,
            "service_count": 2,
        },
        m1002_july_01 is not None
        and m1002_july_01["registration_count"] == 2
        and m1002_july_01["stations"] == ["ST-01", "ST-02"]
        and m1002_july_01["in_numerator"] is True
        and m1002_july_01["service_count"] == 2,
    )

    m1008_july_04 = _member_row(july_report, "2025-07-04", "M-1008")
    m1008_aug_04 = _member_row(august_report, "2025-07-04", "M-1008")
    add(
        "late_archived_registration_cutoff",
        "M-1008 的 7月4日登记 8月3日才入档：7月版不可见，8月版进入分母但无服务",
        {
            "july_present": m1008_july_04 is not None,
            "august_in_denominator": m1008_aug_04["in_denominator"]
            if m1008_aug_04
            else None,
            "august_in_numerator": m1008_aug_04["in_numerator"]
            if m1008_aug_04
            else None,
        },
        {"july_present": False, "august_in_denominator": True,
         "august_in_numerator": False},
        m1008_july_04 is None
        and m1008_aug_04 is not None
        and m1008_aug_04["in_denominator"] is True
        and m1008_aug_04["in_numerator"] is False,
    )

    day_comparison = {row["stat_date"]: row for row in comparison["daily_comparison"]}
    cmp_0703 = day_comparison.get(DRILL_DAY)
    add(
        "comparison_0703_lists_drill_member_change",
        "两版对比表 7月3日 记录 M-1001 同时在移出分母与移出分子名单中",
        None if cmp_0703 is None else {
            "removed_from_denominator": cmp_0703["removed_from_denominator"],
            "removed_from_numerator": cmp_0703["removed_from_numerator"],
            "delta_denominator": cmp_0703["delta_denominator"],
            "delta_numerator": cmp_0703["delta_numerator"],
        },
        {
            "removed_from_denominator": [DRILL_MEMBER_ID],
            "removed_from_numerator": [DRILL_MEMBER_ID],
            "delta_denominator": -1,
            "delta_numerator": -1,
        },
        cmp_0703 is not None
        and cmp_0703["removed_from_denominator"] == [DRILL_MEMBER_ID]
        and cmp_0703["removed_from_numerator"] == [DRILL_MEMBER_ID]
        and cmp_0703["delta_denominator"] == -1
        and cmp_0703["delta_numerator"] == -1,
    )

    cmp_0702 = day_comparison.get(BOUNDARY_DAY)
    add(
        "comparison_0702_unchanged",
        "两版对比表 7月2日 格无成员进出，覆盖率不变",
        None if cmp_0702 is None else {
            "removed_from_denominator": cmp_0702["removed_from_denominator"],
            "added_to_denominator": cmp_0702["added_to_denominator"],
            "july_rate": cmp_0702["july_rate"],
            "august_rate": cmp_0702["august_rate"],
        },
        {
            "removed_from_denominator": [],
            "added_to_denominator": [],
            "july_rate": 2 / 3,
            "august_rate": 2 / 3,
        },
        cmp_0702 is not None
        and cmp_0702["removed_from_denominator"] == []
        and cmp_0702["added_to_denominator"] == []
        and cmp_0702["july_rate"] == round(2 / 3, 6)
        and cmp_0702["august_rate"] == round(2 / 3, 6),
    )

    if matrix is not None:
        add(
            "invariance_matrix_all_configs_identical",
            "所有分片位置/进程数/消费顺序配置下，两版三份产物指纹均与串行基线一致",
            {"all_consistent": matrix["all_consistent"],
             "config_count": len(matrix["configs"])},
            {"all_consistent": True, "config_count": len(DEFAULT_MATRIX_CONFIGS)},
            matrix["all_consistent"] is True
            and len(matrix["configs"]) == len(DEFAULT_MATRIX_CONFIGS),
        )

    return checks
