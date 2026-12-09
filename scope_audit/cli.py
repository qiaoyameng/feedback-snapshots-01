"""Command line entry point for the scoped shard audit."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .core import (
    AuditError,
    AuditState,
    Ledger,
    LicenseError,
    VersionBuilder,
    load_release_spec,
    run_audit,
    write_manifest,
    write_report_exports,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scope-audit",
        description=(
            "Audit joblib shard measurements with separate planned, measured, "
            "and release scopes. Every report version remains readable."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser(
        "run", help="Ingest shards and issue all license versions"
    )
    run.add_argument(
        "--input", required=True, help="Directory with shards/, plan.json, licenses/"
    )
    run.add_argument(
        "--output", required=True, help="Directory for state/, export/, manifest.json"
    )
    run.add_argument(
        "--n-jobs", type=int, default=1, help="Parallel workers for group recompute"
    )
    run.add_argument(
        "--backend",
        default="threading",
        help="joblib backend used for group recompute",
    )
    run.add_argument(
        "--reset",
        action="store_true",
        help="Drop prior state and rebuild every version from scratch",
    )

    issue = subparsers.add_parser(
        "issue", help="Issue one license version into existing state"
    )
    issue.add_argument("--input", required=True)
    issue.add_argument("--output", required=True)
    issue.add_argument("--version", required=True)
    issue.add_argument("--n-jobs", type=int, default=1)
    issue.add_argument("--backend", default="threading")

    lookup = subparsers.add_parser(
        "lookup", help="Look up sample or measurement in a version"
    )
    lookup.add_argument("--output", required=True, help="Audit output directory")
    lookup.add_argument("--version", required=True, help="Report version, e.g. v2")
    lookup.add_argument("--sample", help="Sample identity as group/sample")
    lookup.add_argument("--measurement", help="Measurement id")
    lookup.add_argument(
        "--value-key",
        help="Value key; returns every row carrying that measured value",
    )

    scopes = subparsers.add_parser("scopes", help="Print the three scope totals")
    scopes.add_argument("--output", required=True)
    scopes.add_argument("--version", help="Report version; default is the latest")

    export = subparsers.add_parser(
        "export", help="Rewrite export files for stored versions"
    )
    export.add_argument("--output", required=True)

    return parser


def _split_sample(value: str) -> tuple[str, str]:
    if "/" in value:
        group, sample = value.split("/", 1)
        return group, sample
    if ":" in value:
        group, sample = value.split(":", 1)
        return group, sample
    raise AuditError("--sample must be written as group/sample")


def _cmd_run(args) -> int:
    result = run_audit(
        args.input,
        args.output,
        n_jobs=args.n_jobs,
        backend=args.backend,
        reset=args.reset,
    )
    for report in result["reports"]:
        scopes = report["scopes"]
        print(
            f"{report['report_version']}: planned={scopes['planned']['total']} "
            f"measured={scopes['measured']['total']} "
            f"release={scopes['release']['ratio']} "
            f"(denominator={scopes['release']['denominator']})"
        )
    print(f"manifest: {result['manifest']}")
    return 0


def _latest_version(state: AuditState) -> str:
    row = state.connection.execute(
        "SELECT report_version FROM reports ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise AuditError("No reports available; run `scope-audit run` first")
    return row["report_version"]


def _cmd_issue(args) -> int:
    ledger = Ledger.from_input(args.input)
    licenses = load_release_spec(args.input)
    state = AuditState(os.path.join(args.output, "state", "audit.sqlite3"))
    try:
        state.ingest(ledger)
        builder = VersionBuilder(
            ledger,
            licenses,
            state=state,
            n_jobs=args.n_jobs,
            backend=args.backend,
        )
        report = builder.build(args.version)
        state.put_report(report)
        write_report_exports(state, report, args.output)
        write_manifest(state, args.output)
        scopes = report["scopes"]
        print(
            f"{report['report_version']}: release={scopes['release']['ratio']} "
            f"denominator={scopes['release']['denominator']}"
        )
        return 0
    finally:
        state.close()


def _cmd_lookup(args) -> int:
    state = AuditState(os.path.join(args.output, "state", "audit.sqlite3"))
    try:
        report = state.get_report(args.version)
        if report is None:
            raise AuditError(f"Report version not found: {args.version}")
        rows = report["rows"]
        if args.sample:
            group, sample = _split_sample(args.sample)
            matches = [
                row
                for row in rows
                if row["group_id"] == group and row["sample_id"] == sample
            ]
        elif args.measurement:
            matches = [
                row for row in rows if row.get("measurement_id") == args.measurement
            ]
        elif args.value_key:
            matches = [row for row in rows if row["value_key"] == args.value_key]
        else:
            raise AuditError("Pass one of --sample, --measurement, or --value-key")
        for row in matches:
            print(json.dumps(row, ensure_ascii=False, sort_keys=True))
        if not matches:
            return 1
        return 0
    finally:
        state.close()


def _cmd_scopes(args) -> int:
    state = AuditState(os.path.join(args.output, "state", "audit.sqlite3"))
    try:
        version = args.version or _latest_version(state)
        report = state.get_report(version)
        if report is None:
            raise AuditError(f"Report version not found: {version}")
        print(
            json.dumps(
                {
                    "report_version": version,
                    "scopes": report["scopes"],
                    "integrity": report["integrity"],
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    finally:
        state.close()


def _cmd_export(args) -> int:
    state = AuditState(os.path.join(args.output, "state", "audit.sqlite3"))
    try:
        versions = [
            row["report_version"]
            for row in state.connection.execute(
                "SELECT report_version FROM reports ORDER BY rowid"
            )
        ]
        if not versions:
            raise AuditError("No reports available; run `scope-audit run` first")
        for version in versions:
            report = state.get_report(version)
            write_report_exports(state, report, args.output)
        write_manifest(state, args.output)
        print(f"rewrote {len(versions)} version(s)")
        return 0
    finally:
        state.close()


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "issue":
            return _cmd_issue(args)
        if args.command == "lookup":
            return _cmd_lookup(args)
        if args.command == "scopes":
            return _cmd_scopes(args)
        if args.command == "export":
            return _cmd_export(args)
    except (AuditError, LicenseError) as exc:
        print(f"scope-audit: {exc}", file=sys.stderr)
        return 2
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
