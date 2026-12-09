"""Command line entry point for the audit report application."""

from __future__ import annotations

import argparse
from pathlib import Path

from .recalc import recalculate
from .scenario import (
    appended_report,
    boundary_reports,
    corrected_report,
    initial_report,
    report_date_summary,
)
from .verify import chart_pairs, external_links_preserved, named_ranges
from .workbook import write_report_workbook


DEFAULT_OUTPUTS = (
    ("initial", "初版班表与日报.xlsx", initial_report),
    ("corrected", "更正版班表与日报.xlsx", corrected_report),
    ("appended", "新增正常班后的班表与日报.xlsx", appended_report),
)

BOUNDARY_OUTPUTS = (
    ("no_observation", "边界_无有效观测.xlsx"),
    ("zero_incidents", "边界_有工时零险情.xlsx"),
)


def _audit(path: Path) -> None:
    """Fail loudly if a generated file can't be recalculated from its formulas."""
    for sheet, cells in recalculate(str(path)).items():
        for reference, value in cells.items():
            if value == "UNKNOWN":
                raise RuntimeError(f"{path.name}: {sheet}!{reference} not recalculable")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("out"),
        help="directory for the generated XLSX files",
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    summaries = {}
    for key, filename, builder in DEFAULT_OUTPUTS:
        report = builder()
        path = args.output / filename
        write_report_workbook(report, path)
        _audit(path)
        summaries[key] = report_date_summary(report)
        print(f"wrote {path}")

    boundaries = boundary_reports()
    for key, filename in BOUNDARY_OUTPUTS:
        path = args.output / filename
        write_report_workbook(boundaries[key], path)
        _audit(path)
        summaries[key] = report_date_summary(boundaries[key])
        print(f"wrote {path}")

    for key, summary in summaries.items():
        print(
            f"{key}: hours={summary['hours']} confirmed={summary['confirmed']} "
            f"pending={summary['pending']}"
        )
        for row in summary["days"]:
            print(
                f"  {row['date']}: {row['hours']}h, {row['events']} events"
            )

    sample = args.output / DEFAULT_OUTPUTS[0][1]
    print(f"named references: {sorted(named_ranges(sample))}")
    print(f"links valid: {external_links_preserved(sample)}")
    print(f"chart caches: { {k: len(v) for k, v in chart_pairs(sample).items()} }")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
