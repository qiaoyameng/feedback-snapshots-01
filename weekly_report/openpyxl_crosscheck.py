"""用 openpyxl（独立于 XlsxWriter 的读取器）交叉打开产物并做一次另存回环。

由流水线用系统 Python（含 openpyxl）调用：
    python3 weekly_report/openpyxl_crosscheck.py <xlsx> [<xlsx> ...]

输出 JSON 到 stdout。任何不一致都会在 JSON 的 ``errors`` 中列出，
并以退出码 1 结束。openpyxl 不可用时退出码 3（流水线据此标记 skipped）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _cache_points(ref) -> dict[str, object]:
    if ref is None:
        return {}
    cache = getattr(ref, "numCache", None) or getattr(ref, "strCache", None)
    if cache is None:
        return {}
    points = {}
    for point in cache.pt or []:
        points[str(point.idx)] = point.v
    return points


def inspect_with_openpyxl(path: Path, reopen_dir: Path) -> dict:
    import openpyxl

    result: dict = {"path": str(path), "sheets": [], "charts": [], "errors": []}
    workbook = openpyxl.load_workbook(path)
    result["sheets"] = workbook.sheetnames

    source_grid = {
        "day": workbook["日统计"],
        "detail": workbook["维修明细"],
    }
    day_ws = source_grid["day"]
    source_median: dict[int, float] = {}
    source_labels: dict[int, str] = {}
    for offset in range(7):
        excel_row = 4 + offset
        median_value = day_ws.cell(row=excel_row, column=13).value  # M
        label_value = day_ws.cell(row=excel_row, column=12).value  # L
        if isinstance(median_value, (int, float)):
            source_median[offset] = float(median_value)
        if label_value is not None:
            source_labels[offset] = str(label_value)

    original_chart_caches: list[dict] = []
    for worksheet in workbook.worksheets:
        for chart in getattr(worksheet, "_charts", []) or []:
            chart_info = {
                "sheet": worksheet.title,
                "chart_type": type(chart).__name__,
                "series": [],
            }
            for series in chart.series:
                series_info: dict = {}
                try:
                    val_ref = series.val.numRef
                    series_info["val_formula"] = val_ref.f if val_ref else None
                    series_info["val_cache"] = _cache_points(val_ref)
                except Exception as exc:  # noqa: BLE001 - 交叉检查需记录全部异常
                    series_info["val_error"] = repr(exc)
                try:
                    cat = series.cat
                    ref = getattr(cat, "numRef", None) or getattr(cat, "strRef", None)
                    series_info["cat_formula"] = ref.f if ref else None
                    series_info["cat_cache"] = _cache_points(ref)
                except Exception as exc:  # noqa: BLE001
                    series_info["cat_error"] = repr(exc)
                chart_info["series"].append(series_info)
                if series_info.get("val_formula") and "$M$4:$M$10" in (
                    series_info["val_formula"] or ""
                ).replace("$", "$"):
                    cache = {
                        int(idx): float(value)
                        for idx, value in series_info.get("val_cache", {}).items()
                        if value is not None
                    }
                    if cache != source_median:
                        result["errors"].append(
                            f"{path.name}: openpyxl 读到的折线缓存 {cache} "
                            f"与 M 列源值 {source_median} 不一致"
                        )
                    cat_cache = {
                        int(idx): value
                        for idx, value in series_info.get("cat_cache", {}).items()
                    }
                    if cat_cache != source_labels:
                        result["errors"].append(
                            f"{path.name}: 类别缓存 {cat_cache} "
                            f"与 L 列 {source_labels} 不一致"
                        )
                original_chart_caches.append(chart_info)
            result["charts"].append(chart_info)

    # 模拟“正常打开后另存”：openpyxl 重新写出，再读回图表缓存比对。
    reopen_path = reopen_dir / f"openpyxl_reopen_{path.name}"
    reopen_dir.mkdir(parents=True, exist_ok=True)
    workbook.save(reopen_path)
    reopened = openpyxl.load_workbook(reopen_path)
    reopened_caches: list[dict] = []
    for worksheet in reopened.worksheets:
        for chart in getattr(worksheet, "_charts", []) or []:
            for series in chart.series:
                try:
                    val_ref = series.val.numRef
                    reopened_caches.append(_cache_points(val_ref))
                except Exception:  # noqa: BLE001
                    continue
    original_val_caches = [
        item.get("val_cache", {})
        for chart_info in original_chart_caches
        for item in chart_info["series"]
        if "val_cache" in item
    ]
    if len(reopened_caches) != len(original_val_caches):
        result["errors"].append(
            f"{path.name}: 另存回环后序列数 {len(reopened_caches)} "
            f"!= 原 {len(original_val_caches)}"
        )
    else:
        for index, (before, after) in enumerate(
            zip(original_val_caches, reopened_caches)
        ):
            if {str(k): str(v) for k, v in before.items()} != {
                str(k): str(v) for k, v in after.items()
            }:
                result["errors"].append(
                    f"{path.name}: 序列 {index} 另存前后缓存变化 {before} -> {after}"
                )
    result["reopen_copy"] = str(reopen_path)
    return result


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: openpyxl_crosscheck.py <xlsx> ...", file=sys.stderr)
        return 2
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        print(json.dumps({"skipped": "openpyxl not available"}, ensure_ascii=False))
        return 3

    reopen_dir = Path(args[0]).resolve().parent / "openpyxl_reopen"
    reports = []
    errors: list[str] = []
    for raw_path in args:
        path = Path(raw_path).resolve()
        report = inspect_with_openpyxl(path, reopen_dir)
        reports.append(report)
        errors.extend(report["errors"])
    print(
        json.dumps({"reports": reports, "errors": errors}, ensure_ascii=False, indent=2)
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
