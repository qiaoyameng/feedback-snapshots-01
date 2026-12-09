"""Command-line entry point for the scrape replay diagnostic.

Usage:
  python -m scrape_pair_diag report  CAPTURE.tar [--tolerance 1] [--json out]
  python -m scrape_pair_diag verify  CAPTURE.tar [--tolerance 1]
"""

import argparse
import json
import sys
from typing import List, Optional

from .capture import CaptureError, load_capture
from .report import analyze_capture, report_digest


def _fmt(value) -> str:
    if value is None:
        return "None"
    if isinstance(value, str):
        return value
    return f"{value:g}" if isinstance(value, float) else str(value)


def _pair_line(p: dict) -> str:
    return (f"T[{p['temperature_receipt']}]@{_fmt(p['temperature_time_s'])}s"
            f"={_fmt(p['temperature_value'])} <-> "
            f"R[{p['return_receipt']}]@{_fmt(p['return_time_s'])}s"
            f"={_fmt(p['return_value'])}  delta={_fmt(p['delta_s'])}s")


def _render_text(report: dict) -> str:
    lines: List[str] = []
    cap = report["capture"]
    lines.append(f"capture id:  {cap['capture_id']}")
    lines.append(f"capture sha256: {cap['sha256']}")
    lines.append(f"diagnostic version: {cap['diagnostic_version']}")
    lines.append(f"tolerance: {report['tolerance_s']} s")
    lines.append("")
    for station in report["stations"]:
        lines.append(f"== station {station['station']} ==")
        lines.append(
            f"valid pairs: {station['valid_pair_count']}   "
            f"total deviation: {station['total_deviation_s']} s   "
            f"candidates: {station['candidate_count']}")
        if station["significant_ambiguity"]:
            lines.append(
                "AMBIGUOUS: equally compliant candidates (same pair count and "
                "total deviation) imply different correlations; both real "
                "pairing tables follow.")
        elif station["ambiguous"]:
            lines.append(
                "ambiguity: distinct physical pairings, same conclusions")
        for cand in station["candidates"]:
            w = cand["witness"]
            lines.append(
                f"  candidate {cand['index']}: correlation={_fmt(cand['correlation'])}"
                f"  pairs={w['count']}  deviation={w['total_deviation_s']}s"
                f"  coverage={w['covered_observations']}/{w['eligible_observations']}"
                f"  witness={w['digest'][:12]}")
            for p in cand["detail"]:
                lines.append(f"      {_pair_line(p)}")
        for row in station["unpaired"]:
            lines.append(
                f"  unpaired {row['source']}[{row['receipt']}] "
                f"value={_fmt(row['value_text'])} "
                f"time={_fmt(row['measurement_time_s'])} -> {row['reason']}")
        if station["validation_receipts"]:
            lines.append(
                "  recomputed coefficient traced to receipts: "
                + "  ".join(f"{t}->{r}" for t, r in station["validation_receipts"]))
        for group in station["independent_retests"]:
            lines.append(
                f"  independent retest ({group['source']}) at "
                f"{group['measurement_time_s']}s: "
                + ", ".join(f"[{o['receipt']}]={_fmt(o['value_text'])}"
                            f"(used_by={o['used_by_candidates']})"
                            for o in group["observations"]))
        for row in station["pending_evidence"]:
            lines.append(
                f"  PENDING {row['source']}[{row['receipt']}] "
                f"value={_fmt(row['value_text'])} "
                f"measurement_time={_fmt(row['measurement_time_s'])} "
                f"scrape_time={_fmt(row['scrape_time_s'])} "
                f"({'; '.join(row['pending_reasons'])})")
        legacy = station["legacy"]
        lines.append(
            f"  legacy report: pairs={legacy['pair_count']} "
            f"deviation={legacy['total_deviation_s']}s "
            f"correlation={_fmt(legacy['correlation'])} "
            f"reused_temperature={legacy['duplicate_temperature_receipts']}")
        for p in legacy["pairs"]:
            mark = " REUSED" if p["temperature_reused"] else ""
            lines.append(
                f"      legacy T[{p['temperature_receipt']}]@{_fmt(p['temperature_time_s'])}s"
                f" <-> R[{p['return_receipt']}]@{_fmt(p['return_time_s'])}s"
                f" delta={_fmt(p['delta_s'])}s{mark}")
        for loc in legacy["distortion_locations"]:
            lines.append(
                f"      DISTORTION return[{_fmt(loc['return_receipt'])}]: genuine "
                f"T[{_fmt(loc['genuine_temperature_receipt'])}] vs legacy "
                f"T[{_fmt(loc['legacy_temperature_receipt'])}] -- {loc['reason']}")
        lines.append("")
    totals = report["totals"]
    lines.append(
        f"TOTAL valid pairs: {totals['valid_pair_count']}  "
        f"deviation: {totals['total_deviation_s']} s")
    lines.append(f"report digest: {report_digest(report)}")
    return "\n".join(lines)


def _build_report(args) -> dict:
    capture = load_capture(args.capture, args.expect_sha256)
    tolerance = args.tolerance
    return analyze_capture(capture, tolerance)


def cmd_report(args) -> int:
    report = _build_report(args)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
    print(_render_text(report))
    return 0


def cmd_verify(args) -> int:
    """Replay a capture and assert reproducibility of its witness digest."""
    report = _build_report(args)
    digest = report_digest(report)
    print(f"capture sha256: {report['capture']['sha256']}")
    print(f"report digest:  {digest}")
    print(f"stations:       {len(report['stations'])}")
    print(f"valid pairs:    {report['totals']['valid_pair_count']}")
    print(f"candidates:     "
          f"{sum(s['candidate_count'] for s in report['stations'])}")
    if args.against:
        with open(args.against, "r", encoding="utf-8") as fh:
            other = json.load(fh)
        other_digest = report_digest(other)
        if other_digest != digest:
            print(f"MISMATCH: reference digest {other_digest}", file=sys.stderr)
            return 1
        print("MATCH: replay reproduces the sealed reference digest")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scrape_pair_diag")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func in (("report", cmd_report), ("verify", cmd_verify)):
        p = sub.add_parser(name)
        p.add_argument("capture")
        p.add_argument("--tolerance", type=float, default=1.0)
        p.add_argument("--expect-sha256", default=None)
        p.add_argument("--json", default=None)
        if name == "verify":
            p.add_argument("--against", default=None)
        p.set_defaults(func=func)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except CaptureError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
