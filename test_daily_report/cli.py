"""``python -m test_daily_report`` 命令行入口。

子命令：

* ``scenario`` 运行内置四阶段场景自检并打印各检查点；
* ``build --data-dir DIR`` 从索引/制品/摘要/待核 JSON 构建一份日报；
* ``gitlab --url URL --project ID --pipeline ID`` 用 python-gitlab 拉取两个报告。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from .index import load_index
from .ingest import ReportStore
from .reconcile import build_daily_report
from .render import render_json, render_markdown
from .scenario import format_scenario_report, run_scenario


def _load_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_from_data_dir(data_dir: Path) -> ReportStore:
    index_path = data_dir / "artifact_index.json"
    if not index_path.exists():
        index_path = data_dir / "index.json"
    store = ReportStore(index=load_index(index_path))

    summaries_dir = data_dir / "summaries"
    if summaries_dir.is_dir():
        for path in sorted(summaries_dir.glob("*.json")):
            store.ingest_summary(_load_json_file(path))

    jobs_dir = data_dir / "jobs"
    if jobs_dir.is_dir():
        for path in sorted(jobs_dir.glob("*.json")):
            payload = _load_json_file(path)
            job_id = payload.get("job_id")
            if job_id is None:
                stem = path.stem
                digits = "".join(ch for ch in stem if ch.isdigit())
                job_id = int(digits) if digits else None
            if job_id is None:
                store.warn(f"无法从 {path.name} 确定 job ID，已跳过")
                continue
            store.ingest_job_report(int(job_id), payload)

    for pending_name in ("unattributed.json", "pending.json"):
        pending_path = data_dir / pending_name
        if pending_path.exists():
            raw = _load_json_file(pending_path)
            items = (
                raw
                if isinstance(raw, list)
                else raw.get("items") or raw.get("entries") or [raw]
            )
            for item in items:
                if isinstance(item, dict):
                    store.ingest_unattributed_item(item)
    return store


def _cmd_scenario(args: argparse.Namespace) -> int:
    result = run_scenario(args.data_dir)
    print(format_scenario_report(result, final_markdown=args.print_report))
    if args.save_md:
        Path(args.save_md).write_text(result.stages[-1].markdown, encoding="utf-8")
        print(f"\n最终日报已写入 {args.save_md}")
    return 0 if result.ok else 1


def _cmd_build(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    store = _build_from_data_dir(data_dir)
    report = build_daily_report(store, pipeline_id=args.pipeline)
    if args.format == "json":
        output = render_json(report)
    else:
        output = render_markdown(report)
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"日报已写入 {args.out}")
    else:
        print(output)
    return 0


def _cmd_gitlab(args: argparse.Namespace) -> int:
    from .gitlab_source import build_client, fetch_pipeline_reports

    token = (
        args.token or os.environ.get("GITLAB_TOKEN") or os.environ.get("PRIVATE_TOKEN")
    )
    client = build_client(args.url, token=token)
    reports = fetch_pipeline_reports(client, args.project, args.pipeline)
    print(json.dumps(reports, ensure_ascii=False, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="test_daily_report", description="GitLab 流水线测试日报汇报过程"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scenario_parser = subparsers.add_parser("scenario", help="运行内置四阶段场景自检")
    scenario_parser.add_argument(
        "--data-dir", default=None, help="场景数据目录（默认使用包内 scenario_data）"
    )
    scenario_parser.add_argument(
        "--print-report", action="store_true", help="打印 T4 最终日报 Markdown"
    )
    scenario_parser.add_argument(
        "--save-md", default=None, help="把最终日报 Markdown 写入指定文件"
    )
    scenario_parser.set_defaults(func=_cmd_scenario)

    build_parser_cmd = subparsers.add_parser("build", help="从数据目录构建测试日报")
    build_parser_cmd.add_argument(
        "--data-dir",
        required=True,
        help="包含 artifact_index.json、summaries/、jobs/、unattributed.json 的目录",
    )
    build_parser_cmd.add_argument(
        "--pipeline", default=None, help="pipeline ID（仅用于报告标题）"
    )
    build_parser_cmd.add_argument(
        "--format", choices=("markdown", "json"), default="markdown"
    )
    build_parser_cmd.add_argument(
        "--out", default=None, help="输出文件路径（默认打印到 stdout）"
    )
    build_parser_cmd.set_defaults(func=_cmd_build)

    gitlab_parser = subparsers.add_parser(
        "gitlab", help="通过 python-gitlab 拉取同一 pipeline 的两个报告"
    )
    gitlab_parser.add_argument("--url", required=True, help="GitLab 实例 URL")
    gitlab_parser.add_argument("--project", required=True, help="项目 ID 或路径")
    gitlab_parser.add_argument("--pipeline", required=True, help="Pipeline ID")
    gitlab_parser.add_argument(
        "--token", default=None, help="私有令牌（也可用 GITLAB_TOKEN 环境变量）"
    )
    gitlab_parser.set_defaults(func=_cmd_gitlab)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
