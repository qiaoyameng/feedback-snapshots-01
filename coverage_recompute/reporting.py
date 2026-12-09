"""把复算结果落盘为可直接比较、可审计的报表产物。"""

from __future__ import annotations

import csv
import json
import platform
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .dataio import DEFAULT_OUTPUT_DIR
from .engine import (
    DEFAULT_PRIMARY_CONFIG,
    Report,
    build_comparison,
    evaluate_drill,
    run_matrix,
    run_report,
)

COVERAGE_COLUMNS = [
    "version_id",
    "stat_date",
    "cutoff_at",
    "denominator",
    "numerator",
    "coverage_rate",
    "coverage_rate_text",
    "denominator_members",
    "numerator_members",
]

MEMBER_COLUMNS = [
    "version_id",
    "stat_date",
    "member_id",
    "in_sample",
    "eligible",
    "in_denominator",
    "has_service",
    "in_numerator",
    "stations",
    "registration_count",
    "service_count",
    "eligibility_rule_id",
    "approval_id",
    "decision",
    "registration_nos",
    "service_ids",
    "registration_refs_json",
    "service_refs_json",
]


def _write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            flat = dict(row)
            for key, value in list(flat.items()):
                if isinstance(value, (list, dict)):
                    flat[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
            writer.writerow(flat)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _member_csv_rows(report: Report) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cell in report.member_cells:
        rows.append(
            {
                **cell,
                "stations": ";".join(cell["stations"]),
                "registration_nos": ";".join(
                    ref["registration_no"] for ref in cell["registration_refs"]
                ),
                "service_ids": ";".join(
                    ref["service_id"] for ref in cell["service_refs"]
                ),
                "registration_refs_json": cell["registration_refs"],
                "service_refs_json": cell["service_refs"],
            }
        )
    return rows


def write_version_report(output_dir: Path, report: Report) -> dict[str, Path]:
    version_dir = output_dir / report.version["output_dir"]
    paths = {
        "coverage_csv": version_dir / "coverage_by_day.csv",
        "members_csv": version_dir / "members_by_day.csv",
        "source_jsonl": version_dir / "source_records.jsonl",
        "manifest_json": version_dir / "report_manifest.json",
    }
    _write_csv(paths["coverage_csv"], report.daily, COVERAGE_COLUMNS)
    _write_csv(paths["members_csv"], _member_csv_rows(report), MEMBER_COLUMNS)
    _write_jsonl(paths["source_jsonl"], report.source_days)
    _write_json(
        paths["manifest_json"],
        {
            "version": report.version,
            "parallel_config": report.config,
            "shard_meta": report.shard_meta,
            "fingerprints": report.fingerprints(),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        },
    )
    return paths


def write_comparison(output_dir: Path, comparison: dict[str, Any]) -> dict[str, Path]:
    comparison_dir = output_dir / "comparison"
    paths = {
        "daily_csv": comparison_dir / "version_comparison_by_day.csv",
        "member_full_csv": comparison_dir / "member_version_comparison.csv",
        "member_changes_csv": comparison_dir / "member_changes_only.csv",
        "diff_json": comparison_dir / "version_diff.json",
    }
    list_columns = {
        "removed_from_denominator",
        "added_to_denominator",
        "removed_from_numerator",
        "added_to_numerator",
    }
    daily_csv_rows = [
        {
            **row,
            **{key: ";".join(row[key]) for key in list_columns},
        }
        for row in comparison["daily_comparison"]
    ]
    _write_csv(
        paths["daily_csv"],
        daily_csv_rows,
        [
            "stat_date",
            "july_denominator",
            "july_numerator",
            "july_rate",
            "july_rate_text",
            "august_denominator",
            "august_numerator",
            "august_rate",
            "august_rate_text",
            "delta_denominator",
            "delta_numerator",
            "delta_rate_pp",
            "removed_from_denominator",
            "added_to_denominator",
            "removed_from_numerator",
            "added_to_numerator",
        ],
    )
    member_columns = [
        "stat_date",
        "member_id",
        "change_type",
        "july_present",
        "july_eligible",
        "july_in_denominator",
        "july_in_numerator",
        "july_decision",
        "july_approval_id",
        "july_registration_nos",
        "july_service_ids",
        "august_present",
        "august_eligible",
        "august_in_denominator",
        "august_in_numerator",
        "august_decision",
        "august_approval_id",
        "august_registration_nos",
        "august_service_ids",
    ]
    _write_csv(paths["member_full_csv"], comparison["member_comparison"], member_columns)
    _write_csv(paths["member_changes_csv"], comparison["member_changes"], member_columns)
    _write_json(paths["diff_json"], comparison)
    return paths


def _markdown_table(rows: list[dict[str, Any]], columns: list[tuple[str, str]]) -> str:
    header = "| " + " | ".join(title for _, title in columns) + " |"
    separator = "| " + " | ".join("---" for _ in columns) + " |"
    lines = [header, separator]
    for row in rows:
        values = []
        for key, _ in columns:
            value = row.get(key, "")
            if isinstance(value, list):
                value = ", ".join(value)
            if value is None:
                value = ""
            values.append(str(value).replace("|", "\\|"))
        lines.append("| " + " | ".join(values) + " |")
    return "\n".join(lines)


def write_summary_markdown(
    output_dir: Path,
    reports: dict[str, Report],
    comparison: dict[str, Any],
    matrix: dict[str, Any],
    checks: list[dict[str, Any]],
) -> Path:
    july = reports["2025-07-ISSUED"]
    august = reports["2025-08-CORRECTED"]
    passed = sum(1 for check in checks if check["passed"])

    lines: list[str] = []
    lines.append("# 人群覆盖率两版复算结果（Joblib 并行）")
    lines.append("")
    lines.append(f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"- Joblib：{matrix['joblib_version']}（`{matrix['joblib_file']}`）")
    lines.append(f"- Python：{matrix['python_version']} / {matrix['platform']}")
    lines.append(
        "- 主复算设置：`Parallel(n_jobs=2, backend='loky')`，按站分 2 片、"
        "有序列表消费；演练成员 2025-07-03 的两站记录分别落在 shard 0（ST-01）"
        "与 shard 1（ST-02）。"
    )
    lines.append(
        f"- 演练断言：{passed}/{len(checks)} 通过；"
        f"不变性矩阵：{'全部配置指纹一致' if matrix['all_consistent'] else '存在不一致'}。"
    )
    lines.append("")
    lines.append("## 口径")
    lines.append("")
    lines.append("- 报表版本只使用截止时刻前已入档的登记、服务回执、资格规则与审批记录。")
    lines.append("- 分母＝统计日样本中按版本口径合格的去重成员（两站相同有效登记计一人）。")
    lines.append("- 分子＝合格成员中当日存在服务回执者；合格成员当天只计一次。")
    lines.append(
        "- 迟到更正按审批记录的生效日 `2025-07-03` 回溯：8 月更正版将 M-1001 "
        "自 7 月 3 日起移出分子与分母；7 月 2 日登记不受影响。"
    )
    lines.append("")
    lines.append("## 2025 年 7 月签发版（原样复算基线）")
    lines.append("")
    lines.append(
        _markdown_table(
            july.daily,
            [
                ("stat_date", "统计日"),
                ("denominator", "分母（合格人数）"),
                ("numerator", "分子（服务人数）"),
                ("coverage_rate_text", "覆盖率"),
                ("denominator_members", "分母成员"),
                ("numerator_members", "分子成员"),
            ],
        )
    )
    lines.append("")
    lines.append("## 2025 年 8 月迟到更正版")
    lines.append("")
    lines.append(
        _markdown_table(
            august.daily,
            [
                ("stat_date", "统计日"),
                ("denominator", "分母（合格人数）"),
                ("numerator", "分子（服务人数）"),
                ("coverage_rate_text", "覆盖率"),
                ("denominator_members", "分母成员"),
                ("numerator_members", "分子成员"),
            ],
        )
    )
    lines.append("")
    lines.append("## 两版逐日变化（可直接比较）")
    lines.append("")
    lines.append(
        _markdown_table(
            comparison["daily_comparison"],
            [
                ("stat_date", "统计日"),
                ("july_denominator", "7月分母"),
                ("july_numerator", "7月分子"),
                ("july_rate_text", "7月覆盖率"),
                ("august_denominator", "8月分母"),
                ("august_numerator", "8月分子"),
                ("august_rate_text", "8月覆盖率"),
                ("delta_denominator", "分母变化"),
                ("delta_numerator", "分子变化"),
                ("delta_rate_pp", "覆盖率变化(pp)"),
                ("removed_from_denominator", "移出分母"),
                ("added_to_denominator", "新增分母"),
            ],
        )
    )
    lines.append("")
    lines.append("## 演练关键格")
    lines.append("")
    lines.append(
        "- `2025-07-03`：7 月版 **4 分母 / 3 分子 / 75.00%**，M-1001 由"
        " ST-01、ST-02 两条登记合并为一人，且仅有 ST-01 的服务回执 "
        "`SVC-0703-1001-A`，计入分子。"
    )
    lines.append(
        "- `2025-07-03`：8 月更正版 **3 分母 / 2 分子 / 66.67%**，"
        "M-1001 凭审批 `APR-20250812-M1001-REVOKE`（生效日 2025-07-03，"
        "2025-08-12 入档）同时移出分子与分母。"
    )
    lines.append(
        "- `2025-07-02`：两版均为 **3 分母 / 2 分子 / 66.67%**，"
        "M-1001 的 `REG-0702-1001-B` 登记与服务回执在两版中都参与。"
    )
    lines.append("")
    lines.append("## 不变性矩阵（分片位置 / 进程数 / 完成先后）")
    lines.append("")
    version_ids = list(matrix["versions"].keys())
    lines.append(
        "| 配置 | " + " | ".join(version_ids) + " |"
    )
    lines.append("| --- | " + " | ".join("---" for _ in version_ids) + " |")
    config_names = matrix["configs"]
    run_lists = {
        vid: matrix["versions"][vid]["runs"] for vid in version_ids
    }
    for index, config_name in enumerate(config_names):
        cells = [config_name]
        for vid in version_ids:
            run = run_lists[vid][index]
            short = run["fingerprints"]["coverage_by_day"][:12]
            if config_name == "serial_direct_reference":
                cells.append(f"串行基线 `{short}`")
            else:
                mark = "一致" if run["matches_serial_reference"] else "不一致"
                cells.append(f"{mark} `{short}`")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    lines.append(
        "每份报表的三份产物（`coverage_by_day` 覆盖率表、`member_cells` "
        "成员名单、`source_records` 来源记录）均以规范化 JSON 的 SHA-256 "
        "指纹比对；完整指纹见 `invariance/invariance_matrix.json`。"
    )
    lines.append("")
    lines.append("## 演练断言")
    lines.append("")
    for check in checks:
        mark = "✅" if check["passed"] else "❌"
        lines.append(
            f"- {mark} `{check['check_id']}`：{check['description_zh']}"
        )
    lines.append("")
    lines.append("## 产物索引")
    lines.append("")
    lines.append("- `july_issued/coverage_by_day.csv`：7 月签发版逐日覆盖率。")
    lines.append("- `july_issued/members_by_day.csv`：7 月版逐成员名单与来源引用。")
    lines.append("- `july_issued/source_records.jsonl`：7 月版每日入档来源记录与决策链。")
    lines.append("- `august_corrected/`：8 月更正版同构三件套。")
    lines.append("- `comparison/version_comparison_by_day.csv`：两版逐日变化对照。")
    lines.append("- `comparison/member_version_comparison.csv`：两版全量成员逐格对照。")
    lines.append("- `comparison/member_changes_only.csv`：仅发生变化的成员格。")
    lines.append("- `comparison/version_diff.json`：完整结构化差异。")
    lines.append("- `invariance/invariance_matrix.json`：并行配置矩阵与指纹比对。")
    lines.append("- `drill_checks.json`：演练断言机读结果。")
    lines.append("- `results.json`：本次主复算的汇总结果。")
    lines.append("")

    path = output_dir / "SUMMARY.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def run_pipeline(
    data_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    n_jobs: int = 2,
    run_invariance: bool = True,
) -> dict[str, Any]:
    """装载数据 → 主并行复算两版 → 写全部产物 → 不变性矩阵 → 演练断言。"""
    from .dataio import load_dataset

    output_path = Path(output_dir) if output_dir is not None else DEFAULT_OUTPUT_DIR
    output_path.mkdir(parents=True, exist_ok=True)

    dataset = load_dataset(data_dir)
    primary_config = dict(DEFAULT_PRIMARY_CONFIG)
    primary_config["n_jobs"] = int(n_jobs)

    reports: dict[str, Report] = {}
    artifact_paths: dict[str, dict[str, Path]] = {}
    for version in dataset["versions"]:
        report = run_report(dataset, version, primary_config)
        reports[version["version_id"]] = report
        artifact_paths[version["version_id"]] = write_version_report(output_path, report)

    july = reports["2025-07-ISSUED"]
    august = reports["2025-08-CORRECTED"]
    comparison = build_comparison(july, august)
    comparison_paths = write_comparison(output_path, comparison)

    matrix = (
        run_matrix(dataset, dataset["versions"]) if run_invariance else None
    )
    if matrix is not None:
        matrix_path = output_path / "invariance" / "invariance_matrix.json"
        _write_json(matrix_path, matrix)

    checks = evaluate_drill(july, august, comparison, matrix)
    checks_path = output_path / "drill_checks.json"
    _write_json(
        checks_path,
        {
            "all_passed": all(check["passed"] for check in checks),
            "passed": sum(1 for check in checks if check["passed"]),
            "total": len(checks),
            "checks": checks,
        },
    )

    summary_matrix = matrix
    if summary_matrix is None:
        import joblib

        summary_matrix = {
            "all_consistent": None,
            "joblib_version": joblib.__version__,
            "joblib_file": str(Path(joblib.__file__).resolve()),
            "python_version": sys.version.split()[0],
            "platform": platform.platform(),
            "configs": [],
            "versions": {},
        }
    summary_md = write_summary_markdown(
        output_path, reports, comparison, summary_matrix, checks
    )

    results = {
        "output_dir": str(output_path),
        "primary_config": primary_config,
        "reports": {
            version_id: {
                "version": report.version,
                "fingerprints": report.fingerprints(),
                "daily": report.daily,
                "shard_meta": report.shard_meta,
            }
            for version_id, report in reports.items()
        },
        "comparison": {
            "daily_comparison": comparison["daily_comparison"],
            "member_changes": comparison["member_changes"],
        },
        "invariance": matrix,
        "drill_checks": checks,
        "all_drill_checks_passed": all(check["passed"] for check in checks),
        "all_invariance_consistent": matrix["all_consistent"] if matrix else None,
        "artifact_paths": {
            key: {name: str(path) for name, path in paths.items()}
            for key, paths in {**artifact_paths, "comparison": comparison_paths}.items()
        }
        | {
            "summary_markdown": str(summary_md),
            "drill_checks_json": str(checks_path),
            "results_json": str(output_path / "results.json"),
        },
    }
    _write_json(output_path / "results.json", results)
    return results
