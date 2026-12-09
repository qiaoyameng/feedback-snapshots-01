"""Human-readable rendering of reports and evidence.

The JSON report is the source of truth; this module produces a compact table
operators can paste into a review note.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional


def _short(value: Any, width: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= width:
        return text.ljust(width)
    return text[: max(0, width - 1)] + "…"


def render_report(report: Dict[str, Any]) -> str:
    lines = ["Resolutions", "=" * 90]
    lines.append(
        "%-10s %-26s %-7s %-10s %-12s %s"
        % ("ERRATA", "STATUS", "PAGE", "CELL", "OLD->NEW", "REASON")
    )
    for entry in report.get("entries", []):
        current = entry.get("current") or {}
        cell = current.get("cell", "-")
        page = current.get("page_id", "-")
        lines.append(
            "%-10s %-26s %-7s %-10s %-12s %s"
            % (
                _short(entry.get("errata_id"), 10),
                _short(entry.get("status"), 26),
                _short(page, 7),
                _short(cell, 10),
                _short("%s->%s" % (entry.get("old"), entry.get("new")), 12),
                entry.get("reason", ""),
            )
        )
    lines.extend(["", "Pairs", "=" * 90])
    for pair in report.get("pairs", []):
        lines.append(
            "%-6s %-28s %s"
            % (_short(pair.get("pair_id"), 6), _short(pair.get("status"), 28), pair.get("reason", ""))
        )
    lines.extend(["", "Postings", "=" * 90])
    for posting in report.get("postings", []):
        lines.append(
            "%-6s approval=%-10s entries=%s"
            % (
                _short(posting.get("ticket_id"), 6),
                _short(posting.get("approval_key"), 10),
                ",".join(entry.get("errata_id", "") for entry in posting.get("entries", [])),
            )
        )
    return "\n".join(lines) + "\n"


def render_evidence(evidence: Dict[str, Any]) -> str:
    title = evidence.get("amount") or evidence.get("document") or "evidence"
    lines = ["Evidence: %s" % title, "=" * 90]
    lines.append("Rows")
    for row in evidence.get("rows", []):
        lines.append(
            "  %s/%s %s txn=%s doc=%s amount=%s"
            % (
                row.get("page_id"),
                row.get("sheet"),
                row.get("cell"),
                row.get("txn"),
                row.get("document"),
                row.get("amount"),
            )
        )
    lines.append("Permits")
    for permit in evidence.get("permits", []):
        lines.append(
            "  %s %s->%s scope=%s signed_by=%s"
            % (
                permit.get("permit_id"),
                permit.get("from_cell"),
                permit.get("to_cell"),
                ",".join(permit.get("scope", [])),
                permit.get("signed_by"),
            )
        )
    lines.append("Origins")
    for origin in evidence.get("origins", []):
        lines.append(
            "  original %s/%s -> current %s/%s (%s)"
            % (
                origin.get("page_id"),
                origin.get("original_cell"),
                origin.get("current_page_id"),
                origin.get("current_cell"),
                origin.get("status"),
            )
        )
    lines.append("Postings")
    for posting in evidence.get("postings", []):
        lines.append(
            "  ticket=%s approval=%s version=%s amount=%s"
            % (
                posting.get("ticket_id"),
                posting.get("approval_key"),
                posting.get("version"),
                posting.get("amount"),
            )
        )
    return "\n".join(lines) + "\n"
