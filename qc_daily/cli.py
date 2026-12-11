"""``qc_daily`` 命令行：跑场景、按回执读回、查看两个出口、执行验收。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .core import (
    DB_NAME,
    DEFAULT_EXPORT_DIR,
    DEFAULT_RUNTIME_DIR,
    read_receipt,
)
from .scenario import run_scenario
from .verify import all_passed, evaluate_snapshot


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _write_verification_report(exports: Path, checks: list[Any]) -> Path:
    report = {
        "scenario": "GSB1109-PERSONAL-63124",
        "report_date": "2026-12-12",
        "total": len(checks),
        "passed": sum(1 for c in checks if c.ok),
        "all_passed": all(c.ok for c in checks),
        "checks": [c.to_dict() for c in checks],
    }
    path = exports / "verification_report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def cmd_run(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime) if args.runtime else DEFAULT_RUNTIME_DIR
    exports = Path(args.exports) if args.exports else DEFAULT_EXPORT_DIR
    result = run_scenario(runtime, exports, log=(print if not args.quiet else lambda *_: None))
    checks = evaluate_snapshot(result.runtime_dir, result.export_dir)
    failed = [c for c in checks if not c.ok]
    report_path = _write_verification_report(result.export_dir, checks)
    print("\n验收检查 %d 项，通过 %d 项（报告：%s）。"
          % (len(checks), len(checks) - len(failed), report_path))
    for check in checks:
        print(("  PASS " if check.ok else "  FAIL ") + check.name)
        if not check.ok:
            print("         " + check.detail)
    if failed:
        return 1
    print("\n全部通过。回执查回示例：")
    print("  .venv/bin/python -m qc_daily.cli receipt QC-TRIAL-K-OLD-20261212-02")
    return 0


def cmd_receipt(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime) if args.runtime else DEFAULT_RUNTIME_DIR
    db_path = runtime / DB_NAME
    if not db_path.exists():
        print("找不到 Huey 结果库：%s（请先运行 `python -m qc_daily.cli run`）" % db_path,
              file=sys.stderr)
        return 2
    value = read_receipt(db_path, args.receipt_id)
    if value is None:
        print("回执 %s 在 Huey 结果库中不存在或无结果" % args.receipt_id, file=sys.stderr)
        return 2
    envelope = {"receipt": args.receipt_id, "huey_backend": "SqliteHuey",
                "db": str(db_path), "readable": True, "result": value}
    _print_json(envelope)
    return 0


def _export_paths(kind: str, version: str | None,
                  exports: Path) -> tuple[Path, Path]:
    if kind == "trial":
        stem = "trial_export_20261212"
        return exports / "trial" / (stem + ".json"), exports / "trial" / (stem + ".md")
    if kind == "report":
        return exports / "daily_report_20261212.json", exports / "daily_report_20261212.md"
    version = version or "v2"
    stem = "official_daily_20261212_%s" % version
    return exports / "official" / (stem + ".json"), exports / "official" / (stem + ".md")


def _load_export(kind: str, version: str | None, exports: Path) -> dict[str, Any]:
    json_path, _ = _export_paths(kind, version, exports)
    if not json_path.exists():
        raise FileNotFoundError("出口文件不存在：%s（请先运行 run）" % json_path)
    return json.loads(json_path.read_text(encoding="utf-8"))


def cmd_export(args: argparse.Namespace) -> int:
    exports = Path(args.exports) if args.exports else DEFAULT_EXPORT_DIR
    version = getattr(args, "version", None)
    try:
        doc = _load_export(args.kind, version, exports)
        _json_path, md_path = _export_paths(args.kind, version, exports)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.format == "md" and md_path.exists():
        print(md_path.read_text(encoding="utf-8"))
        return 0
    _print_json(doc)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime) if args.runtime else DEFAULT_RUNTIME_DIR
    exports = Path(args.exports) if args.exports else DEFAULT_EXPORT_DIR
    checks = evaluate_snapshot(runtime, exports)
    if getattr(args, "json", False):
        _print_json({
            "scenario": "GSB1109-PERSONAL-63124",
            "total": len(checks),
            "passed": sum(1 for c in checks if c.ok),
            "all_passed": all_passed(checks),
            "checks": [c.to_dict() for c in checks],
        })
        return 0 if all_passed(checks) else 1
    width = max(len(c.name) for c in checks) if checks else 0
    for check in checks:
        mark = "PASS" if check.ok else "FAIL"
        print("[%s] %-*s  %s" % (mark, width, check.name, check.detail))
    passed = sum(1 for c in checks if c.ok)
    print("\n%d/%d 项检查通过。" % (passed, len(checks)))
    return 0 if all_passed(checks) else 1


def cmd_consumer(args: argparse.Namespace) -> int:
    from huey.consumer import Consumer
    from .huey_app import huey
    consumer = Consumer(huey, workers=args.workers, periodic=False,
                        initial_delay=0.1, max_delay=1.0)
    consumer.run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m qc_daily.cli",
        description="质检日报（GSB1109-PERSONAL-63124）：真实 Huey 试算/正式双出口、回执查回与验收")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="从零执行完整场景并生成全部交付物")
    p_run.add_argument("--runtime", help="运行目录（默认 qc_daily/runtime）")
    p_run.add_argument("--exports", help="出口目录（默认 qc_daily/exports）")
    p_run.add_argument("--quiet", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_receipt = sub.add_parser("receipt", help="按回执号从 Huey 结果库非破坏性读回")
    p_receipt.add_argument("receipt_id")
    p_receipt.add_argument("--runtime", help="运行目录（默认 qc_daily/runtime）")
    p_receipt.set_defaults(func=cmd_receipt)

    p_trial = sub.add_parser("trial", help="读取试算出口（JSON 或 Markdown）")
    p_trial.add_argument("--exports")
    p_trial.add_argument("--format", choices=["json", "md"], default="json")
    p_trial.set_defaults(func=lambda a: cmd_export(_set_kind(a, "trial")))

    p_official = sub.add_parser("official", help="读取正式出口 v1（旧日结）或 v2（转移后）")
    p_official.add_argument("version", nargs="?", default="v2", choices=["v1", "v2"])
    p_official.add_argument("--exports")
    p_official.add_argument("--format", choices=["json", "md"], default="json")
    p_official.set_defaults(func=lambda a: cmd_export(_set_kind(a, "official")))

    p_report = sub.add_parser("report", help="读取可追溯质检日报")
    p_report.add_argument("--exports")
    p_report.add_argument("--format", choices=["json", "md"], default="json")
    p_report.set_defaults(func=lambda a: cmd_export(_set_kind(a, "report")))

    p_verify = sub.add_parser("verify", help="对已交付物执行全部场景验收检查")
    p_verify.add_argument("--runtime")
    p_verify.add_argument("--exports")
    p_verify.add_argument("--json", action="store_true", help="以 JSON 输出检查结果")
    p_verify.set_defaults(func=cmd_verify)

    p_consumer = sub.add_parser("consumer", help="启动真实 Huey 消费者线程/进程循环")
    p_consumer.add_argument("--workers", type=int, default=1)
    p_consumer.set_defaults(func=cmd_consumer)
    return parser


def _set_kind(args: argparse.Namespace, kind: str) -> argparse.Namespace:
    args.kind = kind
    return args


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
