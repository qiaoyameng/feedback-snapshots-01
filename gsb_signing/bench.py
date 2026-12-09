"""十万资格工作簿的规模与更正触达基准。

满足任务书的可量化约束：

* 本地装入 100,000 个资格的工作簿；
* 更正只涉及 2026-01、2026-02 两个月（其它月均有签发证据）；
* 被更正触及的明细行占全档明细比例 < 1/4；
* 装入+更正进程的额外峰值内存 <= 160 MiB；
* 其它十个月的汇总在更正前后保持不变。

生成与更正都走流式：xlsxwriter ``constant_memory`` 写出，标准库
``iterparse`` 流式读入，不把全档行载入内存。
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
import time
from pathlib import Path
from typing import Any

import xlsxwriter

from .xlsx_stream import iter_sheet_rows, read_sheet_grid, sheet_names

MONTHS_12 = [f"2026-{index:02d}" for index in range(1, 13)]
AFFECTED_MONTHS = ["2026-01", "2026-02"]
CORRECTION_ID = "BENCH-CORR-2M"
MEMORY_LIMIT_MIB = 160.0
TOUCH_LIMIT = 0.25

SCOPE_BY_ROTATION = ["SCOPE-EAST", "SCOPE-WEST", "SCOPE-HQ"]
SCOPE_RANK = {"SCOPE-HQ": 1, "SCOPE-EAST": 2, "SCOPE-WEST": 3,
              "SCOPE-DEPT-E1": 4, "SCOPE-DEPT-W2": 5}
SCOPE_REGION = {"SCOPE-HQ": "总部", "SCOPE-EAST": "华东区域", "SCOPE-WEST": "华西区域"}


def _rss_mib() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024.0


def _deterministic_signed(index: int) -> bool:
    return (index * 2654435761) % 100 < 55


def _cross_duplicate(index: int) -> bool:
    return index % 100 < 8


def generate_large_workbook(path: str | Path, rows: int = 100_000) -> dict[str, Any]:
    """流式生成十万资格归档工作簿（含 Jan/Feb 跨区域重复签收的原始态）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    workbook = xlsxwriter.Workbook(str(path), {"constant_memory": True})
    header_fmt = workbook.add_format(
        {"bold": True, "font_color": "white", "bg_color": "#1F4E79", "border": 1, "align": "center"})
    center_fmt = workbook.add_format({"border": 1, "align": "center"})
    num_fmt = workbook.add_format({"border": 1, "align": "center", "num_format": "0"})

    qual_sheet = workbook.add_worksheet("资格台账")
    qual_headers = ["资格稳定ID", "业务月", "批准范围", "分组", "状态", "签发证据", "版本", "计入分母", "归档批次"]
    for col, header in enumerate(qual_headers):
        qual_sheet.write(0, col, header, header_fmt)

    sign_sheet = workbook.add_worksheet("签约明细")
    sign_headers = ["签约稳定ID", "关联资格ID", "业务月", "范围代码", "优先级", "状态",
                    "行类型", "计入分子(原始每行1)", "更正批次"]
    for col, header in enumerate(sign_headers):
        sign_sheet.write(0, col, header, header_fmt)

    denominator: dict[str, int] = {month: 0 for month in MONTHS_12}
    naive_numerator: dict[str, int] = {month: 0 for month in MONTHS_12}
    sign_rows = 0

    for index in range(rows):
        qual_number = index + 1
        qual_id = f"QUAL-BIG-{qual_number:06d}"
        month = MONTHS_12[index % 12]
        scope = SCOPE_BY_ROTATION[index % 3]
        group = f"G{(index % 7) + 1}-组"
        evidence = f"EVID-BIG-{qual_number:06d}"
        qual_row = index + 1
        qual_sheet.write_string(qual_row, 0, qual_id)
        qual_sheet.write_string(qual_row, 1, month, center_fmt)
        qual_sheet.write_string(qual_row, 2, scope, center_fmt)
        qual_sheet.write_string(qual_row, 3, group)
        qual_sheet.write_string(qual_row, 4, "有效", center_fmt)
        qual_sheet.write_string(qual_row, 5, evidence)
        qual_sheet.write_number(qual_row, 6, 1, num_fmt)
        qual_sheet.write_number(qual_row, 7, 1, num_fmt)
        qual_sheet.write_string(qual_row, 8, "BIG-R1")
        denominator[month] += 1

        if not _deterministic_signed(index):
            continue

        sign_rows += 1
        sign_id = f"SIGN-BIG-{qual_number:06d}"
        sign_row = sign_rows
        sign_sheet.write_string(sign_row, 0, sign_id)
        sign_sheet.write_string(sign_row, 1, qual_id)
        sign_sheet.write_string(sign_row, 2, month, center_fmt)
        sign_sheet.write_string(sign_row, 3, scope, center_fmt)
        sign_sheet.write_number(sign_row, 4, SCOPE_RANK[scope], num_fmt)
        sign_sheet.write_string(sign_row, 5, "已签", center_fmt)
        sign_sheet.write_string(sign_row, 6, "正式版本")
        sign_sheet.write_number(sign_row, 7, 1, num_fmt)
        sign_sheet.write_string(sign_row, 8, "")
        naive_numerator[month] += 1

        if month in AFFECTED_MONTHS and _cross_duplicate(index):
            other_scope = "SCOPE-WEST" if scope == "SCOPE-EAST" else "SCOPE-EAST"
            sign_rows += 1
            dup_row = sign_rows
            dup_id = f"SIGN-BIG-{qual_number:06d}-X"
            sign_sheet.write_string(dup_row, 0, dup_id)
            sign_sheet.write_string(dup_row, 1, qual_id)
            sign_sheet.write_string(dup_row, 2, month, center_fmt)
            sign_sheet.write_string(dup_row, 3, other_scope, center_fmt)
            sign_sheet.write_number(dup_row, 4, SCOPE_RANK[other_scope], num_fmt)
            sign_sheet.write_string(dup_row, 5, "已签", center_fmt)
            sign_sheet.write_string(dup_row, 6, "跨部门签收副本")
            sign_sheet.write_number(dup_row, 7, 1, num_fmt)
            sign_sheet.write_string(dup_row, 8, "")
            naive_numerator[month] += 1

    policy_sheet = workbook.add_worksheet("范围优先级")
    for col, header in enumerate(["范围代码", "范围名称", "优先级(小=高)"]):
        policy_sheet.write(0, col, header, header_fmt)
    for row_index, code in enumerate(["SCOPE-HQ", "SCOPE-EAST", "SCOPE-WEST"]):
        policy_sheet.write_string(row_index + 1, 0, code, center_fmt)
        policy_sheet.write_string(row_index + 1, 1, SCOPE_REGION[code])
        policy_sheet.write_number(row_index + 1, 2, SCOPE_RANK[code], num_fmt)

    summary_sheet = workbook.add_worksheet("月度汇总")
    for col, header in enumerate(["业务月", "分母(资格数)", "分子(原始签约行)", "状态"]):
        summary_sheet.write(0, col, header, header_fmt)
    for row_index, month in enumerate(MONTHS_12):
        row = row_index + 1
        excel_row = row + 1
        summary_sheet.write_string(row, 0, month, center_fmt)
        summary_sheet.write_formula(
            row, 1,
            f"=COUNTIFS('资格台账'!$B$2:$B${rows + 1},$A{excel_row},'资格台账'!$H$2:$H${rows + 1},1)",
            num_fmt, denominator[month])
        sign_last = sign_rows + 1
        summary_sheet.write_formula(
            row, 2,
            f"=SUMIFS('签约明细'!$H$2:$H${sign_last},'签约明细'!$C$2:$C${sign_last},$A{excel_row})",
            num_fmt, naive_numerator[month])
        summary_sheet.write_string(row, 3, "原始归档态(待两月更正)", center_fmt)

    note_sheet = workbook.add_worksheet("更正说明")
    note_sheet.write_string(0, 0, "十万资格基准归档：100000 资格、12 个月、每月均有签发证据；"
                                  "2026-01/02 含跨区域重复签收，由 BENCH-CORR-2M 按优先级去重更正。")
    workbook.close()

    return {
        "source_workbook": str(path),
        "qualification_rows": rows,
        "signing_rows_raw": sign_rows,
        "total_detail_rows": rows + sign_rows,
        "denominator_by_month": denominator,
        "naive_numerator_by_month": naive_numerator,
        "generate_seconds": round(time.perf_counter() - started, 2),
        "source_bytes": path.stat().st_size,
        "generator_peak_rss_mib": round(_rss_mib(), 2),
    }


def _read_source_summary(path: str | Path) -> dict[str, dict[str, int]]:
    grid = read_sheet_grid(path, "月度汇总")
    result: dict[str, dict[str, int]] = {}
    for row in range(1, 13):
        month = grid.get((row, 0))
        if month is None:
            continue
        result[str(month)] = {
            "denominator": int(grid.get((row, 1)) or 0),
            "numerator": int(grid.get((row, 2)) or 0),
        }
    return result


def correct_workbook(src: str | Path, dst: str | Path, *, correction_id: str = CORRECTION_ID,
                     result_path: str | Path | None = None) -> dict[str, Any]:
    """流式装入源工作簿，仅对两个月的明细做优先级去重更正并写出更正簿。"""
    src = Path(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    rss_baseline = _rss_mib()
    started = time.perf_counter()

    if "资格台账" not in sheet_names(src) or "签约明细" not in sheet_names(src):
        raise RuntimeError(f"源工作簿缺少基准页签：{src}")

    before_summary = _read_source_summary(src)

    # 第一遍：流式扫描签约明细，建立 (月, 资格) -> 最高优先级胜出主张。
    best_rank: dict[tuple[str, str], int] = {}
    best_sign: dict[tuple[str, str], str] = {}
    sign_data_rows = 0
    for _row_number, values in iter_sheet_rows(src, "签约明细"):
        if _row_number == 1 or not values:
            continue
        sign_id = values[0]
        qual_id = values[1]
        month = values[2]
        rank = values[4]
        if sign_id is None or qual_id is None or month is None or rank is None:
            continue
        sign_data_rows += 1
        key = (str(month), str(qual_id))
        rank_int = int(rank)
        incumbent = best_rank.get(key)
        sign_text = str(sign_id)
        if incumbent is None or rank_int < incumbent or (rank_int == incumbent and sign_text < best_sign.get(key, "")):
            best_rank[key] = rank_int
            best_sign[key] = sign_text

    workbook = xlsxwriter.Workbook(str(dst), {"constant_memory": True})
    header_fmt = workbook.add_format(
        {"bold": True, "font_color": "white", "bg_color": "#1F4E79", "border": 1, "align": "center"})
    center_fmt = workbook.add_format({"border": 1, "align": "center"})
    num_fmt = workbook.add_format({"border": 1, "align": "center", "num_format": "0"})
    touched_fmt = workbook.add_format({"border": 1, "align": "center", "bg_color": "#FFF2CC"})

    qual_out = workbook.add_worksheet("资格台账")
    qual_headers = ["资格稳定ID", "业务月", "批准范围", "分组", "状态", "签发证据", "版本", "计入分母", "更正批次"]
    for col, header in enumerate(qual_headers):
        qual_out.write(0, col, header, header_fmt)

    den_after: dict[str, int] = {month: 0 for month in MONTHS_12}
    touched_qual_rows = 0
    qual_data_rows = 0
    out_row = 1
    for _row_number, values in iter_sheet_rows(src, "资格台账"):
        if _row_number == 1 or not values or values[0] is None:
            continue
        qual_data_rows += 1
        month = str(values[1])
        affected = month in AFFECTED_MONTHS
        if affected:
            touched_qual_rows += 1
        row_fmt = touched_fmt if affected else None
        for col, value in enumerate(values[:8]):
            if isinstance(value, int):
                qual_out.write_number(out_row, col, value, num_fmt if col in (6, 7) else (row_fmt or center_fmt))
            elif value is None:
                qual_out.write_blank(out_row, col, None, row_fmt)
            else:
                qual_out.write_string(out_row, col, str(value), row_fmt or center_fmt if col in (1, 2, 4) else None)
        marker = correction_id if affected else (str(values[8]) if len(values) > 8 and values[8] else "")
        qual_out.write_string(out_row, 8, marker, row_fmt or center_fmt)
        den_after[month] = den_after.get(month, 0) + 1
        out_row += 1

    sign_out = workbook.add_worksheet("签约明细")
    sign_headers = ["签约稳定ID", "关联资格ID", "业务月", "范围代码", "优先级", "状态",
                    "行类型", "计入分子(更正后去重)", "更正批次"]
    for col, header in enumerate(sign_headers):
        sign_out.write(0, col, header, header_fmt)

    num_after: dict[str, int] = {month: 0 for month in MONTHS_12}
    touched_sign_rows = 0
    out_row = 1
    for _row_number, values in iter_sheet_rows(src, "签约明细"):
        if _row_number == 1 or not values or values[0] is None:
            continue
        sign_id = str(values[0])
        qual_id = str(values[1])
        month = str(values[2])
        affected = month in AFFECTED_MONTHS
        if affected:
            touched_sign_rows += 1
        key = (month, qual_id)
        if affected:
            winner = best_sign.get(key) == sign_id
            counted = 1 if winner else 0
        else:
            counted = int(values[7] or 1) if len(values) > 7 and values[7] is not None else 1
        num_after[month] += counted
        row_fmt = touched_fmt if affected else None
        for col in range(7):
            value = values[col] if col < len(values) else None
            if isinstance(value, int):
                sign_out.write_number(out_row, col, value, num_fmt if col == 4 else (row_fmt or center_fmt))
            elif value is None:
                sign_out.write_blank(out_row, col, None, row_fmt)
            else:
                sign_out.write_string(out_row, col, str(value), row_fmt or center_fmt if col in (2, 5) else None)
        sign_out.write_number(out_row, 7, counted, num_fmt if not affected else touched_fmt)
        marker = correction_id if affected else (str(values[8]) if len(values) > 8 and values[8] else "")
        sign_out.write_string(out_row, 8, marker, row_fmt or center_fmt)
        out_row += 1
    sign_output_rows = out_row - 1

    summary_out = workbook.add_worksheet("月度汇总")
    for col, header in enumerate(["业务月", "分母(资格数)", "分子(去重签约名额)", "状态"]):
        summary_out.write(0, col, header, header_fmt)
    for row_index, month in enumerate(MONTHS_12):
        row = row_index + 1
        excel_row = row + 1
        summary_out.write_string(row, 0, month, center_fmt)
        summary_out.write_formula(
            row, 1,
            f"=COUNTIFS('资格台账'!$B$2:$B${qual_data_rows + 1},$A{excel_row},'资格台账'!$H$2:$H${qual_data_rows + 1},1)",
            num_fmt, den_after[month])
        summary_out.write_formula(
            row, 2,
            f"=SUMIFS('签约明细'!$H$2:$H${sign_output_rows + 1},"
            f"'签约明细'!$C$2:$C${sign_output_rows + 1},$A{excel_row})",
            num_fmt, num_after[month])
        status_text = "两月更正后" if month in AFFECTED_MONTHS else "其它月签发证据不变"
        summary_out.write_string(row, 3, status_text, center_fmt)

    note_out = workbook.add_worksheet("更正说明")
    note_lines = [
        f"更正单 {correction_id}：仅涉及 {', '.join(AFFECTED_MONTHS)} 两个月的范围优先级去重。",
        f"触及资格明细 {touched_qual_rows} 行、签约明细 {touched_sign_rows} 行；"
        f"全档明细 {qual_data_rows + sign_data_rows} 行；触达比例 "
        f"{(touched_qual_rows + touched_sign_rows) / max(1, qual_data_rows + sign_data_rows):.4f}。",
        "其它十个月记录原样流式透传，汇总值更正前后一致；Jan/Feb 跨区域重复签收按批准优先级只计一个名额。",
    ]
    for index, line in enumerate(note_lines):
        note_out.write_string(index, 0, line)
    workbook.close()

    elapsed = time.perf_counter() - started
    peak_rss = _rss_mib()
    touched = touched_qual_rows + touched_sign_rows
    total_detail = qual_data_rows + sign_data_rows
    after_summary = {month: {"denominator": den_after[month], "numerator": num_after[month]} for month in MONTHS_12}
    other_unchanged = all(
        before_summary.get(month, {}).get("numerator") == after_summary[month]["numerator"]
        and before_summary.get(month, {}).get("denominator") == after_summary[month]["denominator"]
        for month in MONTHS_12 if month not in AFFECTED_MONTHS
    )
    jan_feb_changed = any(
        before_summary.get(month, {}).get("numerator") != after_summary[month]["numerator"]
        for month in AFFECTED_MONTHS
    )
    metrics = {
        "correction_id": correction_id,
        "source_workbook": str(src),
        "corrected_workbook": str(dst),
        "qualification_rows": qual_data_rows,
        "signing_rows": sign_data_rows,
        "total_detail_rows": total_detail,
        "affected_months": AFFECTED_MONTHS,
        "touched_qual_rows": touched_qual_rows,
        "touched_sign_rows": touched_sign_rows,
        "touched_detail_rows": touched,
        "touched_fraction": round(touched / max(1, total_detail), 6),
        "touch_limit": TOUCH_LIMIT,
        "touch_within_limit": touched / max(1, total_detail) < TOUCH_LIMIT,
        "other_months_stats_unchanged": other_unchanged,
        "affected_months_changed": jan_feb_changed,
        "before_summary": before_summary,
        "after_summary": after_summary,
        "correct_seconds": round(elapsed, 2),
        "rss_baseline_mib": round(rss_baseline, 2),
        "correction_peak_rss_mib": round(peak_rss, 2),
        "extra_peak_rss_mib": round(max(0.0, peak_rss - rss_baseline), 2),
        "memory_limit_mib": MEMORY_LIMIT_MIB,
        "memory_within_limit": max(0.0, peak_rss - rss_baseline) <= MEMORY_LIMIT_MIB,
        "corrected_bytes": dst.stat().st_size,
        "passed": False,
    }
    metrics["passed"] = bool(
        metrics["touch_within_limit"]
        and metrics["memory_within_limit"]
        and other_unchanged
        and jan_feb_changed
    )
    if result_path:
        result_path = Path(result_path)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    return metrics


def run_benchmark(out_dir: str | Path, rows: int = 100_000) -> dict[str, Any]:
    """生成十万档并在独立子进程中执行装入+更正（单独计量内存）。"""
    import subprocess
    import sys

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    source = out_dir / "GSB62969_large_100k_archive.xlsx"
    corrected = out_dir / "GSB62969_large_100k_corrected.xlsx"
    correct_result = out_dir / "bench_correct_result.json"

    generation = generate_large_workbook(source, rows=rows)
    command = [
        sys.executable, "-m", "gsb_signing.bench", "correct",
        "--src", str(source), "--dst", str(corrected), "--result", str(correct_result),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, cwd=str(Path(__file__).resolve().parent.parent))
    if completed.returncode != 0:
        raise RuntimeError(f"基准更正子进程失败：\nSTDOUT:{completed.stdout}\nSTDERR:{completed.stderr}")
    correction = json.loads(correct_result.read_text(encoding="utf-8"))
    report = {
        "task": "GSB1109-PERSONAL-62969 scale benchmark",
        "rows_requested": rows,
        "generation": generation,
        "correction": correction,
        "thresholds": {"touched_fraction_lt": TOUCH_LIMIT, "extra_memory_mib_lte": MEMORY_LIMIT_MIB},
        "passed": bool(correction["passed"]),
    }
    (out_dir / "bench_result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB62969 十万资格规模基准")
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="生成并更正（含子进程内存计量）")
    run_parser.add_argument("--out-dir", default="deliverables/bench")
    run_parser.add_argument("--rows", type=int, default=100_000)
    correct_parser = sub.add_parser("correct", help="流式装入工作簿并执行两月更正")
    correct_parser.add_argument("--src", required=True)
    correct_parser.add_argument("--dst", required=True)
    correct_parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)

    if args.command == "run":
        report = run_benchmark(args.out_dir, rows=args.rows)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2
    metrics = correct_workbook(args.src, args.dst, result_path=args.result)
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    return 0 if metrics["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
