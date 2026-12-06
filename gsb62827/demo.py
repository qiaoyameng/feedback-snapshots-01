"""End-to-end GSB-62827 scenario demonstration.

Runs the complete incident → restart → recovery narrative with local
``responses`` feeds and a controlled clock, then verifies every required
invariant and writes a Markdown evidence report plus the persisted state.

Run from the repository root::

    .venv/bin/python -m gsb62827.demo
    .venv/bin/python -m gsb62827.demo --out-dir gsb62827/evidence

The process exits non-zero if any verification check fails.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import responses

from . import report as report_render
from .clock import FakeClock, T0, format_hm
from .fetcher import FeedparserFetcher
from .legacy import simulate_legacy_alpha
from .scheduler import Scheduler
from .scenario import (
    BUDGET_LIMITS,
    SEATS_PER_TICK,
    EMPTY_ATOM,
    URL_ALPHA,
    LocalFeedScript,
    build_specs,
    wire_call_counts,
)

# Scripted timeline (all offsets from the 08:00:00 UTC anchor).
T_RESTART = T0 + 300      # 08:05 — session restart, Gamma's first seat
T_COOLDOWN_PROBE = T0 + 600  # 08:10 — Beta still cooling
T_BETA_RETRY = T0 + 900   # 08:15 — Beta cooldown ends, full read succeeds
T_ALPHA_SCHEDULED = T0 + 1800  # 08:30 — Alpha's regular next check
T_GAMMA_SCHEDULED = T0 + 2100  # 08:35 — Gamma's regular cadence
T_BETA_SCHEDULED = T0 + 2700   # 08:45 — Beta's regular cadence

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = PACKAGE_DIR / "evidence"


def _check(name: str, ok: bool, detail: str) -> tuple[str, bool, str]:
    return name, bool(ok), detail


def run(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "state.json"
    if state_path.exists():
        state_path.unlink()

    specs = build_specs()
    alpha_spec = specs[0]
    lines: list[str] = []

    def emit(text: str = "") -> None:
        lines.append(text)
        print(text)

    emit("# GSB-62827 — Three Feedparser subscriptions, zero-item duty report")
    emit()
    emit(
        "Controlled clock anchored at **2026-12-07 08:00:00 UTC**; all feeds are "
        "served locally by `responses` and parsed by the unmodified "
        "`feedparser.parse` request/parse path."
    )
    emit()
    emit("## 结论摘要")
    emit()
    emit(
        "- **空订阅 Alpha（`empty.test`）**：08:00 的真实请求返回 HTTP 200、"
        "完整 Atom 1.0、`bozo=False`、0 条 entry —— 空表示可确认；之后严格按 "
        "30 分钟节拍在 08:30 做例行复查，全程只有 2 次调用，空结果不触发任何"
        "额外重试。"
    )
    emit(
        "- **中断订阅 Beta（`broken.test`）**：08:00 请求确实发出并消耗 1 次站点"
        "配额；响应头（含完整 `Content-Length`）已读到，正文只到前缀即断，"
        "feedparser 经真实 `requests` 路径得到 `ChunkedEncodingError / "
        "IncompleteRead`、`bozo=True` —— 完整表示未取得，「0 条」不能确认空；"
        "该站点冷却 15 分钟，08:15 重试读到完整 feed（2 条）成功。"
    )
    emit(
        "- **未发订阅 Gamma（`pending.test`）**：08:00 节拍只有 2 个派发席位，"
        "被 Alpha、Beta 取得，Gamma 根本未发、配额 6/6 未动、`responses` 无记录；"
        "会话重启后 08:05 的新节拍为它发出首次请求，完整 feed（1 条）成功。"
    )
    emit(
        "- **冷却隔离与重启续跑**：Beta 站点冷却到 08:15 期间，另一站点的 "
        "Gamma 在 08:05 照常派发；每次节拍后状态原子写入 `state.json`，重启的"
        "新调度器按各自实际 `attempts`、`next_due`、冷却截止与预算余额继续。"
    )
    emit(
        "- **预算 / 调用 / 下次时间对账**：全时间线 7 次任务调用 = 7 条预算"
        "流水 = `responses` 记录的 7 次真实 HTTP 调用；期初每站点预算 6，期末"
        "余额 `empty.test=4`、`broken.test=3`、`pending.test=4`；下次检查分别为"
        " Alpha 09:00、Gamma 09:05、Beta 09:15（UTC）。"
    )
    emit()

    # ------------------------------------------------------------------
    # Legacy policy contrast in an isolated transport mock.
    # ------------------------------------------------------------------
    with responses.RequestsMock() as legacy_rsp:
        legacy_rsp.add(
            responses.GET,
            URL_ALPHA,
            body=EMPTY_ATOM,
            status=200,
            content_type="application/atom+xml",
        )
        legacy = simulate_legacy_alpha(alpha_spec, clock_now=T0)
    legacy_lines = legacy.render()
    lines.extend(legacy_lines)
    for rendered in legacy_lines:
        print(rendered)

    checks: list[tuple[str, bool, str]] = []

    # ------------------------------------------------------------------
    # Corrected scenario: one shared local transport for the whole narrative.
    # ------------------------------------------------------------------
    script = LocalFeedScript(broken_first_failures=1)
    with responses.RequestsMock() as rsp:
        script.install(rsp)
        fetcher = FeedparserFetcher()

        # ---- Session 1: the original 08:00 duty tick -------------------
        clock1 = FakeClock(T0)
        sched1 = Scheduler.create(
            clock1,
            fetcher,
            specs,
            BUDGET_LIMITS,
            seats_per_tick=SEATS_PER_TICK,
            state_path=state_path,
        )
        report1 = sched1.tick(T0)
        sched1.save()

        emit("## Session 1 — initial duty tick @ 08:00:00")
        emit()
        for line in report_render.tick_section(
            "three due subscriptions, two tick seats",
            report1.ts,
            report1.dispatched,
            report1.skipped,
        ):
            emit(line)

        wire_s1 = wire_call_counts(rsp)
        alpha_s1 = sched1.calls_for("alpha-empty")
        beta_s1 = sched1.calls_for("beta-broken")
        gamma_s1 = sched1.calls_for("gamma-pending")
        gamma_skip_s1 = [
            skip for skip in sched1.skips if skip.subscription_id == "gamma-pending"
        ]

        checks.append(
            _check(
                "alpha-t0-confirmed-empty",
                len(alpha_s1) == 1
                and alpha_s1[0].outcome == "confirmed_empty"
                and alpha_s1[0].bozo is False
                and alpha_s1[0].entries == 0
                and alpha_s1[0].version == "atom10"
                and alpha_s1[0].status == 200,
                "Alpha's real parse is non-bozo Atom 1.0 with 0 entries "
                "(complete representation -> emptiness confirmed).",
            )
        )
        checks.append(
            _check(
                "beta-t0-interrupted-after-headers",
                len(beta_s1) == 1
                and beta_s1[0].outcome == "interrupted"
                and beta_s1[0].bozo is True
                and bool(beta_s1[0].error_type),
                f"Beta's first call: bozo=True, "
                f"{beta_s1[0].error_type if beta_s1 else 'no call'} — "
                "headers + partial body then IncompleteRead; quota spent, "
                "representation incomplete.",
            )
        )
        checks.append(
            _check(
                "gamma-t0-never-sent-and-uncharged",
                gamma_s1 == []
                and bool(gamma_skip_s1)
                and gamma_skip_s1[0].reason == "no_seat"
                and sched1.budget_balance("pending.test") == BUDGET_LIMITS[
                    "pending.test"
                ]
                and "http://pending.test/feed.xml" not in wire_s1,
                "Gamma lost the 2-seat tick lottery: no parse call, no budget "
                "charge (6/6), no wire request; skip reason=no_seat.",
            )
        )
        checks.append(
            _check(
                "session1-wire-calls-match-dispatches",
                wire_s1.get("http://empty.test/feed.xml") == 1
                and wire_s1.get("http://broken.test/feed.xml") == 1
                and "http://pending.test/feed.xml" not in wire_s1,
                f"wire counts after T0: {wire_s1}.",
            )
        )
        checks.append(
            _check(
                "session1-next-times",
                sched1.subscriptions["alpha-empty"].next_due == T0 + 1800
                and sched1.subscriptions["beta-broken"].next_due == T0 + 900
                and sched1.sites["broken.test"].cooldown_until == T0 + 900
                and sched1.subscriptions["gamma-pending"].next_due == T0,
                "Alpha next=08:30 (normal cadence, no retry); Beta retry+cooldown "
                "until 08:15; Gamma stays due at 08:00.",
            )
        )

        # ---- Session restart at 08:05: state restored from disk --------
        clock2 = FakeClock(T_RESTART)
        sched2 = Scheduler.restore(state_path, clock2, fetcher)
        restored_attempts = {
            sid: state.attempts for sid, state in sched2.subscriptions.items()
        }
        report2 = sched2.tick(T_RESTART)
        beta_calls_during_cooldown = len(sched2.calls_for("beta-broken"))

        emit("## Session 2 — restart at 08:05:00, resume from persisted progress")
        emit()
        emit(
            f"Restored state from `{state_path.name}`: attempts after restart = "
            f"{restored_attempts}. The controlled clock resumes at "
            f"{format_hm(T_RESTART)}."
        )
        emit()
        for line in report_render.tick_section(
            "first tick after restart — Gamma's due first seat",
            report2.ts,
            report2.dispatched,
            report2.skipped,
        ):
            emit(line)

        gamma_first = sched2.calls_for("gamma-pending")[-1] if (
            sched2.calls_for("gamma-pending")
        ) else None
        checks.append(
            _check(
                "restart-continues-per-actual-progress",
                restored_attempts == {
                    "alpha-empty": 1,
                    "beta-broken": 1,
                    "gamma-pending": 0,
                },
                "Persisted counters reload: Alpha/Beta have one real attempt; "
                "Gamma still has zero.",
            )
        )
        checks.append(
            _check(
                "gamma-gets-its-first-seat",
                report2.dispatched_ids == ["gamma-pending"]
                and gamma_first is not None
                and gamma_first.ts == T_RESTART
                and gamma_first.outcome == "feed_ok"
                and gamma_first.entries == 1,
                "At 08:05 the fresh tick seats are free; Gamma's first real "
                "fetch returns the complete feed with 1 entry.",
            )
        )
        checks.append(
            _check(
                "beta-cooldown-keeps-other-sites-dispatchable",
                sched2.sites["broken.test"].cooldown_until == T0 + 900
                and T_RESTART < sched2.sites["broken.test"].cooldown_until
                and beta_calls_during_cooldown == 1,
                "broken.test is cooling until 08:15 but pending.test (another "
                "site) dispatches Gamma normally at 08:05.",
            )
        )

        # ---- 08:10 cooldown probe: nothing due --------------------------
        report3 = sched2.tick(T_COOLDOWN_PROBE)
        emit("### Tick @ 08:10:00 — cooldown window probe")
        emit()
        if not report3.dispatched and not report3.skipped:
            emit(
                "No due items: Beta's retry is anchored at its cooldown end "
                "(08:15), Alpha's regular check is 08:30, Gamma's is 08:35. "
                "No calls and no quota movement."
            )
        else:
            for line in report_render.tick_section(
                "cooldown probe",
                report3.ts,
                report3.dispatched,
                report3.skipped,
            ):
                emit(line)
        emit()
        checks.append(
            _check(
                "0810-tick-makes-no-calls",
                not report3.dispatched and not report3.skipped,
                "The 08:10 sweep issues zero requests; cooldown/schedule gates "
                "hold.",
            )
        )

        # ---- 08:15 Beta retry succeeds -----------------------------------
        report4 = sched2.tick(T_BETA_RETRY)
        for line in report_render.tick_section(
            "Beta cooldown ends; interrupted feed re-read with the complete "
            "local response",
            report4.ts,
            report4.dispatched,
            report4.skipped,
        ):
            emit(line)
        beta_calls = sched2.calls_for("beta-broken")
        checks.append(
            _check(
                "beta-interrupted-read-succeeds-later",
                len(beta_calls) >= 2
                and beta_calls[0].outcome == "interrupted"
                and beta_calls[1].ts == T_BETA_RETRY
                and beta_calls[1].outcome == "feed_ok"
                and beta_calls[1].bozo is False
                and beta_calls[1].entries == 2
                and beta_calls[1].version == "atom10"
                and sched2.sites["broken.test"].cooldown_until == 0.0,
                "Beta attempt #2 at 08:15 parses the full Atom feed (2 entries, "
                "non-bozo); cooldown clears and normal cadence resumes.",
            )
        )

        # ---- 08:30 Alpha regular scheduled check ------------------------
        report5 = sched2.tick(T_ALPHA_SCHEDULED)
        for line in report_render.tick_section(
            "Alpha's regular next check (cadence, not a retry) on the "
            "confirmed-empty feed",
            report5.ts,
            report5.dispatched,
            report5.skipped,
        ):
            emit(line)
        alpha_calls = sched2.calls_for("alpha-empty")
        checks.append(
            _check(
                "alpha-empty-dispatched-only-on-cadence",
                [call.ts for call in alpha_calls] == [T0, T_ALPHA_SCHEDULED]
                and all(call.outcome == "confirmed_empty" for call in alpha_calls)
                and sched2.subscriptions["alpha-empty"].confirmed_empty_runs == 2,
                "Alpha has exactly two calls at 08:00 and 08:30 (the regular "
                "interval); the empty result never triggers an extra retry.",
            )
        )

        # ---- 08:35 Gamma regular cadence --------------------------------
        report6 = sched2.tick(T_GAMMA_SCHEDULED)
        for line in report_render.tick_section(
            "Gamma's regular cadence check after its first seat",
            report6.ts,
            report6.dispatched,
            report6.skipped,
        ):
            emit(line)

        # ---- 08:45 Beta regular cadence ----------------------------------
        report7 = sched2.tick(T_BETA_SCHEDULED)
        for line in report_render.tick_section(
            "Beta steady-state cadence fetch",
            report7.ts,
            report7.dispatched,
            report7.skipped,
        ):
            emit(line)

        # ---- Final evidence tables ---------------------------------------
        wire_final = wire_call_counts(rsp)
        total_wire = len(rsp.calls)

        emit("## Evidence")
        emit()
        for line in report_render.budget_ledger(sched2.budget_entries):
            emit(line)
        for line in report_render.call_log(sched2.calls):
            emit(line)
        for line in report_render.wire_evidence(wire_final, total_wire):
            emit(line)
        for line in report_render.subscription_overview(sched2):
            emit(line)
        for line in report_render.verdict_table():
            emit(line)

        # ---- Cross-cutting invariant checks ------------------------------
        gamma_calls = sched2.calls_for("gamma-pending")
        beta_final = sched2.calls_for("beta-broken")

        checks.append(
            _check(
                "cadence-gaps-are-exact",
                [c.ts for c in alpha_calls] == [T0, T0 + 1800]
                and [c.ts for c in gamma_calls] == [T_RESTART, T_GAMMA_SCHEDULED]
                and [c.ts for c in beta_final]
                == [T0, T_BETA_RETRY, T_BETA_SCHEDULED],
                "Alpha gaps = 1800s; Gamma first gap = 1800s from its first seat; "
                "Beta: 900s failure-retry then 1800s regular cadence.",
            )
        )
        final_next = {
            sid: state.next_due for sid, state in sched2.subscriptions.items()
        }
        checks.append(
            _check(
                "final-next-times",
                final_next == {
                    "alpha-empty": T0 + 3600,   # 09:00
                    "beta-broken": T0 + 4500,   # 09:15
                    "gamma-pending": T0 + 3900,  # 09:05
                },
                "Next checks: Alpha 09:00:00, Gamma 09:05:00, Beta 09:15:00 UTC.",
            )
        )
        expected_balances = {
            "empty.test": BUDGET_LIMITS["empty.test"] - 2,
            "broken.test": BUDGET_LIMITS["broken.test"] - 3,
            "pending.test": BUDGET_LIMITS["pending.test"] - 2,
        }
        checks.append(
            _check(
                "budget-ledger-matches-executed-calls",
                len(sched2.budget_entries) == len(sched2.calls) == total_wire == 7
                and {
                    site: state.budget_remaining
                    for site, state in sched2.sites.items()
                }
                == expected_balances,
                f"7 charges = 7 scheduler calls = 7 wire calls; closing balances "
                f"{expected_balances} (opening 6 each).",
            )
        )
        checks.append(
            _check(
                "wire-history-matches-scheduler-audit",
                wire_final
                == {
                    "http://empty.test/feed.xml": 2,
                    "http://broken.test/feed.xml": 3,
                    "http://pending.test/feed.xml": 2,
                },
                f"responses per-URL counts {wire_final} equal the scheduler's "
                "per-subscription attempt counts.",
            )
        )
        checks.append(
            _check(
                "legacy-policy-over-dispatches-and-misses-slot",
                len(legacy.calls) == 2
                and legacy.calls[0].outcome == "confirmed_empty"
                and legacy.grid_slot_missed is True
                and legacy.rescheduled_next > legacy.grid_slot,
                f"Legacy naive retry issues a 2nd Alpha call at "
                f"{format_hm(legacy.retry_ts)} and re-anchors next check to "
                f"{format_hm(legacy.rescheduled_next)} > grid slot "
                f"{format_hm(legacy.grid_slot)} -> the 08:30 check is missed.",
            )
        )

        # ---- Persistence round-trip: a third session can load final state --
        sched2.save()
        sched3 = Scheduler.restore(state_path, FakeClock(T0 + 4500), fetcher)
        checks.append(
            _check(
                "final-state-persists-and-reloads",
                len(sched3.calls) == 7
                and sched3.subscriptions["alpha-empty"].next_due == T0 + 3600
                and sched3.subscriptions["beta-broken"].status
                == "ok_with_entries"
                and sched3.sites["broken.test"].budget_remaining == 3,
                f"`{state_path.name}` reloads with all counters, balances and "
                "next times intact for the next session.",
            )
        )

    for line in report_render.invariants(checks):
        emit(line)

    report_text = "\n".join(lines) + "\n"
    (out_dir / "report.md").write_text(report_text, encoding="utf-8")
    print(f"\nReport written to {out_dir / 'report.md'}")
    print(f"Persistent state written to {state_path}")

    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print(f"\n{len(failed)} check(s) failed: {failed}", file=sys.stderr)
        return 1
    print(f"\nAll {len(checks)} scenario checks passed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the GSB-62827 feed dispatch scenario."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for report.md and state.json "
        f"(default: {DEFAULT_OUT_DIR})",
    )
    args = parser.parse_args(argv)
    return run(args.out_dir)


if __name__ == "__main__":
    raise SystemExit(main())
