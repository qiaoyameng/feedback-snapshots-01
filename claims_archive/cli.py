"""命令行入口：重建封存账与补发账。

示例：
    python -m claims_archive.cli demo
    python -m claims_archive.cli build \
        --seal-xls /path/理赔封存.xls \
        --current-xls /path/理赔调整后.xls \
        --receipts /path/回执.jsonl \
        --manifest /path/seal_manifest.json \
        --outdir deliverables
不带参数运行 ``build`` 时会在 ``inputs/ data/ fixtures/ scenario_inputs/``
以及工作区与题目根目录浅层自动发现原 XLS、回执与封存清单。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Optional

from .engine import ArchiveBuilder
from .model import parse_business_time
from .render import render_all


PACKAGE_ROOT = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_ROOT = os.path.dirname(PACKAGE_ROOT)
QUESTION_ROOT = os.path.dirname(WORKSPACE_ROOT)

XLS_EXTS = (".xls", ".xlsx", ".xlsm")
RECEIPT_EXTS = (".json", ".jsonl", ".csv", ".xls", ".xlsx")


def _exists(path: Optional[str]) -> bool:
    return bool(path) and os.path.exists(path)


def _scan_files(root: str, exts: tuple[str, ...], max_depth: int = 3) -> list[str]:
    if not root or not os.path.isdir(root):
        return []
    found: list[str] = []
    root = os.path.abspath(root)
    base_depth = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = os.path.abspath(dirpath).rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [name for name in dirnames if not name.startswith((".", "__"))]
        for name in sorted(filenames):
            if name.startswith("~$"):
                continue
            if name.lower().endswith(exts):
                found.append(os.path.join(dirpath, name))
    return sorted(found)


def _is_keyword(path: str, keywords: tuple[str, ...]) -> bool:
    name = os.path.basename(path)
    return any(keyword in name for keyword in keywords)


def discover_inputs() -> dict[str, Any]:
    """按约定自动发现输入；返回候选与最终选择。"""
    search_roots = [
        os.environ.get("CLAIMS_INPUT_DIR", ""),
        os.path.join(WORKSPACE_ROOT, "inputs"),
        os.path.join(WORKSPACE_ROOT, "data"),
        os.path.join(WORKSPACE_ROOT, "fixtures"),
        os.path.join(WORKSPACE_ROOT, "scenario_inputs"),
        WORKSPACE_ROOT,
        QUESTION_ROOT,
    ]
    xls_files: list[str] = []
    receipt_files: list[str] = []
    manifests: list[str] = []
    for root in search_roots:
        if not root:
            continue
        for path in _scan_files(root, XLS_EXTS):
            if path not in xls_files and "deliverables" not in path and not os.path.basename(path).startswith(("账册", "封存账", "补发账")):
                xls_files.append(path)
        for path in _scan_files(root, RECEIPT_EXTS):
            lowered = path.lower()
            if lowered.endswith((".json", ".jsonl", ".csv")) or _is_keyword(path, ("回执", "receipt")):
                if "deliverables" in path or os.path.basename(path).startswith(("双账", "账册")):
                    continue
                if path not in receipt_files and "manifest" not in os.path.basename(lowered):
                    receipt_files.append(path)
        for path in _scan_files(root, (".json",), max_depth=2):
            if os.path.basename(path).lower() in ("seal_manifest.json", "manifest.json"):
                manifests.append(path)

    seal_xls = next((p for p in xls_files if _is_keyword(p, ("封存", "seal")) and p.lower().endswith(".xls")), None)
    if seal_xls is None:
        seal_xls = next((p for p in xls_files if p.lower().endswith(".xls") and not _is_keyword(p, ("调整", "current", "latest", "after"))), None)
    if seal_xls is None and xls_files:
        seal_xls = xls_files[0]
    current_xls = next((p for p in xls_files if _is_keyword(p, ("调整", "adjust", "current", "latest", "after"))), None)
    if current_xls is None and len(xls_files) > 1:
        current_xls = next((p for p in xls_files if p != seal_xls), None)
    receipts = receipt_files or None
    manifest = manifests[0] if manifests else None
    return {
        "search_roots": search_roots,
        "xls_candidates": xls_files,
        "receipt_candidates": receipt_files,
        "manifest_candidates": manifests,
        "seal_xls": seal_xls,
        "current_xls": current_xls,
        "receipts": receipts,
        "manifest": manifest,
    }


def load_manifest(path: Optional[str]) -> dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _collect_receipts(args: argparse.Namespace, manifest: dict[str, Any], discovered: dict[str, Any]) -> list[str]:
    if getattr(args, "receipts", None):
        return list(args.receipts)
    paths: list[str] = []
    if manifest.get("receipts"):
        value = manifest["receipts"]
        paths.extend(value if isinstance(value, list) else [value])
    if not paths and discovered.get("receipts"):
        paths.extend(discovered["receipts"])
    resolved: list[str] = []
    for item in paths:
        if os.path.isabs(item) or os.path.exists(item):
            resolved.append(item)
        else:
            candidate = os.path.join(WORKSPACE_ROOT, item)
            resolved.append(candidate if os.path.exists(candidate) else item)
    return resolved


def run_build(args: argparse.Namespace) -> int:
    discovered = discover_inputs()
    manifest_path = args.manifest or discovered.get("manifest")
    manifest = load_manifest(manifest_path)
    if args.manifest is None and manifest.get("manifest"):
        manifest = load_manifest(os.path.join(os.path.dirname(manifest_path), manifest["manifest"]))

    seal_xls = args.seal_xls or manifest.get("seal_xls") or discovered.get("seal_xls")
    current_xls = args.current_xls or manifest.get("current_xls") or discovered.get("current_xls")
    if manifest.get("seal_xls") and not os.path.isabs(manifest["seal_xls"]):
        for base in (os.path.dirname(manifest_path or ""), WORKSPACE_ROOT, QUESTION_ROOT):
            candidate = os.path.join(base, manifest["seal_xls"])
            if os.path.exists(candidate):
                seal_xls = candidate
                break
    if manifest.get("current_xls") and not os.path.isabs(manifest["current_xls"]):
        for base in (os.path.dirname(manifest_path or ""), WORKSPACE_ROOT, QUESTION_ROOT):
            candidate = os.path.join(base, manifest["current_xls"])
            if os.path.exists(candidate):
                current_xls = candidate
                break
    receipts = _collect_receipts(args, manifest, discovered)

    if not _exists(seal_xls):
        print("未找到封存用原 XLS。请用 --seal-xls 指定，或把材料放入 inputs/ 后重试。", file=sys.stderr)
        print("自动发现候选：", json.dumps(discovered, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    if not receipts:
        print("未找到回执事件文件。请用 --receipts 指定 JSON/JSONL/CSV/XLS 回执。", file=sys.stderr)
        return 1

    sealed_at = parse_business_time(args.sealed_at or manifest.get("sealed_at"))
    supplement_as_of = parse_business_time(args.as_of or manifest.get("supplement_as_of"))
    batch_as_of = parse_business_time(args.batch_as_of or manifest.get("batch_as_of"))
    sheet_roles = manifest.get("sheet_roles") or None
    impact_event_ids = set(manifest.get("impact_event_ids") or [])
    impact_keys = {f"id:{event_id}" for event_id in impact_event_ids}
    outdir = args.outdir or manifest.get("outdir") or os.path.join(WORKSPACE_ROOT, "deliverables")
    if not os.path.isabs(outdir):
        outdir = os.path.join(os.getcwd(), outdir)

    builder = ArchiveBuilder(
        seal_xls=seal_xls,
        receipts=receipts,
        current_xls=current_xls if _exists(current_xls) else None,
        sealed_at=sealed_at,
        supplement_as_of=supplement_as_of,
        batch_as_of=batch_as_of,
        sheet_roles=sheet_roles,
        impact_keys=impact_keys,
        title=str(manifest.get("title", "理赔封存/补发双账")),
    )
    result = builder.build()
    source_meta = {
        "seal_xls": os.path.abspath(seal_xls),
        "current_xls": os.path.abspath(current_xls) if current_xls and os.path.exists(current_xls) else "",
        "receipts": [os.path.abspath(path) for path in receipts],
        "manifest": os.path.abspath(manifest_path) if manifest_path else "",
        "sealed_at": result.sealed.as_of.isoformat(sep=" "),
        "supplement_as_of": result.supplement.as_of.isoformat(sep=" "),
    }
    rendered = render_all(result, outdir, source_meta)

    print(f"[claims_archive] 输出目录：{outdir}")
    print(f"  封存账合计：{result.sealed.total_amount:,.2f}（{len(result.sealed.rows)} 行）")
    print(f"  封存日重算：{result.recomputed_seal_total:,.2f}")
    print(f"  补发账当前合计：{result.supplement.total_amount:,.2f}（{len(result.supplement.rows)} 行）")
    print(f"  影响清单：{len(result.impact)} 条；去重忽略重复补签：{result.ingestion['duplicates_ignored']} 条")
    for message in result.validation:
        print(f"  · {message}")
    failed = [message for message in result.validation if message.startswith("校验失败")]
    if failed:
        for message in failed:
            print(f"[FAIL] {message}", file=sys.stderr)
        return 2
    print(f"  账册指纹：{rendered['fingerprint']}")
    return 0


def run_demo(_args: argparse.Namespace) -> int:
    scenario_dir = os.path.join(WORKSPACE_ROOT, "scenario_inputs")
    demo_args = argparse.Namespace(
        seal_xls=os.path.join(scenario_dir, "理赔封存底稿_20261127.xls"),
        current_xls=os.path.join(scenario_dir, "理赔XLS_两周后调整版.xls"),
        receipts=[os.path.join(scenario_dir, "回执")],
        manifest=os.path.join(scenario_dir, "seal_manifest.json"),
        outdir=os.path.join(WORKSPACE_ROOT, "deliverables"),
        sealed_at=None,
        as_of=None,
        batch_as_of=None,
    )
    if not os.path.exists(demo_args.seal_xls):
        print("演示夹具尚未生成，请先运行：.venv/bin/python scenario_inputs/build_fixture.py", file=sys.stderr)
        return 1
    return run_build(demo_args)


def run_discover(_args: argparse.Namespace) -> int:
    print(json.dumps(discover_inputs(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claims_archive", description="理赔 XLS 封存账/补发账重建工具")
    sub = parser.add_subparsers(dest="command")

    build = sub.add_parser("build", help="从原 XLS 与回执重建两份账")
    build.add_argument("--seal-xls", help="封存时点的原 XLS（含当时打印隐藏布局）")
    build.add_argument("--current-xls", help="布局调整后的当前 XLS（可选）")
    build.add_argument("--receipts", action="append", help="回执文件/目录/通配符，可重复")
    build.add_argument("--manifest", help="封存清单 JSON（截止时间、时点、页角色、影响事件）")
    build.add_argument("--outdir", default="deliverables", help="输出目录")
    build.add_argument("--sealed-at", help="封存截止时点，如 2026-11-27T18:00:00")
    build.add_argument("--as-of", help="补发账当前业务时点（默认取曲线最晚生效时点）")
    build.add_argument("--batch-as-of", help="回执批次时点快照时点")
    build.set_defaults(func=run_build)

    demo = sub.add_parser("demo", help="用内置甲/乙情景夹具端到端生成交付账")
    demo.set_defaults(func=run_demo)

    discover = sub.add_parser("discover", help="打印自动发现的输入候选")
    discover.set_defaults(func=run_discover)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["build", *sys.argv[1:]])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
