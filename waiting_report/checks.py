"""Executable specification of the task narrative.

``run_headline_checks`` rebuilds every issued report from the frozen offline
bundles and asserts the exact facts from the prompt. The CLI ``check`` command
and ``tests/test_waiting_report.py`` both run this same checklist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .analyze import build_issue, denominator_signature
from .util import dumps_canonical


def _check(name: str, condition: bool, detail: str = "") -> dict[str, Any]:
    return {"name": name, "ok": bool(condition), "detail": detail}


def load_spec(root: Path) -> dict[str, Any]:
    import json

    spec_path = root / "config" / "report_spec.json"
    return json.loads(spec_path.read_text(encoding="utf-8"))


def build_all_issues(root: Path, spec: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    spec = spec or load_spec(root)
    return {issue["id"]: build_issue(root, spec, issue) for issue in spec["issues"]}


def _period(report: dict[str, Any], period_id: str) -> dict[str, Any]:
    return next(period for period in report["periods"] if period["period_id"] == period_id)


def run_headline_checks(root: Path) -> list[dict[str, Any]]:
    spec = load_spec(root)
    reports = build_all_issues(root, spec)
    checks: list[dict[str, Any]] = []

    v1 = reports["WRR-20261201-W1-V1"]
    v2 = reports["WRR-20261201-W1-V2"]
    w2_issue = reports["WRR-20261202-W2"]
    all_issue = reports["WRR-20261203-ALL"]

    w1_v1 = _period(v1, "w1-20261201")
    old_v1 = w1_v1["stations"]["old-mill"]
    new_v1 = w1_v1["stations"]["new-line"]
    joint_v1 = w1_v1["joint"]

    checks.append(_check(
        "W1-v1 旧站分母 10 且 200/300ms 累计为 4/8",
        old_v1["denominator_certified"] == 10
        and old_v1["primary_verdict"]["lower_bucket"]["cumulative"] == 4
        and old_v1["primary_verdict"]["upper_bucket"]["cumulative"] == 8
        and old_v1["primary_verdict"]["lower"] == 4
        and old_v1["primary_verdict"]["upper"] == 8,
        f"denom={old_v1['denominator_certified']}, "
        f"bounds=[{old_v1['primary_verdict']['lower']},"
        f"{old_v1['primary_verdict']['upper']}]",
    ))
    checks.append(_check(
        "W1-v1 新站同窗分母 8 且 0.25s 精确 5",
        new_v1["denominator_certified"] == 8
        and new_v1["primary_verdict"]["status"] == "exact"
        and new_v1["primary_verdict"]["exact"] == 5,
        f"denom={new_v1['denominator_certified']}, "
        f"exact={new_v1['primary_verdict'].get('exact')}",
    ))
    checks.append(_check(
        "W1-v1 两站合计只发布区间 9–13 且无确定值",
        joint_v1["status"] == "interval"
        and joint_v1["bounds"] == {"lower": 9, "upper": 13}
        and joint_v1.get("compliant_exact") is None,
        f"status={joint_v1['status']}, bounds={joint_v1.get('bounds')}",
    ))
    constraint = joint_v1["constraints"][0] if joint_v1["constraints"] else {}
    bucket_displays = [
        constraint.get("lower_bucket", {}).get("display"),
        constraint.get("upper_bucket", {}).get("display"),
    ]
    checks.append(_check(
        "W1-v1 区间点名掣肘旧站与 200ms/300ms 桶",
        len(joint_v1["constraints"]) == 1
        and constraint.get("station_id") == "old-mill"
        and bucket_displays == ["200 ms", "300 ms"]
        and constraint.get("missing_aligned_boundary", {}).get("display") == "250 ms",
        f"constraints={[(c['station_id'], c['lower_bucket']['display'], c['upper_bucket']['display']) for c in joint_v1['constraints']]}",
    ))
    shared = joint_v1.get("shared_window") or {}
    checks.append(_check(
        "W1-v1 共有窗即两站对齐的 00:00–01:00 三段边界",
        len(shared.get("intervals", [])) == 2
        and shared["start"] == "2026-12-01T00:00:00Z"
        and shared["end"] == "2026-12-01T01:00:00Z"
        and joint_v1["denominators_by_station"] == {"old-mill": 10, "new-line": 8},
        str(shared.get("intervals")),
    ))

    w1_v2 = _period(v2, "w1-20261201")
    old_v2 = w1_v2["stations"]["old-mill"]
    joint_v2 = w1_v2["joint"]
    profile = old_v2.get("certified_profile") or {}
    checks.append(_check(
        "W1-v2 晚到 250ms 认证档证明同段 6 件且与常规档一致",
        bool(profile.get("consistent"))
        and profile.get("verdict", {}).get("exact") == 6
        and "certified-250ms" in profile.get("source_ref", "")
        and old_v2["primary_evidence"] == "certified_profile",
        f"profile_exact={profile.get('verdict', {}).get('exact')}, "
        f"consistent={profile.get('consistent')}",
    ))
    checks.append(_check(
        "W1-v2 更正后两站合计确数 11",
        joint_v2["status"] == "exact" and joint_v2["compliant_exact"] == 11,
        f"status={joint_v2['status']}, exact={joint_v2.get('compliant_exact')}",
    ))
    checks.append(_check(
        "更正前 V1 档案不受 b02 影响仍为 9–13",
        _period(v1, "w1-20261201")["joint"]["bounds"] == {"lower": 9, "upper": 13},
        "immutable edition replay",
    ))

    w2 = _period(w2_issue, "w2-20261202")
    old_w2 = w2["stations"]["old-mill"]
    new_w2 = w2["stations"]["new-line"]
    joint_w2 = w2["joint"]
    new_breaks = new_w2["breaks"]
    break_event = new_breaks[0] if new_breaks else {}
    naive = new_w2.get("naive_head_tail") or {}
    checks.append(_check(
        "W2 新站跨断点（身份换程+缺抓）被认证规则拒绝",
        len(new_breaks) == 1
        and break_event.get("identity_changed") is True
        and "IDENTITY_CHANGED" in break_event.get("reasons", [])
        and "MISSING_SCRAPE" in break_event.get("reasons", [])
        and break_event.get("interval") == ["2026-12-02T09:20:00Z", "2026-12-02T09:40:00Z"]
        and break_event.get("missing_slots") == 1
        and any(slot.get("estimated_slot") == "2026-12-02T09:30:00Z"
                for slot in new_w2["missing_slots"]),
        f"breaks={[(b['interval'], b['reasons'], b['missing_slots']) for b in new_breaks]}",
    ))
    checks.append(_check(
        "W2 头尾桶递增的端点差被识别为不可认证反例（朴素 9 件/0.25s=5 被弃用）",
        naive.get("buckets_monotonic_across_endpoints") is True
        and naive.get("head_tail_count_growth") == 9
        and naive.get("naive_verdict", {}).get("exact") == 5
        and naive.get("certified") is False,
        f"naive={ {k: naive.get(k) for k in ('head_count','tail_count','head_tail_count_growth')} }",
    ))
    checks.append(_check(
        "W2 共有窗只含四个同边界认证段，合计区间 10–14 且掣肘旧站",
        joint_w2["status"] == "interval"
        and joint_w2["bounds"] == {"lower": 10, "upper": 14}
        and len(joint_w2["shared_window"]["intervals"]) == 4
        and joint_w2["denominators_by_station"] == {"old-mill": 7, "new-line": 12}
        and joint_w2["constraints"][0]["station_id"] == "old-mill"
        and [joint_w2["constraints"][0]["lower_bucket"]["cumulative"],
             joint_w2["constraints"][0]["upper_bucket"]["cumulative"]] == [2, 6],
        f"bounds={joint_w2.get('bounds')}, denoms={joint_w2.get('denominators_by_station')}",
    ))
    checks.append(_check(
        "W2 单站数据仍可分别查询：旧站 13 件全认证；新站两条身份链 7+5",
        old_w2["denominator_certified"] == 13
        and old_w2["primary_verdict"]["lower"] == 5
        and old_w2["primary_verdict"]["upper"] == 11
        and len(old_w2["scrapes"]) == 7
        and [chain["denominator"] for chain in new_w2["chains"]] == [7, 5]
        and len(new_w2["scrapes"]) == 6,
        f"old_denom={old_w2['denominator_certified']}, "
        f"new_chains={[c['denominator'] for c in new_w2['chains']]}",
    ))

    w3 = _period(all_issue, "w3-20261203")
    checks.append(_check(
        "W3 只有旧站单站窗（分母 6，区间 2–4），不产生两站合计",
        w3["joint"]["status"] == "single_station_window"
        and list(w3["stations"].keys()) == ["old-mill"]
        and w3["stations"]["old-mill"]["denominator_certified"] == 6
        and w3["stations"]["old-mill"]["primary_verdict"]["lower"] == 2
        and w3["stations"]["old-mill"]["primary_verdict"]["upper"] == 4,
        f"joint={w3['joint']['status']}",
    ))
    checks.append(_check(
        "补入 W3 后 W1/W2 各站日期口径与 W2 版次逐格一致",
        _period(all_issue, "w1-20261201") == _period(w2_issue, "w1-20261201")
        and _period(all_issue, "w2-20261202") == _period(w2_issue, "w2-20261202"),
        "deep-equal period reports",
    ))
    checks.append(_check(
        "同一档案重放两次的分母签名完全相同",
        denominator_signature(v1) == denominator_signature(build_issue(root, spec, spec["issues"][0]))
        and dumps_canonical(build_issue(root, spec, spec["issues"][0]))
        == dumps_canonical(v1),
        "deterministic rebuild",
    ))
    return checks


def format_checks(checks: list[dict[str, Any]]) -> str:
    lines = []
    passed = sum(1 for check in checks if check["ok"])
    for check in checks:
        marker = "PASS" if check["ok"] else "FAIL"
        lines.append(f"[{marker}] {check['name']}")
        if not check["ok"] or check.get("detail"):
            lines.append(f"       {check.get('detail', '')}")
    lines.append(f"\n{passed}/{len(checks)} 项头条核对通过")
    return "\n".join(lines)
