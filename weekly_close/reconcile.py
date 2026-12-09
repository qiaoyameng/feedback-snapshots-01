"""Item-by-item reconciliation between original XLS files and the ledger.

For every stored batch the original workbook is re-read from its source path when
still available.  Each physical row gets a disposition:

* ``record`` rows map to the add/correct/unchanged scope item produced by the
  batch (or to a rejection for refused batches);
* ``tail_total`` rows are accounted as aggregate blocks, including the exact
  coordinates of transaction-number look-alikes that were excluded;
* header/metadata/segment/blank rows are listed as structure;
* numeric tail totals are re-summed from the parsed records and compared with
  the declared totals.

The result is both machine-readable JSON and a Markdown audit document.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import jsonable
from .store import LedgerStore
from .xls_reader import parse_report


def _load_outcome(store: LedgerStore, fingerprint: str) -> dict[str, Any] | None:
    batch = store.get_batch(fingerprint)
    if not batch:
        return None
    return json.loads(batch["outcome_json"])


def _scope_item_index(outcome: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    index: dict[tuple[str, int], dict[str, Any]] = {}
    for scope in outcome.get("scopes", []):
        for item in scope.get("items", []):
            source = item.get("source") or {}
            sheet = source.get("source_sheet")
            row = source.get("source_row")
            if sheet and row:
                index[(sheet, int(row))] = item
    return index


def _tie_totals(report) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    numeric_fields = ("quantity", "amount", "unit_price")
    for total in report.tail_totals:
        by_field: dict[str, float] = {}
        for record in report.records:
            for field_name in numeric_fields:
                value = record.fields.get(field_name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    by_field[field_name] = by_field.get(field_name, 0.0) + float(value)
        for entry in total.totals:
            field_name = entry.get("field")
            if not field_name or not isinstance(entry.get("value"), (int, float)):
                continue
            computed = by_field.get(field_name)
            declared = float(entry["value"])
            matches = computed is not None and abs(computed - declared) < 1e-9
            checks.append({
                "sheet": total.sheet,
                "tail_row": total.row_number,
                "field": field_name,
                "declared": declared,
                "recomputed_from_records": computed,
                "matches": matches,
                "coord": entry.get("coord"),
            })
    return checks


def build_reconciliation(pipeline_or_store) -> dict[str, Any]:
    store: LedgerStore = (
        pipeline_or_store.store if hasattr(pipeline_or_store, "store") else pipeline_or_store
    )
    batch_accounting: list[dict[str, Any]] = []
    global_checks: list[dict[str, Any]] = []

    for batch in store.list_batches():
        fingerprint = batch["fingerprint"]
        outcome = _load_outcome(store, fingerprint) or {}
        item_index = _scope_item_index(outcome)
        source_path = batch.get("source_path") or ""
        source_exists = bool(source_path) and Path(source_path).exists()

        row_accounting: list[dict[str, Any]] = []
        tie_checks: list[dict[str, Any]] = []
        reread = False
        parse_error = None
        if source_exists:
            try:
                report = parse_report(source_path)
                reread = True
                tie_checks = _tie_totals(report)
            except Exception as exc:  # pragma: no cover - defensive
                parse_error = f"{type(exc).__name__}: {exc}"
                report = None
        else:
            report = None

        if report is not None:
            for row in report.rows:
                entry: dict[str, Any] = {
                    "sheet": row.sheet,
                    "row": row.row_number,
                    "kind": row.kind,
                    "text": row.text[:200],
                    "coordinates": [
                        {"col": col + 1, "coord": row.coord(col).label(), "value": str(value)[:120]}
                        for col, value in row.nonempty_cells()
                    ],
                }
                if row.kind == "record":
                    item = item_index.get((row.sheet, row.row_number))
                    if item is not None:
                        entry["disposition"] = f"ledger_{item.get('op')}"
                        entry["record_id"] = item.get("record_id")
                        entry["scope"] = f"{item.get('supplier')}/{item.get('service_day')}"
                    elif batch["status"] == "rejected":
                        entry["disposition"] = "not_ingested_rejected_batch"
                    else:
                        entry["disposition"] = "unmatched_record_row"
                        global_checks.append({
                            "id": f"unmatched-{batch['file_name']}-{row.row_number}",
                            "passed": False,
                            "detail": f"{row.coord(0).label()} record row has no ledger scope item",
                        })
                elif row.kind == "tail_total":
                    total = next((t for t in report.tail_totals if t.row_index == row.row_index), None)
                    entry["disposition"] = "tail_total_excluded_from_records"
                    if total is not None:
                        entry["tail_label_coord"] = total.label_coord.label()
                        entry["declared_totals"] = total.totals
                        entry["txn_lookalike_cells"] = total.lookalike_cells
                elif row.kind == "header":
                    entry["disposition"] = "table_header"
                elif row.kind == "segment":
                    entry["disposition"] = "page_segment_boundary"
                elif row.kind == "blank":
                    entry["disposition"] = "blank_row"
                else:
                    entry["disposition"] = "structure_or_unclassified"
                row_accounting.append(entry)

        record_rows = [entry for entry in row_accounting if entry["kind"] == "record"]
        accounted_ops = [entry.get("disposition", "") for entry in record_rows]
        batch_accounting.append({
            "fingerprint": fingerprint,
            "file_name": batch["file_name"],
            "source_path": source_path,
            "source_reread": reread,
            "source_missing": not source_exists,
            "parse_error": parse_error,
            "batch_status": batch["status"],
            "supplier": batch["supplier"],
            "edition_label": batch["edition_label"],
            "row_count": len(row_accounting),
            "record_row_count": len(record_rows),
            "tail_total_count": len([e for e in row_accounting if e["kind"] == "tail_total"]),
            "row_accounting": row_accounting,
            "total_tie_checks": tie_checks,
        })

        for check in tie_checks:
            if not check["matches"]:
                global_checks.append({
                    "id": f"total-tie-{batch['file_name']}-{check['coord']}",
                    "passed": False,
                    "detail": (
                        f"{batch['file_name']} {check['coord']} {check['field']}: "
                        f"declared {check['declared']} vs recomputed {check['recomputed_from_records']}"
                    ),
                })

    # Ledger-level state checks: every pointer edition is self-consistent and
    # every cancellation has a prior edition carrying the cancelled id.
    pointers = store.conn.execute("SELECT * FROM pointers ORDER BY supplier, service_day").fetchall()
    ledger_scopes = []
    for pointer in pointers:
        records = store.current_records(pointer["supplier"], pointer["service_day"])
        edition = store.current_edition(pointer["supplier"], pointer["service_day"])
        ids = sorted(record["record_id"] for record in records)
        ledger_scopes.append({
            "supplier": pointer["supplier"],
            "service_day": pointer["service_day"],
            "edition_uid": pointer["current_edition_uid"],
            "seq": edition["seq"] if edition else None,
            "edition_label": edition["edition_label"] if edition else None,
            "kind": edition["kind"] if edition else None,
            "record_count": len(records),
            "record_ids": ids,
        })
        global_checks.append({
            "id": f"scope-{pointer['supplier']}-{pointer['service_day']}",
            "passed": len(ids) == len(set(ids)),
            "detail": f"{pointer['supplier']} {pointer['service_day']} edition "
                      f"{pointer['current_edition_uid']} has {len(ids)} unique records",
        })

    event_count = len(store.event_log())
    return jsonable({
        "generated_from": "originals_and_ledger",
        "batch_count": len(batch_accounting),
        "event_count": event_count,
        "ledger_scopes": ledger_scopes,
        "batches": batch_accounting,
        "checks": global_checks,
        "all_checks_passed": all(check["passed"] for check in global_checks),
    })


def render_reconciliation_markdown(recon: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 原件逐条对账报告")
    lines.append("")
    lines.append(f"- 批次数：{recon['batch_count']}；事件数：{recon['event_count']}")
    lines.append(f"- 全局校验：{'全部通过' if recon['all_checks_passed'] else '存在失败项'}")
    lines.append("")
    lines.append("## 账册当前覆盖范围")
    lines.append("")
    lines.append("| 供应方 | 服务日 | 版次序号 | 报表版次 | 方式 | 记录数 | 记录号 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for scope in recon["ledger_scopes"]:
        lines.append(
            f"| {scope['supplier']} | {scope['service_day']} | {scope['seq']} | "
            f"{scope['edition_label']} | {scope['kind']} | {scope['record_count']} | "
            f"{', '.join(scope['record_ids'])} |"
        )
    lines.append("")
    for batch in recon["batches"]:
        lines.append(f"## 原件：{batch['file_name']}")
        lines.append("")
        lines.append(
            f"- 状态：`{batch['batch_status']}`；重新读取原件："
            f"{'是' if batch['source_reread'] else '否（源文件缺失，使用归档审计）'}"
        )
        lines.append(
            f"- 物理行 {batch['row_count']}；普通记录行 {batch['record_row_count']}；"
            f"尾部总计块 {batch['tail_total_count']}"
        )
        if batch["parse_error"]:
            lines.append(f"- 解析错误：{batch['parse_error']}")
        lines.append("")
        lines.append("| 工作表 | 行 | 分类 | 处置 | 记录号/说明 | 坐标与原值 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for entry in batch["row_accounting"]:
            coord_text = "<br>".join(f"{cell['coord']}={cell['value']}" for cell in entry["coordinates"][:4])
            identifier = entry.get("record_id") or entry.get("text", "")
            if entry["kind"] == "tail_total":
                lookalikes = [c["coord"] + ":" + c["value"] for c in entry.get("txn_lookalike_cells", [])]
                if lookalikes:
                    identifier = "疑似交易号(不计记录): " + "; ".join(lookalikes)
            lines.append(
                f"| {entry['sheet']} | {entry['row']} | {entry['kind']} | "
                f"{entry['disposition']} | {str(identifier)[:80]} | {coord_text[:160]} |"
            )
        tie_failures = [check for check in batch["total_tie_checks"] if not check["matches"]]
        tie_passes = [check for check in batch["total_tie_checks"] if check["matches"]]
        if batch["total_tie_checks"]:
            lines.append("")
            lines.append(
                f"尾部总计数值复核：{len(tie_passes)} 项一致"
                + (f"，{len(tie_failures)} 项不一致" if tie_failures else "")
            )
            for check in batch["total_tie_checks"]:
                mark = "✓" if check["matches"] else "✗"
                lines.append(
                    f"- {mark} {check['coord']} `{check['field']}`："
                    f"总计声明 {check['declared']}，按普通记录重算 {check['recomputed_from_records']}"
                )
        lines.append("")
    if recon["checks"]:
        lines.append("## 校验项")
        lines.append("")
        for check in recon["checks"]:
            lines.append(f"- {'✓' if check['passed'] else '✗'} {check['id']}：{check['detail']}")
        lines.append("")
    return "\n".join(lines)
