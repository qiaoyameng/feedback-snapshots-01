"""离线封存试办命令行入口。

示例
----

审计（只读，不复制缓存）::

    python -m offline_archive audit --cache dir_a --cache dir_b \\
        --path data/part-000.bin --receipt receipt.json --json report.json

封存（按裁决实体化，完整件给全长 sha256，部分件精确标洞）::

    python -m offline_archive archive --cache dir_a --cache dir_b \\
        --path data/part-000.bin --receipt receipt.json --out-dir ./sealed

复核（在旧缓存已移走的离线机器上运行）::

    python -m offline_archive verify --archive-dir ./sealed
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence

from .archive import (
    MANIFEST_NAME,
    OfflineArchiveReader,
    materialize_archive,
)
from .audit import (
    DEFAULT_CHUNK_SIZE,
    audit_file,
    read_cache_metadata,
)
from .receipts import load_receipts


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m offline_archive",
        description="fsspec 离线缓存审计与封存试办工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--cache",
        action="append",
        required=True,
        help="fsspec 缓存目录，可重复指定多份副本",
    )
    common.add_argument("--path", help="原件逻辑路径（缓存元数据中的 key）")
    common.add_argument(
        "--all-paths",
        action="store_true",
        help="审计所有缓存元数据中出现的原件路径",
    )
    common.add_argument(
        "--receipt",
        action="append",
        default=[],
        help="范围回执 JSON，可重复指定",
    )
    common.add_argument("--size", type=int, help="原件全长，缺省时自动推断")
    common.add_argument(
        "--chunk",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        help=f"流式读取块长，默认 {DEFAULT_CHUNK_SIZE} 字节（内存上界参数）",
    )

    audit = sub.add_parser("audit", parents=[common], help="只读审计并出报告")
    audit.add_argument("--json", dest="json_out", help="报告写入的 JSON 文件")

    archive = sub.add_parser(
        "archive", parents=[common], help="审计并实体化封存件"
    )
    archive.add_argument("--out-dir", required=True, help="封存输出目录")
    archive.add_argument(
        "--no-clone",
        action="store_true",
        help="禁用 CoW 克隆，强制流式搬运（用于对照测试）",
    )

    verify = sub.add_parser("verify", help="复核已生成的封存件")
    verify.add_argument("--archive-dir", required=True)
    verify.add_argument(
        "--chunk",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
    )
    return parser


def _resolve_paths(args: argparse.Namespace) -> list[str]:
    if args.all_paths:
        paths = sorted(read_cache_metadata(args.cache).keys())
        if not paths:
            raise SystemExit("缓存元数据中没有任何原件路径")
        return paths
    if not args.path:
        raise SystemExit("必须指定 --path 或 --all-paths")
    return [args.path]


def _load(args: argparse.Namespace):
    return load_receipts(*args.receipt) if args.receipt else {}


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "audit":
        receipts = _load(args)
        reports = []
        for path in _resolve_paths(args):
            result = audit_file(
                path,
                args.cache,
                receipts=receipts,
                size=args.size,
                chunk_size=args.chunk,
            )
            reports.append(result.to_dict())
        payload = reports[0] if len(reports) == 1 else reports
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as handle:
                handle.write(text)
        print(text)
        return 0

    if args.command == "archive":
        receipts = _load(args)
        outcomes = []
        for path in _resolve_paths(args):
            result = audit_file(
                path,
                args.cache,
                receipts=receipts,
                size=args.size,
                chunk_size=args.chunk,
            )
            outcome = materialize_archive(
                result,
                args.out_dir,
                chunk_size=args.chunk,
                use_clone=not args.no_clone,
            )
            outcomes.append(outcome.to_dict())
        print(json.dumps(outcomes if len(outcomes) > 1 else outcomes[0], indent=2))
        return 0

    if args.command == "verify":
        manifest_path = os.path.join(args.archive_dir, MANIFEST_NAME)
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        with OfflineArchiveReader(args.archive_dir) as reader:
            digest = reader.verify_digest(chunk_size=args.chunk)
        report = {
            "path": manifest["path"],
            "complete": manifest["complete"],
            "whole_file_digest": digest,
            "hole_ranges": manifest["hole_ranges"],
            "conflicts": manifest["conflicts"],
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
