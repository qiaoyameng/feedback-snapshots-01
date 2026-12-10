"""Command-line entry point for the vendor-sheet reconciler."""

import argparse
import json
import sys
from pathlib import Path

from .html_source import convert_sources, coverage_report
from .ledger import Ledger, compare_cutoffs, cutoff_monotonicity, cutoffs, region_manifest, reopen_manifest, unresolved


DEFAULT_CUTOFFS = (
    "2026-11-01T00:00:00Z",
    "2026-11-02T00:00:00Z",
    "2026-11-03T00:00:00Z",
    "2026-11-04T00:00:00Z",
)


def _specs(args):
    specs = []
    for raw in args.source:
        fields = raw.split("|")
        if len(fields) == 1:
            specs.append({"path": fields[0]})
            continue
        spec = {"path": fields[0]}
        for extra in fields[1:]:
            if "=" not in extra:
                raise SystemExit("source annotation must be key=value: %r" % extra)
            key, value = extra.split("=", 1)
            if key not in ("received_at", "version"):
                raise SystemExit("unknown source annotation: %s" % key)
            spec[key] = value
        specs.append(spec)
    return specs


def build(args):
    root = Path(args.root) if args.root else Path.cwd()
    pages = convert_sources(_specs(args), root=root)
    baseline = {}
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text())
        baseline = _normalize_baseline(baseline)
    ledger = Ledger(pages["rows"], baseline).build()
    manifest = region_manifest(ledger)
    result = {
        "schema": "gsb-reconcile/v1",
        "root": pages["root"],
        "inputs": _public_specs(args),
        "documents": pages["documents"],
        "pages": pages["pages"],
        "grids": pages["grids"],
        "coverage": coverage_report(pages["grids"]),
        "rows": pages["rows"],
        "warnings": pages["warnings"] + ledger.warnings,
        "duplicates": ledger.duplicates,
        "page_duplicates": ledger.page_duplicates,
        "ignored": ledger.ignored,
        "prior_writes": ledger.prior_writes,
        "history_events": ledger.history_events,
        "manifest": manifest,
        "reopened": reopen_manifest(manifest),
        "unresolved": unresolved(ledger),
        "observations": [item.to_dict() for key, item in sorted(ledger.records.items())],
        "cutoffs": cutoffs(pages["rows"], args.cutoff or default_cutoffs(pages["rows"]), baseline),
    }
    return result


def _normalize_baseline(raw):
    if isinstance(raw, dict) and "records" in raw:
        raw = raw["records"]
    result = {}
    for item in raw:
        key = (
            str(item.get("region") or ""),
            str(item.get("model") or ""),
            str(item.get("record_id") or ""),
        )
        result[key] = {
            "confirmed_quantity": item.get("confirmed_quantity", item.get("quantity")),
            "origin": item.get("origin"),
            "label": item.get("label"),
            "state": item.get("state"),
        }
    return result


def default_cutoffs(rows):
    stamps = sorted({row.get("received_at") for row in rows if row.get("received_at")})
    return stamps if stamps else list(DEFAULT_CUTOFFS)


def _public_specs(args):
    return [
        dict(spec) for spec in _specs(args)
    ]


def _write(path, value, indent=2):
    if path == "-":
        json.dump(value, sys.stdout, ensure_ascii=False, indent=indent, sort_keys=True)
        sys.stdout.write("\n")
        return
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=indent, sort_keys=True)
    target.write_text(text + "\n")


def summary(result):
    lines = []
    totals = result["manifest"]["totals"]
    for region, total in sorted(totals.items()):
        lines.append("%s 合计 %s" % (region or "(未标地区)", total))
    for item in result["unresolved"]:
        lines.append(
            "待核 %s/%s/%s confirmed=%s"
            % (
                item["region"], item["model"], item["record_id"],
                item["confirmed_quantity"],
            )
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", required=True,
                        help="PATH[|received_at=ISO][|version=SIGNATURE]")
    parser.add_argument("--root", default=None, help="root for relative paths in output")
    parser.add_argument("--baseline", default=None, help="prior report JSON")
    parser.add_argument("--cutoff", action="append", default=None, help="ISO delivery cutoff")
    parser.add_argument("--out", default="reconcile.json", help="full output JSON, or - for stdout")
    parser.add_argument("--manifest-out", default="region-manifest.json",
                        help="compact reopenable regional manifest")
    parser.add_argument("--pages-out", default=None, help="span-aware page/grid bundle")
    parser.add_argument("--unresolved-out", default=None)
    parser.add_argument("--cutoff-report-out", default=None)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args(argv)
    result = build(args)
    _write(args.out, result)
    _write(args.manifest_out, {
        "schema": "gsb-region-manifest/v1",
        "root": result["root"],
        "regions": result["manifest"]["regions"],
        "totals": result["manifest"]["totals"],
        "unresolved": result["unresolved"],
        "cutoffs": [
            {
                "cutoff": item["cutoff"],
                "totals": item["totals"],
                "unresolved_count": len(item["unresolved"]),
                "changes_since_previous": item.get("changes_since_previous"),
            }
            for item in result["cutoffs"]
        ],
    })
    if args.pages_out:
        _write(args.pages_out, {
            "schema": "gsb-pages/v1",
            "root": result["root"],
            "documents": result["documents"],
            "pages": result["pages"],
            "grids": result["grids"],
            "coverage": result["coverage"],
            "rows": result["rows"],
            "warnings": result["warnings"],
        })
    if args.unresolved_out:
        _write(args.unresolved_out, {
            "schema": "gsb-unresolved/v1",
            "unresolved": result["unresolved"],
        })
    if args.cutoff_report_out:
        cutoff_snapshots = result["cutoffs"]
        comparisons = {}
        for index in range(1, len(cutoff_snapshots)):
            comparisons["%s -> %s" % (
                cutoff_snapshots[index - 1]["cutoff"], cutoff_snapshots[index]["cutoff"]
            )] = compare_cutoffs(cutoff_snapshots[index - 1], cutoff_snapshots[index])
        _write(args.cutoff_report_out, {
            "schema": "gsb-cutoff-report/v1",
            "root": result["root"],
            "cutoffs": cutoff_snapshots,
            "comparisons": comparisons,
            "monotonicity_issues": cutoff_monotonicity(cutoff_snapshots),
        })
    if args.summary:
        sys.stdout.write(summary(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
