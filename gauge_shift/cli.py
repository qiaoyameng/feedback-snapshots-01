"""``python -m gauge_shift`` 命令行入口。

子命令：

- ``demo``：运行题目叙事的端到端自检并落盘两版示例；
- ``build --input JSON --store DIR``：从 JSON 输入束对账并保存新版本；
- ``list --store DIR``：列出全部已保存版本；
- ``show --store DIR [--version VID] [--detail]``：重开某版查看透视；
- ``verify --store DIR [--version VID]``：重算并校验某版依据与文件哈希。
"""

from __future__ import annotations

import argparse
import json
import sys
from fractions import Fraction
from pathlib import Path
from typing import Sequence

from .demo import run_demo
from .model import InputBundle
from .reconcile import reconcile
from .store import ReportStore
from .timeutil import mixed_number_zh


def _load_bundle(path: str | Path) -> InputBundle:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    return InputBundle.from_dict(payload)


def _cmd_demo(args: argparse.Namespace) -> int:
    result = run_demo(args.store)
    return 0 if result["verify_v1"]["ok"] and result["verify_v2"]["ok"] else 1


def _cmd_build(args: argparse.Namespace) -> int:
    bundle = _load_bundle(args.input)
    result = reconcile(bundle)
    store = ReportStore(args.store)
    saved = store.save(bundle, result, parent_version_id=args.parent)
    print(f"已保存版本 {saved.version_id} -> {saved.path}")
    for row in result.pivot_rows(saved.version_id):
        average = row["confirmed_average_exact"]
        average_zh = mixed_number_zh(Fraction(average)) if average else "无"
        print(
            f"  班次 {row['shift_id']}: 源={','.join(row['observed_sources']) or '无'} "
            f"确认 {row['confirmed_minutes']} 分钟/工时 {row['provable_hours_exact']}h "
            f"平均 {average_zh} 待核 {row['conflict_minutes']} 分钟 "
            f"停采 {row['stopped_minutes']} 分钟"
        )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = ReportStore(args.store)
    versions = store.list_versions()
    if not versions:
        print(f"存储 {args.store} 中暂无版本")
        return 0
    print(f"存储: {Path(args.store).resolve()}")
    for entry in versions:
        print(
            f"{entry['version_id']}  {entry['created_at']}  "
            f"parent={entry.get('parent_version_id') or '-'}  "
            f"bundle={entry.get('bundle_id', '')}"
        )
        for shift in entry.get("shifts", []):
            print(
                f"    - {shift['shift_id']}: 平均={shift['confirmed_average_exact'] or '无'} "
                f"确认={shift['confirmed_minutes']}min "
                f"待核={shift['conflict_minutes']}min({shift['conflict_interval_count']}段) "
                f"停采={shift['stopped_minutes']}min"
            )
    return 0


def _resolve_version(store: ReportStore, version_id: str | None):
    if version_id:
        return store.open(version_id)
    return store.open_latest()


def _cmd_show(args: argparse.Namespace) -> int:
    store = ReportStore(args.store)
    version = _resolve_version(store, args.version)
    print(f"版本 {version.version_id}（保存于 {version.created_at}，"
          f"父版本 {version.parent_version_id or '无'}）")
    print(f"目录: {version.path.resolve()}")
    for headline in version.headline():
        average = headline["confirmed_average_exact"]
        average_zh = mixed_number_zh(Fraction(average)) if average else "无确认覆盖"
        print(
            f"\n班次 {headline['shift_id']}（{headline['shift_name']}）\n"
            f"  实际观测源: {', '.join(headline['observed_sources']) or '（无）'}\n"
            f"  确认覆盖: {headline['confirmed_minutes']} 分钟，"
            f"可证工时 {headline['provable_hours_exact']} 小时\n"
            f"  该版统计值: 确认平均 {average_zh}"
            f"（浮点 {headline['confirmed_average']}）\n"
            f"  待核范围: {headline['conflict_minutes']} 分钟 / "
            f"{headline['conflict_interval_count']} 段；"
            f"停采 {headline['stopped_minutes']} 分钟；"
            f"无覆盖 {headline['uncovered_minutes']} 分钟"
        )
        for interval in version.pending_conflicts(shift_id=headline["shift_id"]):
            print(f"    [{interval.label_zh}] {interval.start.isoformat()}~{interval.end.isoformat()} "
                  f"{interval.minutes} 分钟 设备={interval.device_id}")
            for item in interval.evidence:
                value = mixed_number_zh(item.value) if item.value is not None else "-"
                print(f"        证据 {item.kind}:{item.ref_id} 源={item.source_id} 值={value}")
    if args.detail:
        print("\n明细片段:")
        for segment in version.details:
            value = mixed_number_zh(segment.value) if segment.value is not None else "-"
            print(
                f"  {segment.segment_id} {segment.start.strftime('%H:%M')}~"
                f"{segment.end.strftime('%H:%M')} {segment.status.label_zh} "
                f"值={value} 源={','.join(segment.source_ids) or '-'}"
            )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    store = ReportStore(args.store)
    version = _resolve_version(store, args.version)
    result = version.verify()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    if result.ok:
        print(f"\n✓ 版本 {version.version_id} 校验通过：文件哈希、重算统计、透视-明细一致")
        return 0
    print(f"\n✗ 版本 {version.version_id} 校验失败: {'; '.join(result.differences)}",
          file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gauge_shift",
        description="跨库区 Gauge 班次对账：时长加权确认、两源冲突待核、版本化透视与明细",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo_parser = sub.add_parser("demo", help="运行叙事场景端到端自检")
    demo_parser.add_argument("--store", default="gauge_report_demo_store", help="版本库目录")
    demo_parser.set_defaults(func=_cmd_demo)

    build_parser_ = sub.add_parser("build", help="从 JSON 输入束对账并保存新版本")
    build_parser_.add_argument("--input", required=True, help="输入束 JSON 路径")
    build_parser_.add_argument("--store", default="gauge_report_store", help="版本库目录")
    build_parser_.add_argument("--parent", default=None, help="父版本 id（默认最新版）")
    build_parser_.set_defaults(func=_cmd_build)

    list_parser = sub.add_parser("list", help="列出版本")
    list_parser.add_argument("--store", default="gauge_report_store")
    list_parser.set_defaults(func=_cmd_list)

    show_parser = sub.add_parser("show", help="重开某版透视与待核证据")
    show_parser.add_argument("--store", default="gauge_report_store")
    show_parser.add_argument("--version", default=None)
    show_parser.add_argument("--detail", action="store_true", help="同时打印明细片段")
    show_parser.set_defaults(func=_cmd_show)

    verify_parser = sub.add_parser("verify", help="校验某版哈希/重算/透视明细一致性")
    verify_parser.add_argument("--store", default="gauge_report_store")
    verify_parser.add_argument("--version", default=None)
    verify_parser.set_defaults(func=_cmd_verify)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
