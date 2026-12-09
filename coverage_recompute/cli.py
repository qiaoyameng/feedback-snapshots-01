"""命令行入口：``python -m coverage_recompute.cli``。"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from .dataio import DEFAULT_DATA_DIR, DEFAULT_OUTPUT_DIR
from .reporting import run_pipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="用仓库自带 Joblib 并行入口复算两版人群覆盖率并产出对比结果。"
    )
    parser.add_argument(
        "--data-dir",
        default=str(DEFAULT_DATA_DIR),
        help="演练数据目录（默认 coverage_recompute/data）。",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="产物输出目录（默认仓库根目录 output/）。",
    )
    parser.add_argument(
        "--n-jobs",
        type=int,
        default=2,
        help="主复算 Joblib 进程数（默认 2，与两站两分片对应）。",
    )
    parser.add_argument(
        "--skip-invariance-matrix",
        action="store_true",
        help="跳过分片位置/进程数/完成序不变性矩阵（不建议）。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    results = run_pipeline(
        data_dir=args.data_dir,
        output_dir=args.output_dir,
        n_jobs=args.n_jobs,
        run_invariance=not args.skip_invariance_matrix,
    )

    print("=" * 72)
    print("人群覆盖率两版复算完成")
    print("=" * 72)
    for version_id, report in results["reports"].items():
        print(f"\n[{version_id}]  cutoff={report['version']['cutoff_at']}")
        print(
            f"  指纹 coverage={report['fingerprints']['coverage_by_day'][:16]} "
            f"members={report['fingerprints']['member_cells'][:16]} "
            f"sources={report['fingerprints']['source_records'][:16]}"
        )
        for row in report["daily"]:
            print(
                f"  {row['stat_date']}  "
                f"分母={row['denominator']:>2}  分子={row['numerator']:>2}  "
                f"覆盖率={row['coverage_rate_text']:>7}"
            )

    comparison = results["comparison"]["daily_comparison"]
    print("\n[两版逐日差异]")
    for row in comparison:
        print(
            f"  {row['stat_date']}  "
            f"7月 {row['july_numerator']}/{row['july_denominator']} "
            f"({row['july_rate_text']}) -> "
            f"8月 {row['august_numerator']}/{row['august_denominator']} "
            f"({row['august_rate_text']})  "
            f"Δ分母={row['delta_denominator']:+d} Δ分子={row['delta_numerator']:+d}"
        )

    if results["invariance"] is not None:
        print(
            "\n[不变性矩阵] "
            f"{'全部配置指纹一致' if results['all_invariance_consistent'] else '发现不一致!'}"
        )
    print(
        f"[演练断言] {sum(1 for c in results['drill_checks'] if c['passed'])} / "
        f"{len(results['drill_checks'])} 通过"
    )
    for check in results["drill_checks"]:
        if not check["passed"]:
            print(f"  FAIL {check['check_id']}: {check['description_zh']}")
    print(f"\n产物目录: {results['output_dir']}")
    print(f"结果汇总: {results['artifact_paths']['results_json']}")
    print(f"中文说明: {results['artifact_paths']['summary_markdown']}")

    ok = results["all_drill_checks_passed"]
    if results["all_invariance_consistent"] is False:
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
