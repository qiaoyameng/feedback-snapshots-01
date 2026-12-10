"""Command line entry point for the stock-reference verification tool."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bundle import load_bundle, load_event
from .incremental import recheck_after
from .resolver import build_report


def _dump(payload: Dict[str, Any], output: Optional[str], pretty: bool) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2 if pretty else None, sort_keys=False)
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")


def _add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("bundle", help="bundle.json 路径、题目目录或内联清单 JSON")
    parser.add_argument("--as-of", default=None,
                        help="可见状态：current（默认，应用全部事件）、initial、states 中的状态名或事件序号")
    parser.add_argument("-o", "--output", default=None, help="把 JSON 出件写入该文件")
    parser.add_argument("--compact", action="store_true", help="输出紧凑 JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stockref",
        description="仓库卡片 data-stock-ref 引用核对：来源标记、确认门禁、待核链路与增量重核。",
    )
    subparsers = parser.add_subparsers(dest="command")

    report_parser = subparsers.add_parser("report", help="对整份 bundle 出件")
    _add_report_arguments(report_parser)

    recheck_parser = subparsers.add_parser("recheck", help="应用一条变化事件，仅重核受影响卡片")
    recheck_parser.add_argument("bundle", help="bundle.json 路径或题目目录")
    recheck_parser.add_argument("--event", required=True, help="变化事件 JSON（撤回/恢复候选）")
    recheck_parser.add_argument("--baseline-as-of", default="initial",
                                help="变化前基线状态，默认 initial（不回放清单事件）")
    recheck_parser.add_argument("-o", "--output", default=None, help="把增量核对 JSON 写入该文件")
    recheck_parser.add_argument("--compact", action="store_true", help="输出紧凑 JSON")

    scan_parser = subparsers.add_parser("scan-html",
                                        help="直接解析若干 HTML 来源并输出抽取到的卡片/说明")
    scan_parser.add_argument("--repo", default="jia", help="仓标识，如 jia / yi")
    scan_parser.add_argument("--kind", choices=["page", "fragment"], default="page")
    scan_parser.add_argument("--source-id", default=None)
    scan_parser.add_argument("--label", default=None)
    scan_parser.add_argument("html_file", nargs="+", help="一个或多个 HTML 文件")
    scan_parser.add_argument("-o", "--output", default=None)
    scan_parser.add_argument("--compact", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "report":
        bundle_argument = args.bundle
        bundle_path = Path(bundle_argument)
        if bundle_path.is_file() and bundle_path.suffix.lower() in (".html", ".htm"):
            bundle = {
                "repos": {"jia": {"label": "甲"}},
                "sources": [{
                    "id": bundle_path.stem,
                    "repo": "jia",
                    "kind": "page",
                    "label": bundle_path.stem,
                    "path": str(bundle_path.resolve()),
                }],
            }
        else:
            bundle = load_bundle(bundle_argument)
        report = build_report(bundle, as_of=args.as_of)
        _dump(report, args.output, pretty=not args.compact)
        return 0

    if args.command == "recheck":
        bundle = load_bundle(args.bundle)
        event = load_event(args.event)
        result = recheck_after(bundle, event, baseline_as_of=args.baseline_as_of)
        _dump(result, args.output, pretty=not args.compact)
        return 0

    if args.command == "scan-html":
        from .extractor import extract_source
        records: List[Dict[str, Any]] = []
        for index, html_path in enumerate(args.html_file):
            markup = Path(html_path).read_text(encoding="utf-8")
            source_id = args.source_id or f"scan-{index + 1}"
            extracted = extract_source(
                {"id": source_id, "repo": args.repo, "kind": args.kind,
                 "label": args.label or source_id},
                markup,
            )
            records.append({"source": {"id": source_id, "repo": args.repo, "kind": args.kind},
                            **extracted})
        _dump({"schema": "stock-ref-scan/v1", "sources": records}, args.output,
              pretty=not args.compact)
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
