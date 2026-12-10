"""Human-readable and JSON report generation for auditability."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .model import atomic_write_json, utc_now_iso


def write_status_report(reports_dir: str | Path, status: dict[str, Any]) -> Path:
    reports = Path(reports_dir)
    reports.mkdir(parents=True, exist_ok=True)
    payload = dict(status)
    payload.setdefault("generated_at", utc_now_iso())
    path = reports / "status.json"
    atomic_write_json(path, payload)
    return path


def write_coverage_report(reports_dir: str | Path, coverage: dict[str, Any]) -> Path:
    reports = Path(reports_dir)
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "coverage.json"
    atomic_write_json(path, {"generated_at": utc_now_iso(), "batches": coverage})
    return path


def render_delivery_list_markdown(deliveries: list[dict[str, Any]]) -> str:
    lines = [
        "# 批次交付清单 (delivery list)",
        "",
        "Generated: %s" % utc_now_iso(),
        "",
        "| 批号 | 状态 | 页覆盖 | 重送 | 尝试 | 回执 | 摘要 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in sorted(deliveries, key=lambda item: item.get("first_delivered_at", "")):
        receipt = entry.get("receipt") or {}
        coverage = entry.get("coverage") or {}
        coverage_text = "%s/%s" % (
            coverage.get("received_count", "?"),
            coverage.get("required_count", "?"),
        )
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s |" % (
                entry.get("batch_id", ""),
                entry.get("state", ""),
                coverage_text,
                "是" if entry.get("resend") else "否",
                entry.get("attempts", 1),
                receipt.get("receipt_id", "-"),
                entry.get("digest", "")[:24],
            )
        )
    lines.append("")
    return "\n".join(lines)


def write_delivery_list_markdown(reports_dir: str | Path,
                                 deliveries: list[dict[str, Any]]) -> Path:
    reports = Path(reports_dir)
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "delivery_list.md"
    path.write_text(render_delivery_list_markdown(deliveries), encoding="utf-8")
    return path


def render_status_text(status: dict[str, Any]) -> str:
    lines = ["BatchFlow status @ %s" % status.get("generated_at", utc_now_iso())]
    resources = status.get("resources") or {}
    if resources:
        lines.append(
            "resources: resident=%s peak=%s limit=%s spilled=%s" % (
                resources.get("resident_complete_pages"),
                resources.get("peak_resident"),
                resources.get("resident_limit"),
                resources.get("spilled_pages"),
            )
        )
    totals = status.get("totals") or {}
    if totals:
        lines.append(
            "totals: batches=%(batches)s waiting=%(waiting)s complete=%(complete)s "
            "dispatching=%(dispatching)s delivered=%(delivered)s legacy=%(legacy)s" % totals
        )
    lines.append("")
    for batch in status.get("batches", []):
        missing = batch.get("missing_pages") or []
        missing_text = ", ".join(str(page.get("page_no")) for page in missing) or "-"
        lines.append(
            "  %(batch_id)-24s state=%(state)-12s pages=%(received)d/%(required)d "
            "missing=[%(missing)s] receipt=%(receipt)s" % {
                "batch_id": batch.get("batch_id", ""),
                "state": batch.get("state", ""),
                "received": batch.get("received_count", 0),
                "required": batch.get("required_count", 0),
                "missing": missing_text,
                "receipt": (batch.get("receipt") or {}).get("receipt_id", "-"),
            }
        )
    return "\n".join(lines) + "\n"
