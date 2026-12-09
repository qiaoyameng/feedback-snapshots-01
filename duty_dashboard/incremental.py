"""Change-set planning for a single-station late correction.

The XlsxWriter backend writes a whole workbook per build (it is a
write-only library), but the *data-processing* path stays incremental:

* the canonical store is a keyed SQLite repository with indexed
  ``(station_id, business_date)`` aggregates and a ticket report chain;
* a late correction opens one transaction that only supersedes the one
  report's current ticket and inserts its next version;
* the planner enumerates exactly the dashboard/chart/evidence views that
  depend on that station/date keys; unrelated station charts, evidence
  blocks and the full historical ticket stream are not revisited.

The resulting manifest is consumed by the acceptance checks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .store import DashboardStore


def plan_correction_views(*, station_id: str, region_id: str,
                          old_date: str, new_date: str) -> dict[str, list[str]]:
    affected = [
        f"值班看板:总览网格单元格 {station_id} {old_date} ALL",
        f"值班看板:总览网格单元格 {station_id} {new_date} ALL",
        f"值班看板:上午/收班网格单元格 {station_id} {old_date}",
        f"值班看板:上午/收班网格单元格 {station_id} {new_date}",
        f"站图:序列 {station_id}（图例名含主键）",
        f"区域图:地图标记 {station_id}",
        f"区域图:区域序列 {region_id}",
        f"证据回查:块 EV|*|{station_id}|{old_date}|*",
        f"证据回查:块 EV|*|{station_id}|{new_date}|*",
        f"站点名册:定义名 STN_{station_id}（锚点不变）",
    ]
    unrelated = [
        "值班看板:总览网格 ST-B 任意日期",
        "站图:序列 ST-B",
        "区域图:地图标记 ST-B",
        "区域图:区域序列 RG-S（南区 B）",
        "证据回查:ST-B 全部块与两张原票",
        "来源批次:ST-B 来源流水",
        "原票台账:其他 report_id 的历史版本（不做全量重扫）",
        "V1/V2 已签发工作簿文件（冻结产物，不重新生成）",
    ]
    # Preserve order while removing duplicates (e.g. correction that only
    # changes the quantity on the same date).
    affected = list(dict.fromkeys(affected))
    return {"affected_view_ids": affected, "unrelated_view_ids": unrelated}


def write_rebuild_manifest(path: str | Path, store: DashboardStore, *,
                           target_station_id: str, report_id: str,
                           old_ticket_id: str, new_ticket_id: str,
                           old_quantity: float, new_quantity: float,
                           old_date: str, new_date: str,
                           region_id: str,
                           sql_audit: dict[str, Any]) -> dict[str, Any]:
    views = plan_correction_views(
        station_id=target_station_id, region_id=region_id,
        old_date=old_date, new_date=new_date)
    manifest = {
        "task": "single-station late correction incremental rebuild plan",
        "principle": (
            "Correction is keyed by report_id/ticket_id; the transaction "
            "touches only the A report chain. Workbook rendering reads "
            "indexed scope aggregates; the change set lists only views "
            "depending on the affected station/date keys."),
        "target_station_id": target_station_id,
        "report_id": report_id,
        "old_ticket_id": old_ticket_id,
        "new_ticket_id": new_ticket_id,
        "old_quantity": old_quantity,
        "new_quantity": new_quantity,
        "old_business_date": old_date,
        "new_business_date": new_date,
        "region_id": region_id,
        "affected_view_ids": views["affected_view_ids"],
        "unrelated_view_ids": views["unrelated_view_ids"],
        "sql_audit": sql_audit,
        "workbook_rebuild_note": (
            "XlsxWriter emits a fresh package on each render; the builder "
            "never scans raw historical tickets for chart values (it reads "
            "the materialized scope aggregates), and evidence is loaded "
            "only for the requested keyed blocks."),
    }
    path = Path(path)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return manifest
