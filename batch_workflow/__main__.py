"""Command line entry point: ``python -m batch_workflow {demo,verify}``."""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .scenario import run_timeline, verify_after_restart

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m batch_workflow",
        description="版本化批次归档 / 质检 / 发布工作流（aiosqlite 持久化）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo = subparsers.add_parser("demo", help="运行完整 A/B 场景，并在全新进程中重启校验两次读取")
    demo.add_argument(
        "--db",
        default=None,
        help="SQLite 文件路径（默认使用临时文件；指定时会先重建该演示库）",
    )

    timeline = subparsers.add_parser("timeline", help="只运行场景时间线，不做重启校验")
    timeline.add_argument("--db", required=True, help="SQLite 文件路径")

    verify = subparsers.add_parser("verify", help="重新打开数据库并读取结果多轮校验")
    verify.add_argument("--db", required=True, help="SQLite 文件路径")
    verify.add_argument("--rounds", type=int, default=2, help="独立读取轮数（默认 2）")

    return parser


def _fresh_demo_db(db_path: str | None) -> str:
    if db_path:
        path = Path(db_path)
        if path.exists():
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)
    fd, temporary = tempfile.mkstemp(prefix="batch-workflow-demo-", suffix=".db")
    os.close(fd)
    return temporary


def _run_verify_subprocess(db_path: str, rounds: int) -> int:
    env = dict(os.environ)
    python_path = str(REPO_ROOT)
    if env.get("PYTHONPATH"):
        env["PYTHONPATH"] = python_path + os.pathsep + env["PYTHONPATH"]
    else:
        env["PYTHONPATH"] = python_path
    command = [
        sys.executable,
        "-m",
        "batch_workflow",
        "verify",
        "--db",
        db_path,
        "--rounds",
        str(rounds),
    ]
    return subprocess.call(command, cwd=str(REPO_ROOT), env=env)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "verify":
        failures = asyncio.run(
            verify_after_restart(args.db, rounds=max(1, args.rounds))
        )
        return 1 if failures else 0

    if args.command == "timeline":
        asyncio.run(run_timeline(args.db))
        return 0

    if args.command == "demo":
        db_path = _fresh_demo_db(args.db)
        print(f"演示数据库: {db_path}")
        asyncio.run(run_timeline(db_path))
        print("")
        print("=" * 72)
        print("时间线完成，现在启动全新进程模拟重启并执行两次读取校验")
        print("=" * 72)
        sys.stdout.flush()
        sys.stderr.flush()
        return _run_verify_subprocess(db_path, rounds=2)

    parser.error(f"未知命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
