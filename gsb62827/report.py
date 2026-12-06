"""Markdown/text rendering for the GSB-62827 evidence report."""

from __future__ import annotations

from typing import Any, Iterable

from .clock import format_hm, format_ts
from .model import CallRecord, SkipRecord


def table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    """Render a GitHub-flavoured Markdown table."""
    lines = ["| " + " | ".join(headers) + " |"]
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        lines.append(
            "| " + " | ".join("" if cell is None else str(cell) for cell in row) + " |"
        )
    return lines


def tick_section(title: str, report_ts: float,
                 dispatched: Iterable[CallRecord],
                 skipped: Iterable[SkipRecord]) -> list[str]:
    dispatched = list(dispatched)
    skipped = list(skipped)
    lines = [f"### Tick @ {format_ts(report_ts)} — {title}"]
    if dispatched:
        rows = []
        for call in dispatched:
            detail = call.outcome
            if call.error_type:
                detail += f" ({call.error_type})"
            rows.append(
                [
                    call.seq,
                    call.subscription_id,
                    call.site,
                    f"#{call.attempt}",
                    call.outcome,
                    call.bozo,
                    call.entries,
                    call.version or "-",
                    call.status if call.status is not None else "-",
                    format_hm(call.ts),
                    detail,
                ]
            )
        lines += [
            "",
            "Dispatched task calls (real `feedparser.parse`):",
        ]
        lines += table(
            ["#", "subscription", "site", "attempt", "outcome", "bozo",
             "entries", "version", "status", "time", "detail"],
            rows,
        )
    else:
        lines += ["", "Dispatched: none."]
    if skipped:
        rows = [
            [skip.seq, skip.subscription_id, skip.site, skip.reason,
             format_hm(skip.ts), skip.detail]
            for skip in skipped
        ]
        lines += ["", "Not dispatched:"]
        lines += table(
            ["#", "subscription", "site", "reason", "time", "detail"], rows
        )
    lines.append("")
    return lines


def budget_ledger(entries: Iterable[Any]) -> list[str]:
    entries = list(entries)
    rows = [
        [
            entry.seq,
            format_hm(entry.ts),
            entry.site,
            entry.subscription_id,
            f"#{entry.attempt}",
            f"{entry.delta:+d}",
            entry.balance_after,
            entry.reason,
        ]
        for entry in entries
    ]
    lines = [
        "## Site quota budget ledger",
        "",
        "Each `-1` is a real dispatched request that reached the local wire mock; "
        "tasks that never acquired a seat produce no ledger line.",
        "",
    ]
    lines += table(
        ["#", "time", "site", "subscription", "attempt", "Δ budget",
         "balance", "reason"],
        rows,
    )
    lines.append("")
    return lines


def call_log(calls: Iterable[CallRecord]) -> list[str]:
    rows = []
    for call in calls:
        err = call.error_type or ""
        rows.append(
            [
                call.seq,
                format_hm(call.ts),
                call.subscription_id,
                f"#{call.attempt}",
                call.url,
                call.outcome,
                call.entries if call.entries is not None else "-",
                call.version or "-",
                err or "-",
            ]
        )
    lines = [
        "## Actual scheduler task calls",
        "",
        "One row per executed `feedparser.parse(url)` invocation (the scheduler's "
        "own audit trail).",
        "",
    ]
    lines += table(
        ["#", "time", "subscription", "attempt", "URL", "outcome",
         "entries", "version", "error"],
        rows,
    )
    lines.append("")
    return lines


def wire_evidence(counts: dict[str, int], total_calls: int) -> list[str]:
    rows = [[url, count] for url, count in sorted(counts.items())]
    lines = [
        "## Wire-level evidence (`responses` call history)",
        "",
        "Independent transport-layer count of the HTTP requests actually issued "
        "through `requests` (feedparser's real HTTP layer):",
        "",
    ]
    lines += table(["URL", "actual HTTP calls"], rows)
    lines += ["", f"Total wire calls: **{total_calls}**.", ""]
    return lines


def subscription_overview(scheduler: Any) -> list[str]:
    rows = []
    for spec in scheduler.specs.values():
        state = scheduler.subscriptions[spec.id]
        site = scheduler.sites[spec.site]
        rows.append(
            [
                spec.id,
                spec.name,
                state.status,
                state.attempts,
                state.confirmed_empty_runs,
                state.last_outcome or "-",
                state.last_entries if state.last_entries is not None else "-",
                format_hm(state.next_due),
                format_hm(site.cooldown_until) if site.cooldown_until else "-",
                site.budget_remaining,
            ]
        )
    lines = [
        "## Final subscription progress and next times",
        "",
        "All times are UTC from the controlled clock (anchor 2026-12-07 08:00:00).",
        "",
    ]
    lines += table(
        [
            "id", "name", "status", "calls", "empty-confirmed",
            "last outcome", "last entries", "next check", "site cooldown to",
            "budget left",
        ],
        rows,
    )
    lines.append("")
    return lines


def verdict_table() -> list[str]:
    rows = [
        [
            "alpha-empty",
            "Yes — 1 GET /feed.xml (responses records it)",
            "-1 (limit 6 → 5 at T0)",
            "Complete: HTTP 200, Atom 1.0, `bozo=False`",
            "Yes — legal empty `<feed>` with zero entries",
            "Confirmed empty; normal cadence, no retry",
            "08:30:00 (then 09:00:00)",
        ],
        [
            "beta-broken",
            "Yes — 1 GET; headers + prefix body then IncompleteRead",
            "-1 (request was issued and bytes flowed)",
            "No — `bozo=True`, `ChunkedEncodingError/IncompleteRead`",
            "No — zero completed entries is not proof of emptiness",
            "Site cooldown 15m; retry at 08:15 with full feed → ok (2 entries)",
            "08:15:00 retry; next regular 08:45:00 → 09:15:00",
        ],
        [
            "gamma-pending",
            "No — zero HTTP calls at T0 (lost the 2 tick seats)",
            "0 (budget untouched: 6 → 6)",
            "None — the request never left the scheduler",
            "Unknown — nothing was represented",
            "Stayed due; after restart took the first free seat at 08:05 → ok (1 entry)",
            "08:05:00 first seat; next 08:35:00 → 09:05:00",
        ],
    ]
    lines = [
        "## Incident verdicts along the real request/parse path",
        "",
        "| subscription | quota consumed? | budget move | complete representation? | "
        "can this emptiness be confirmed? | corrected action | next time |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return lines


def invariants(checks: list[tuple[str, bool, str]]) -> list[str]:
    lines = ["## Verification checks", ""]
    passed = 0
    for name, ok, detail in checks:
        marker = "PASS" if ok else "FAIL"
        if ok:
            passed += 1
        lines.append(f"- **[{marker}]** `{name}` — {detail}")
    lines.append("")
    lines.append(f"**{passed}/{len(checks)} checks passed.**")
    lines.append("")
    return lines
