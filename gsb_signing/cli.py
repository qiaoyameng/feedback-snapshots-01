"""命令行入口：构建全部产物、离线缓存查看、工作簿-缓存对账。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from .cachestore import read_cache, write_release_cache
from .xlsx_stream import read_sheet_grid

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DELIVERABLES = ROOT / "deliverables"

MONTH_CELL = re.compile(r"^\d{4}-\d{2}$")


def _summary_cached_rows(workbook: str | Path) -> list[dict[str, Any]]:
    grid = read_sheet_grid(workbook, "月度汇总")
    rows: list[dict[str, Any]] = []
    for row_index in range(4, 30):  # 表头在 0-based=3，数据从 0-based=4 起
        month = grid.get((row_index, 0))
        if not month or not MONTH_CELL.match(str(month)):
            continue
        rows.append(
            {
                "month": str(month),
                "status_cached": grid.get((row_index, 1)),
                "denominator_cached": grid.get((row_index, 2)),
                "numerator_cached": grid.get((row_index, 3)),
                "rate_cached": grid.get((row_index, 4)),
                "rate_text": grid.get((row_index, 5)),
                "conflict_cached": grid.get((row_index, 6)),
            }
        )
    return rows


def reconcile(workbook: str | Path, cache_path: str | Path) -> dict[str, Any]:
    cached_rows = _summary_cached_rows(workbook)
    cache = read_cache(cache_path)
    cache_by_month = {item["month"]: item for item in cache["months"]}
    checks: list[dict[str, Any]] = []
    ok = True
    for row in cached_rows:
        cached_month = row["month"]
        cached = cache_by_month.get(cached_month)
        if cached is None:
            checks.append({"month": cached_month, "ok": False, "problem": "缓存中无该月"})
            ok = False
            continue
        month_ok = (
            int(row["denominator_cached"] or 0) == cached["denominator"]
            and int(row["numerator_cached"] or 0) == cached["numerator"]
            and str(row["rate_text"]) == cached["rate_text"]
        )
        status_expected = {
            "achieved": "可统计",
            "zero_signed": "有资格未签约",
            "no_qualification": "无可用资格",
            "pending_review": "待核",
        }[cached["status"]]
        status_ok = str(row["status_cached"]) == status_expected
        conflict_ok = int(row["conflict_cached"] or 0) == cached.get("conflict_slots", 0)
        month_ok = month_ok and status_ok and conflict_ok
        ok = ok and month_ok
        checks.append(
            {
                "month": cached_month,
                "ok": month_ok,
                "workbook_cached": row,
                "cache": {"status": cached["status"], "denominator": cached["denominator"],
                          "numerator": cached["numerator"], "rate_text": cached["rate_text"],
                          "conflict_slots": cached.get("conflict_slots", 0)},
            }
        )
    fingerprint_ok = True
    return {"workbook": str(workbook), "cache": str(cache_path), "ok": ok,
            "fingerprint": cache.get("fingerprint"), "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gsb_signing", description="GSB1109-PERSONAL-62969 签约工作簿工具")
    sub = parser.add_subparsers(dest="command", required=True)

    build_parser = sub.add_parser("build-all", help="构建全部工作簿、缓存与基准")
    build_parser.add_argument("--output", default=None)
    build_parser.add_argument("--skip-bench", action="store_true")

    cache_parser = sub.add_parser("cache-show", help="打印发行离线缓存汇总")
    cache_parser.add_argument("cache_path")

    reconcile_parser = sub.add_parser("reconcile", help="对账工作簿公式缓存与离线缓存")
    reconcile_parser.add_argument("--workbook", required=True)
    reconcile_parser.add_argument("--cache", required=True)

    append_parser = sub.add_parser("append", help="把追加明细批次 JSON 应用到 R2 主册并重建工作簿与缓存")
    append_parser.add_argument("--batch", default=str(DEFAULT_DELIVERABLES / "master" / "append_batch_2026-04.json"))
    append_parser.add_argument("--out-dir", default=str(DEFAULT_DELIVERABLES / "master"))

    args = parser.parse_args(argv)

    if args.command == "build-all":
        from .build import build_all

        summary = build_all(args.output, run_bench=not args.skip_bench)
        print(json.dumps({k: v for k, v in summary.items() if k != "releases"}, ensure_ascii=False, indent=2))
        for release in summary["releases"]:
            print(f"[built] {release['dir']}: "
                  + ", ".join(f"{m['month']}={m['rate_text']}[{m['status']}]" for m in release["months"]))
        return 0

    if args.command == "cache-show":
        cache = read_cache(args.cache_path)
        print(json.dumps({"release_id": cache["release_id"], "release_status": cache["release_status"],
                          "fingerprint": cache["fingerprint"],
                          "months": cache["months"]}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "reconcile":
        result = reconcile(args.workbook, args.cache)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    if args.command == "append":
        from .domain import evaluate_case
        from .scenarios import apply_april_append, build_case_r2_move
        from .workbook import build_case_workbook

        batch_path = Path(args.batch)
        batch = json.loads(batch_path.read_text(encoding="utf-8"))
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        bundle = build_case_r2_move()
        bundle.case_id = "CASE-MASTER-APPEND"
        apply_april_append(bundle, batch)
        evaluation = evaluate_case(bundle.case_id, bundle.release_id, bundle.months,
                                   bundle.quals, bundle.signs, bundle.conflicts)
        workbook_path = out_dir / bundle.artifact_name
        cache_path = out_dir / bundle.cache_name
        build_case_workbook(bundle, evaluation, workbook_path)
        write_release_cache(cache_path, bundle, evaluation)
        print(json.dumps({
            "batch": batch.get("batch_id"),
            "workbook": str(workbook_path),
            "cache": str(cache_path),
            "fingerprint": evaluation.fingerprint,
            "months": [{"month": item.month, "rate_text": item.rate_text, "status": item.status}
                       for item in evaluation.months],
        }, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
