"""Render formal daily closes and handoff receipts from the ledger."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from .ledger import CloseReport, HandoffReceipt, Ledger
from .util import digest


def render_daily(report: CloseReport, *, title: str = "Daily settlement") -> str:
    lines: List[str] = []
    lines.append(f"# {title} — close {report.seq}")
    lines.append("")
    lines.append(f"- Published: {report.published_at}")
    lines.append(f"- Close digest: `{report.digest}`")
    lines.append(f"- Overall total: **{report.overall_total}**")
    lines.append(
        "- Region totals: "
        + ", ".join(
            f"`{region}`={value}"
            for region, value in sorted(report.totals.items())
            if region != "overall"
        )
    )
    lines.append("")
    lines.append("## Balances")
    lines.append("")
    lines.append(
        "| Region | Account | Quantity | Source region | Position | Revision | Business day | Withdrawal position | Withdrawal revision |"
    )
    lines.append(
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |"
    )
    for line in report.lines:
        lines.append(
            f"| {line.region} | {line.account} | {line.quantity} | "
            f"{line.source_region} | {line.source_position} | "
            f"{line.source_revision} | {line.business_day} | "
            f"{'-' if line.withdrawal_source_position is None else line.withdrawal_source_position} | "
            f"{'-' if line.withdrawal_source_revision is None else line.withdrawal_source_revision} |"
        )
    lines.append("")
    lines.append("## Resumable source positions")
    lines.append("")
    lines.append("| Region | Position | Revision |")
    lines.append("| --- | ---: | ---: |")
    for position in report.source_positions:
        lines.append(
            f"| {position.region} | {position.position} | {position.revision} |"
        )
    lines.append("")
    lines.append("## Coverage proofs")
    lines.append("")
    if report.coverage:
        for proof in report.coverage:
            lines.append(
                f"- `{proof.source_region}` position {proof.source_position} "
                f"revision {proof.source_revision}: covered "
                f"{list(proof.covered_accounts) or '[]'}; observed "
                f"{list(proof.observed_accounts) or '[]'}; proved absent "
                f"{list(proof.proven_absent) or '[]'}; proof `{proof.digest}`"
            )
    else:
        lines.append("- None recorded at this close.")
    lines.append("")
    lines.append("## Withdrawal decisions")
    lines.append("")
    if report.withdrawal_decisions:
        for decision in report.withdrawal_decisions:
            lines.append(
                f"- `{decision.ticket_ref or decision.event_id}` "
                f"(`{decision.source_region}` position {decision.source_position}) "
                f"for {decision.account} x{decision.quantity}: eligible="
                f"{str(decision.eligible).lower()}, applied="
                f"{str(decision.applied).lower()} — {decision.reason}"
            )
    else:
        lines.append("- None recorded at this close.")
    lines.append("")
    lines.append("## Adopted-revision decisions")
    lines.append("")
    for decision in report.decisions:
        lines.append(
            f"- `{decision['source_region']}` position "
            f"{decision['source_position']} revision "
            f"{decision['source_revision']} (`{decision['kind']}`): "
            f"{decision['decision']} — {decision['reason']}"
        )
    lines.append("")
    lines.append("## Supersession")
    lines.append("")
    lines.append(
        "- This close supersedes: "
        + (", ".join(str(item) for item in report.supersedes) or "none")
    )
    return "\n".join(lines) + "\n"


def render_receipt(receipt: HandoffReceipt) -> str:
    data = receipt.as_dict()
    lines: List[str] = []
    lines.append(f"# Handoff receipt — through close {receipt.through_seq}")
    lines.append("")
    lines.append(f"- Ledger: `{receipt.ledger_id}`")
    lines.append(f"- Generated: {receipt.generated_at}")
    lines.append("")
    lines.append("## Resume by source position")
    lines.append("")
    lines.append(
        "| Region | After position | Next position | Adopted revision | Max business day seen | Position digest |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | --- |")
    for item in receipt.order:
        info = data["resume"][item["region"]]
        lines.append(
            f"| {item['region']} | {item['after_source_position']} | "
            f"{item['next_source_position']} | "
            f"{info['adopted_source_revision']} | "
            f"{info['max_business_day_seen']} | `{item['position_digest']}` |"
        )
    lines.append("")
    lines.append("## Adopted balances")
    lines.append("")
    lines.append(
        "| Region | Account | Quantity | Source region | Position | Revision | Business day | Withdrawal position | Withdrawal revision |"
    )
    lines.append(
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |"
    )
    for state in receipt.balances:
        lines.append(
            f"| {state.region} | {state.account} | {state.quantity} | "
            f"{state.adopted_source_region} | {state.adopted_source_position} | "
            f"{state.adopted_source_revision} | {state.adopted_business_day} | "
            f"{'-' if state.withdrawal_source_position is None else state.withdrawal_source_position} | "
            f"{'-' if state.withdrawal_source_revision is None else state.withdrawal_source_revision} |"
        )
    lines.append("")
    lines.append("## Coverage")
    lines.append("")
    for proof in receipt.coverage:
        lines.append(
            f"- `{proof.source_region}` position {proof.source_position}: "
            f"covered {list(proof.covered_accounts) or '[]'}, absent "
            f"{list(proof.proven_absent) or '[]'}, proof `{proof.digest}`"
        )
    lines.append("")
    lines.append("## Withdrawals")
    lines.append("")
    for decision in receipt.withdrawal_decisions:
        lines.append(
            f"- `{decision.ticket_ref or decision.event_id}`: eligible="
            f"{str(decision.eligible).lower()}, applied="
            f"{str(decision.applied).lower()} — {decision.reason}"
        )
    lines.append("")
    lines.append("## Close digests")
    lines.append("")
    for seq, value in sorted(receipt.close_digests.items()):
        lines.append(f"- Close {seq}: `{value}`")
    return "\n".join(lines) + "\n"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def export_reference(ledger: Ledger, directory: Path) -> Dict[str, Any]:
    """Write all formal products for the reference replay."""
    directory.mkdir(parents=True, exist_ok=True)
    for report in ledger.closes():
        name = f"close-{report.seq:03d}"
        write_json(directory / f"{name}.json", report.as_dict())
        write_text(directory / f"{name}.md", render_daily(report))

    receipt = ledger.receipt()
    write_json(directory / "handoff.json", receipt.as_dict())
    write_text(directory / "handoff.md", render_receipt(receipt))

    summary = {
        "reconciliation_totals": [
            report.overall_total for report in ledger.closes()[:3]
        ],
        "published_totals": [report.overall_total for report in ledger.closes()],
        "close_digests": {
            report.seq: report.digest for report in ledger.closes()
        },
        "receipt_digest": digest(receipt.as_dict()),
    }
    write_json(directory / "summary.json", summary)
    return summary


def verify_artifacts(directory: Path) -> List[Dict[str, Any]]:
    """Recompute every published close digest from its exported JSON."""
    checks: List[Dict[str, Any]] = []
    files = sorted(directory.glob("close-*.json"))
    checks.append(
        {
            "name": "artifact_close_count",
            "ok": len(files) >= 3,
            "detail": {"files": [path.name for path in files]},
        }
    )
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        claimed = payload.pop("digest")
        computed = digest(payload)
        checks.append(
            {
                "name": f"artifact_{path.stem}_digest",
                "ok": claimed == computed,
                "detail": {"claimed": claimed, "computed": computed},
            }
        )
        total = sum(line["quantity"] for line in payload["lines"])
        region_total = sum(
            value
            for key, value in payload["totals"].items()
            if key != "overall"
        )
        checks.append(
            {
                "name": f"artifact_{path.stem}_totals",
                "ok": (
                    total
                    == region_total
                    == payload["totals"]["overall"]
                ),
                "detail": {
                    "line_total": total,
                    "region_total": region_total,
                    "overall": payload["totals"]["overall"],
                },
            }
        )

    handoff = json.loads((directory / "handoff.json").read_text(encoding="utf-8"))
    checks.append(
        {
            "name": "artifact_handoff_resume",
            "ok": all(
                info["next_source_position"]
                == info["after_source_position"] + 1
                for info in handoff["resume"].values()
            ),
            "detail": handoff["resume"],
        }
    )
    return checks
