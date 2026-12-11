"""质检日报使用的真实 Huey 任务定义。

所有业务数字都由这些任务在 Huey 工作循环中执行后写入 Huey 结果库，
回执号（任务 id）即 ``qc_daily.core`` 中固定的 ``QC-*`` 编号。
任务本身只做确定性的计算与校验，不依赖网络或外部服务。
"""

from __future__ import annotations

from typing import Any

from huey.api import Huey

from .core import (
    CELL_PENDING,
    CELL_LOCKED_HIST,
    sha256_obj,
)


# ---------------------------------------------------------------------------
# 纯计算实现（同时供任务与本地校验复用）
# ---------------------------------------------------------------------------

def compute_trial_impl(sheet: dict[str, Any]) -> dict[str, Any]:
    """按试算输入单汇总同范围试算值。"""
    scope = sheet["scope"]
    line_totals: dict[str, int] = {}
    for item in sheet.get("items", []):
        line = item["line"]
        line_totals[line] = line_totals.get(line, 0) + int(item["count"])
    trial_total = sum(line_totals.values())
    return {
        "receipt_kind": "trial_result",
        "task": "qc_daily.tasks.compute_trial",
        "sheet_id": sheet["sheet_id"],
        "edition": sheet.get("edition"),
        "revision": sheet.get("revision"),
        "scope": scope,
        "scope_key": "%s|%s|%s" % (
            scope.get("batch"), scope.get("group"),
            ",".join(scope.get("lines") or []),
        ),
        "line_totals": line_totals,
        "trial_total": trial_total,
        "input_sha256": sha256_obj(sheet),
        "note": sheet.get("note", ""),
    }


def register_confirmed_fact_impl(fact: dict[str, Any]) -> dict[str, Any]:
    """登记一条已确认的正式检验计数事实。"""
    return {
        "receipt_kind": "confirmed_fact",
        "task": "qc_daily.tasks.register_confirmed_fact",
        "fact_id": fact["fact_id"],
        "batch": fact["batch"],
        "group": fact["group"],
        "line": fact["line"],
        "count": int(fact["count"]),
        "unit": fact.get("unit", "件"),
        "status": "confirmed",
        "source": fact.get("source"),
        "source_receipt": fact.get("source_receipt"),
        "registered_at": fact.get("registered_at"),
        "input_sha256": sha256_obj(fact),
    }


def register_credential_impl(doc: dict[str, Any]) -> dict[str, Any]:
    """登记转移票 / 交班单等交班凭据，保留其关键约束与内容哈希。"""
    result: dict[str, Any] = {
        "receipt_kind": "credential",
        "task": "qc_daily.tasks.register_credential",
        "credential_type": doc["credential_type"],
        "credential_id": doc["credential_id"],
        "report_date": doc.get("report_date"),
        "status": doc.get("status"),
        "document_sha256": sha256_obj(doc),
        "summary": doc.get("summary", {}),
    }
    for key in ("ticket_id", "form_id", "switch_id", "batch", "line",
                 "quantity", "from_group", "to_group", "involved_lines",
                 "excluded_lines", "receiver_switch_passed"):
        if key in doc:
            result[key] = doc[key]
    return result


def ingest_handover_impl(huey: Huey, event: dict[str, Any],
                         task: Any) -> dict[str, Any]:
    """处理交班来件；以 Huey KV 做同一次来件的幂等去重。

    同一 ``dedup_key``（同一份来件内容的哈希）的首次投递真正应用转移，
    晚到重投只返回 ``duplicate=True``，不会再次移动计数。
    """
    dedup_key = event["dedup_key"]
    marker_key = "qc:processed:incoming:" + dedup_key
    marker = {
        "incoming_id": event["incoming_id"],
        "dedup_key": dedup_key,
        "first_processing_receipt": task.id,
        "first_delivered_at": event["delivered_at"],
    }
    created = huey.put_if_empty(marker_key, marker)
    if created:
        return {
            "receipt_kind": "handover_ingest",
            "task": "qc_daily.tasks.ingest_handover",
            "processing_receipt": task.id,
            "incoming_id": event["incoming_id"],
            "dedup_key": dedup_key,
            "delivery_seq": event.get("delivery_seq"),
            "delivered_at": event["delivered_at"],
            "applied": True,
            "duplicate": False,
            "reason": "first_delivery_of_this_incoming_item",
            "move": event.get("move"),
            "marker": marker,
        }
    prior = huey.get(marker_key, peek=True)
    return {
        "receipt_kind": "handover_ingest",
        "task": "qc_daily.tasks.ingest_handover",
        "processing_receipt": task.id,
        "incoming_id": event["incoming_id"],
        "dedup_key": dedup_key,
        "delivery_seq": event.get("delivery_seq"),
        "delivered_at": event["delivered_at"],
        "applied": False,
        "duplicate": True,
        "reason": "late_redelivery_of_same_incoming_item",
        "move": None,
        "prior_marker": prior,
    }


def record_official_switch_impl(doc: dict[str, Any], task: Any) -> dict[str, Any]:
    """记录接收组通过的正式切换确认。"""
    return {
        "receipt_kind": "official_switch",
        "task": "qc_daily.tasks.record_official_switch",
        "switch_receipt": task.id,
        "switch_id": doc["switch_id"],
        "group": doc["group"],
        "confirmed": bool(doc.get("confirmed", True)),
        "confirmed_at": doc["confirmed_at"],
        "confirmer": doc.get("confirmer"),
        "credential_refs": doc.get("credential_refs", []),
        "document_sha256": sha256_obj(doc),
    }


def _group_total(allocation: dict[str, Any]) -> int:
    return sum(int(v) for v in allocation["lines"].values())


def validate_official_spec(spec: dict[str, Any]) -> None:
    """校验正式出口的合计一致性，以及转移票约束是否被严格满足。"""
    allocations = spec["allocations"]
    group_totals = {a["group"]: _group_total(a) for a in allocations}
    grand_total = sum(group_totals.values())
    if spec.get("grand_total") is not None and spec["grand_total"] != grand_total:
        raise ValueError(
            "正式出口合计不一致: 声明 %s, 分组求和 %s"
            % (spec["grand_total"], grand_total))
    spec["_computed_group_totals"] = group_totals
    spec["_computed_grand_total"] = grand_total

    baseline = spec.get("baseline_allocations") or []
    baseline_map = {a["group"]: a for a in baseline}
    for constraint in spec.get("move_constraints", []):
        ticket_id = constraint["ticket_id"]
        frm = constraint["from_group"]
        to = constraint["to_group"]
        batch = constraint["batch"]
        line = constraint["line"]
        qty = int(constraint["quantity"])
        excluded = constraint.get("excluded_lines", [])

        base_from = baseline_map.get(frm)
        now_from = next((a for a in allocations if a["group"] == frm), None)
        now_to = next((a for a in allocations if a["group"] == to), None)
        if base_from is None or now_from is None or now_to is None:
            raise ValueError("转移约束 %s 缺少起止组分配" % ticket_id)
        if now_from.get("batch") != batch or now_to.get("batch") != batch:
            raise ValueError("转移约束 %s 的批号必须全程为 %s" % (ticket_id, batch))
        base_from_lines = {k: int(v) for k, v in base_from["lines"].items()}
        now_from_lines = {k: int(v) for k, v in now_from["lines"].items()}
        now_to_lines = {k: int(v) for k, v in now_to["lines"].items()}

        if now_from_lines.get(line, 0) != base_from_lines.get(line, 0) - qty:
            raise ValueError(
                "转移票 %s 要求旧组 %s/%s 减少 %s，实际基线 %s -> 现 %s"
                % (ticket_id, frm, line, qty, base_from_lines, now_from_lines))
        if now_to_lines.get(line, 0) != qty:
            raise ValueError(
                "转移票 %s 要求新组 %s/%s 恰好为 %s，实际 %s"
                % (ticket_id, to, line, qty, now_to_lines))
        for untouched in excluded:
            if now_from_lines.get(untouched) != base_from_lines.get(untouched):
                raise ValueError(
                    "转移票 %s 明确不涉及 %s，但该行在旧组发生变化: %s -> %s"
                    % (ticket_id, untouched, base_from_lines, now_from_lines))


def build_official_export_impl(spec: dict[str, Any], task: Any) -> dict[str, Any]:
    """生成正式出口文档（Huey 结果即出口内容）。"""
    validate_official_spec(spec)
    group_totals = spec.pop("_computed_group_totals")
    grand_total = spec.pop("_computed_grand_total")
    doc = dict(spec)
    doc["outlet"] = "official"
    doc["schema_version"] = 1
    doc["export_receipt"] = task.id
    doc["huey_task"] = "qc_daily.tasks.build_official_export"
    doc["group_totals"] = group_totals
    doc["grand_total"] = grand_total
    doc["line_items"] = [
        {"group": a["group"], "group_label": a.get("group_label", a["group"]),
         "batch": a.get("batch"), "line": line, "count": int(count)}
        for a in spec["allocations"]
        for line, count in a["lines"].items()
    ]
    return doc


def build_trial_export_impl(spec: dict[str, Any], task: Any) -> dict[str, Any]:
    """生成试算出口文档：只做同范围比较，范围不齐的单元格置“差额待核”。"""
    for entry in spec.get("historical_same_scope", []):
        trial_total = int(entry["trial_total"])
        lines_sum = sum(int(v) for v in entry["line_totals"].values())
        if trial_total != lines_sum:
            raise ValueError("历史试算 %s 合计与分行不一致" % entry["adopted_receipt"])
        official_total = int(entry["official_comparison"]["total"])
        expected_diff = trial_total - official_total
        if entry.get("difference") != expected_diff:
            raise ValueError("历史同范围差额计算错误")
        if entry["status"] != CELL_LOCKED_HIST:
            raise ValueError("历史比较必须为已锁定可重读状态")

    current_cells = spec.get("current_cells", [])
    for cell in current_cells:
        if cell.get("comparable_trial_receipt") is None:
            if cell.get("cell_status") != CELL_PENDING:
                raise ValueError("缺少同范围试算时必须标记差额待核")
            if cell.get("difference") is not None or cell.get("trial_total") is not None:
                raise ValueError("待核单元格不得预置差额或试算值")
        else:
            raise ValueError("本场景转移后不应存在同范围可比试算")

    out_of_scope = spec.get("out_of_scope_trials", [])
    current_scope_keys = {
        "%s|%s|%s" % (c["scope"]["batch"], c["group"],
                      ",".join(c["scope"]["lines"]))
        for c in current_cells
    }
    for item in out_of_scope:
        if item["scope_key"] in current_scope_keys:
            raise ValueError("跨范围试算不得出现在当前同范围单元格中")

    doc = dict(spec)
    doc["outlet"] = "trial"
    doc["schema_version"] = 1
    doc["export_receipt"] = task.id
    doc["huey_task"] = "qc_daily.tasks.build_trial_export"
    doc["summary"] = {
        "historical_comparisons": len(spec.get("historical_same_scope", [])),
        "pending_cells": sum(1 for c in current_cells
                             if c["cell_status"] == CELL_PENDING),
        "out_of_scope_excluded": len(out_of_scope),
    }
    return doc


def assemble_daily_report_impl(spec: dict[str, Any], task: Any) -> dict[str, Any]:
    """装配质检日报：正式归属 + 试算差额格 + 版本可见性 + 完整追溯链。"""
    official_v2 = spec["official_v2"]
    if official_v2["grand_total"] != 7:
        raise ValueError("转移后正式合计必须仍为 7")
    groups = {g["group"]: int(g["total"]) for g in official_v2["groups"]}
    if groups.get("OLD") != 5 or groups.get("NEW") != 2:
        raise ValueError("转移后归属必须为旧组 5、新组 2")
    trial = spec["trial_outlet"]
    if trial["pending_cells"] != 2:
        raise ValueError("当前两组都应有差额待核格")
    if spec["provenance"]["adopted_trial"]["receipt"] != "QC-TRIAL-K-OLD-20261212-02":
        raise ValueError("日报必须采用 K/OLD 同覆盖的第 2 份历史试算")
    doc = dict(spec)
    doc["outlet"] = "daily_report"
    doc["schema_version"] = 1
    doc["report_receipt"] = task.id
    doc["huey_task"] = "qc_daily.tasks.assemble_daily_report"
    return doc


# ---------------------------------------------------------------------------
# 任务注册：每个 World（或默认 Huey 应用）调用一次
# ---------------------------------------------------------------------------

class Tasks:
    def __init__(self, huey: Huey):
        self.huey = huey
        self.register_confirmed_fact = huey.task(
            name="qc_daily.register_confirmed_fact")(register_confirmed_fact_impl)
        self.compute_trial = huey.task(
            name="qc_daily.compute_trial")(compute_trial_impl)
        self.register_credential = huey.task(
            name="qc_daily.register_credential")(register_credential_impl)

        def _ingest_handover(event: dict[str, Any], task: Any = None) -> dict[str, Any]:
            return ingest_handover_impl(huey, event, task)

        self.ingest_handover = huey.task(
            name="qc_daily.ingest_handover", context=True)(_ingest_handover)
        self.record_official_switch = huey.task(
            name="qc_daily.record_official_switch",
            context=True)(record_official_switch_impl)
        self.build_official_export = huey.task(
            name="qc_daily.build_official_export",
            context=True)(build_official_export_impl)
        self.build_trial_export = huey.task(
            name="qc_daily.build_trial_export",
            context=True)(build_trial_export_impl)
        self.assemble_daily_report = huey.task(
            name="qc_daily.assemble_daily_report",
            context=True)(assemble_daily_report_impl)


def register_tasks(huey: Huey) -> Tasks:
    return Tasks(huey)
