"""Command line entry point for the offline waiting-time compliance report.

Examples
--------
python -m waiting_report.cli generate
python -m waiting_report.cli issue-all
python -m waiting_report.cli reopen WRR-20261201-W1-V1
python -m waiting_report.cli replay WRR-20261201-W1-V1 --times 2
python -m waiting_report.cli check
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import WORKSPACE_ROOT
from .analyze import build_issue, denominator_signature
from .checks import format_checks, run_headline_checks
from .fixtures import generate_all
from .render import render_report_md, write_editions_index, write_issue_report
from .util import dumps_canonical


def _resolve_root(args_root: str | None) -> Path:
    return Path(args_root).resolve() if args_root else WORKSPACE_ROOT


def _load_spec(spec_path: str | None, root: Path) -> dict[str, Any]:
    path = Path(spec_path).resolve() if spec_path else root / "config" / "report_spec.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _find_issue(spec: dict[str, Any], issue_id: str) -> dict[str, Any]:
    for issue in spec["issues"]:
        if issue["id"] == issue_id:
            return issue
    raise SystemExit(f"spec 中找不到版次 {issue_id!r}；可选: {[i['id'] for i in spec['issues']]}")


def cmd_generate(root: Path, _args: argparse.Namespace) -> int:
    files = generate_all(root)
    bundle_dir = root / "offline_scrapes" / "bundles"
    bundle_ids = sorted(path.name for path in bundle_dir.iterdir() if path.is_dir())
    txt_count = sum(1 for path in files if path.suffix == ".txt")
    print(f"已用 prometheus_client 实吐文本生成 {txt_count} 个抓取文本与 {len(bundle_ids)} 个档案清单：")
    for bundle_id in bundle_ids:
        print(f"  offline_scrapes/bundles/{bundle_id}")
    return 0


def cmd_issue(root: Path, spec: dict[str, Any], issue_id: str) -> int:
    issue = _find_issue(spec, issue_id)
    report = build_issue(root, spec, issue)
    json_path, md_path = write_issue_report(root, report)
    print(f"已签发 {report['report_id']}（{report.get('edition')}）")
    print(f"  JSON: {json_path.relative_to(root)}")
    print(f"  小报: {md_path.relative_to(root)}")
    for period in report["periods"]:
        joint = period["joint"]
        print(f"  - {period['period_id']}: {joint['status']} / {joint['display']}")
    return 0


def cmd_issue_all(root: Path, spec: dict[str, Any]) -> int:
    reports = []
    for issue in spec["issues"]:
        report = build_issue(root, spec, issue)
        write_issue_report(root, report)
        reports.append(report)
        joint_text = "; ".join(
            f"{period['period_id']}={period['joint']['status']}:"
            f"{period['joint'].get('compliant_exact') or period['joint'].get('bounds')}"
            for period in report["periods"]
        )
        print(f"已签发 {report['report_id']}: {joint_text}")
    index_path = write_editions_index(root, spec, reports)
    print(f"版次索引: {index_path.relative_to(root)}")
    print(f"小报总览: reports/SUMMARY.md")
    return 0


def cmd_reopen(root: Path, issue_id: str, as_json: bool) -> int:
    issue_dir = root / "reports" / "issues" / issue_id
    json_path = issue_dir / "report.json"
    md_path = issue_dir / "report.md"
    if as_json:
        if not json_path.is_file():
            raise SystemExit(f"找不到已签发报告 {json_path}，请先运行 issue-all")
        print(json_path.read_text(encoding="utf-8"), end="")
        return 0
    if md_path.is_file():
        print(md_path.read_text(encoding="utf-8"))
        return 0
    if json_path.is_file():
        report = json.loads(json_path.read_text(encoding="utf-8"))
        print(render_report_md(report))
        return 0
    raise SystemExit(f"找不到版次 {issue_id} 的已签发报告（{issue_dir}），请先运行 issue-all")


def replay_issue(
    root: Path,
    spec: dict[str, Any],
    issue_id: str,
    times: int = 2,
) -> dict[str, Any]:
    issue = _find_issue(spec, issue_id)
    stored_path = root / "reports" / "issues" / issue_id / "report.json"
    stored_report = (
        json.loads(stored_path.read_text(encoding="utf-8")) if stored_path.is_file() else None
    )

    runs = []
    fresh_reports = []
    for _ in range(max(1, times)):
        fresh = build_issue(root, spec, issue)
        fresh_reports.append(fresh)
        runs.append(denominator_signature(fresh))

    denominators_stable = all(run == runs[0] for run in runs[1:])
    canonical_stable = all(
        dumps_canonical(report) == dumps_canonical(fresh_reports[0]) for report in fresh_reports[1:]
    )
    stored_matches = (
        stored_report is not None
        and dumps_canonical(stored_report) == dumps_canonical(fresh_reports[0])
    )

    evidence = {
        "issue_id": issue_id,
        "times": times,
        "denominator_signature_runs": runs,
        "denominators_identical_across_runs": denominators_stable,
        "canonical_reports_identical_across_runs": canonical_stable,
        "stored_issue_matches_replay": stored_matches,
        "replay_ok": denominators_stable and canonical_stable and stored_matches,
        "pinned_bundles": issue["bundles"],
    }
    replay_dir = root / "reports" / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)
    evidence_path = replay_dir / f"{issue_id}.json"
    evidence_path.write_text(dumps_canonical(evidence), encoding="utf-8")
    return evidence


def cmd_replay(root: Path, spec: dict[str, Any], issue_id: str, times: int) -> int:
    evidence = replay_issue(root, spec, issue_id, times=times)
    print(
        f"重放 {issue_id} {times} 次：分母签名一致="
        f"{evidence['denominators_identical_across_runs']}，"
        f"规范报告一致={evidence['canonical_reports_identical_across_runs']}，"
        f"与签发档一致={evidence['stored_issue_matches_replay']}"
    )
    print(f"证据: reports/replay/{issue_id}.json")
    if not evidence["replay_ok"]:
        print("重放校验失败", file=sys.stderr)
        return 1
    first_run = evidence["denominator_signature_runs"][0]
    for period in first_run:
        print(f"  {period['period_id']} joint={period['joint_status']} "
              f"exact={period['joint_exact']} bounds={period['joint_bounds']}")
        for sid, station in period["stations"].items():
            print(f"    - {sid}: denominator={station['denominator']} "
                  f"primary={station['primary']['status']} "
                  f"[{station['primary']['lower']},{station['primary']['upper']}] "
                  f"exact={station['primary']['exact']}")
    return 0


def cmd_check(root: Path) -> int:
    checks = run_headline_checks(root)
    print(format_checks(checks))
    return 0 if all(check["ok"] for check in checks) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="waiting_report",
        description="离线 Prometheus 抓取的两厂等候时长达标合报表（版次化、可重放）。",
    )
    parser.add_argument("--root", help="工作区根目录（默认为包所在仓库根）")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("generate", help="用 prometheus_client 重新生成全部离线抓取文本")

    issue_parser = subparsers.add_parser("issue", help="签发单个版次")
    issue_parser.add_argument("--issue", required=True, help="版次 ID")
    issue_parser.add_argument("--spec", help="report_spec.json 路径")

    all_parser = subparsers.add_parser("issue-all", help="签发 spec 中全部版次并写总览")
    all_parser.add_argument("--spec", help="report_spec.json 路径")

    reopen_parser = subparsers.add_parser("reopen", help="按版次重开已签发小报")
    reopen_parser.add_argument("issue_id")
    reopen_parser.add_argument("--json", action="store_true", help="输出 report.json")
    reopen_parser.add_argument("--spec", help="report_spec.json 路径")

    replay_parser = subparsers.add_parser("replay", help="从钉住的档案重放并比较分母")
    replay_parser.add_argument("issue_id")
    replay_parser.add_argument("--times", type=int, default=2)
    replay_parser.add_argument("--spec", help="report_spec.json 路径")

    subparsers.add_parser("check", help="运行任务头条的可执行核对")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = _resolve_root(getattr(args, "root", None))

    if args.command == "generate":
        return cmd_generate(root, args)
    if args.command == "check":
        return cmd_check(root)
    if args.command == "reopen":
        return cmd_reopen(root, args.issue_id, args.json)

    spec = _load_spec(getattr(args, "spec", None), root)
    if args.command == "issue":
        return cmd_issue(root, spec, args.issue)
    if args.command == "issue-all":
        return cmd_issue_all(root, spec)
    if args.command == "replay":
        return cmd_replay(root, spec, args.issue_id, args.times)
    parser.error(f"未知命令 {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
