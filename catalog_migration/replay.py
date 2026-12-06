"""Replay orchestration and command-line entry point.

Run from the repository root::

    .venv/bin/python -m catalog_migration.replay replay
    .venv/bin/python -m catalog_migration.replay verify-snapshot
"""

from __future__ import annotations

import argparse
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from catalog_migration.backends import available_jsonpath_backends, environment_summary
from catalog_migration.compare import compare_field
from catalog_migration.edge_matrix import run_edge_matrix
from catalog_migration.fragments import load_record
from catalog_migration.gate import decide_config
from catalog_migration.model import Manifest, load_manifest
from catalog_migration.report import render_markdown
from catalog_migration.snapshot import build_snapshot, verify_snapshot, write_snapshot

ReplayResult = dict[str, Any]

REPLAY_SCHEMA = "catalog-migration-replay/1"


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _resolve_backends(selection: str) -> list[str]:
    infos = available_jsonpath_backends()
    available = [info.name for info in infos if info.available]
    if selection == "auto":
        return available
    if selection == "all":
        return available
    requested = [name.strip() for name in selection.split(",") if name.strip()]
    return [name for name in requested if name in available]


def _fragment_payload(config: Any, bundle: Any) -> dict[str, Any] | None:
    if config.source_kind != "html_embedded_json" or bundle.fragment is None:
        return None
    report = bundle.fragment
    parsed_feed = None
    parsed_ids = None
    if isinstance(report.parsed, dict):
        parsed_feed = report.parsed.get("feed")
        products = report.parsed.get("products")
        if isinstance(products, list):
            parsed_ids = [
                product.get("product_id")
                for product in products
                if isinstance(product, dict)
            ]
    return {
        "xpath": report.xpath,
        "fragment_index": report.fragment_index,
        "decode": config.fragment.decode if config.fragment else "",
        "raw_escape_marker": report.raw_escape_marker,
        "selected_preview": report.selected_text[:240],
        "parsed_feed": parsed_feed,
        "parsed_product_ids": parsed_ids,
        "decoy_results": report.decoy_results,
    }


def run_replay(
    manifest_path: str | Path = "migration/manifest.json",
    records_root: str | Path | None = None,
    out_dir: str | Path | None = None,
    backends: str = "auto",
    write_artifacts: bool = True,
) -> ReplayResult:
    """Execute the full parallel replay and (by default) write review artifacts."""
    manifest_file = Path(manifest_path).resolve()
    manifest: Manifest = load_manifest(manifest_file)
    root = Path(records_root).resolve() if records_root else manifest.base_dir
    output = Path(out_dir).resolve() if out_dir else manifest.base_dir / "reports"
    output.mkdir(parents=True, exist_ok=True)

    created_at = _now_utc()
    run_id = created_at.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    environment = environment_summary()
    all_backend_infos = available_jsonpath_backends()
    ran_backends = _resolve_backends(backends)
    available_names = [info.name for info in all_backend_infos if info.available]

    config_payloads: list[dict[str, Any]] = []
    migrated: list[str] = []
    retained: list[str] = []

    for config in manifest.configs:
        bundle = load_record(config, root)
        profile = manifest.receiver_profiles.get(
            config.receiver,
            {"on_missing": "preserve", "on_explicit_null": "clear", "on_value": "set"},
        )
        field_reports = [
            compare_field(config, field, bundle.data, ran_backends, profile)
            for field in config.fields
        ]
        decision = decide_config(
            config.id, field_reports, ran_backends, available_names
        )
        if decision["decision"] == "migrate_new_jsonpath":
            migrated.append(config.id)
        else:
            retained.append(config.id)

        config_payloads.append(
            {
                "config_id": config.id,
                "title": config.title,
                "record": config.record,
                "source_kind": config.source_kind,
                "receiver": config.receiver,
                "migration_round": config.migration_round,
                "review_note": config.review_note,
                "parent": {
                    "key": config.parent.key,
                    "label": config.parent.label,
                    "jmes_collection": config.parent.jmes_collection,
                    "jsonpath_collection": config.parent.jsonpath_collection,
                },
                "fragment": _fragment_payload(config, bundle),
                "field_reports": field_reports,
                "decision": decision,
            }
        )

    edge_matrix = run_edge_matrix(root, ran_backends)
    snapshot = build_snapshot(
        manifest, root, environment, run_id, created_at.isoformat()
    )
    snapshot_path = output / "published-old-snapshot.json"
    write_snapshot(snapshot, snapshot_path)
    snapshot_verify = verify_snapshot(snapshot_path, manifest_file, root)

    payload: ReplayResult = {
        "replay_schema": REPLAY_SCHEMA,
        "run_id": run_id,
        "created_at": created_at.isoformat(),
        "manifest_schema": manifest.schema,
        "manifest_path": str(manifest_file),
        "records_root": str(root),
        "environment": environment,
        "backend_selection": backends,
        "ran_backends": ran_backends,
        "all_jsonpath_backends": [info.as_record() for info in all_backend_infos],
        "configs": config_payloads,
        "edge_matrix": edge_matrix,
        "snapshot": snapshot,
        "snapshot_verify": snapshot_verify,
        "summary": {
            "migrated": migrated,
            "retained": retained,
            "total_configs": len(config_payloads),
            "snapshot_verified": snapshot_verify["ok"],
        },
    }

    if write_artifacts:
        (output / "replay-latest.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        decisions_payload = {
            "replay_schema": REPLAY_SCHEMA,
            "run_id": run_id,
            "created_at": created_at.isoformat(),
            "summary": payload["summary"],
            "decisions": [config["decision"] for config in config_payloads],
        }
        (output / "decisions.json").write_text(
            json.dumps(decisions_payload, ensure_ascii=False, indent=2, default=str)
            + "\n",
            encoding="utf-8",
        )
        (output / "replay-report.md").write_text(
            render_markdown(payload), encoding="utf-8"
        )

    return payload


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catalog_migration.replay",
        description="Replay JMESPath -> JSONPath migration checks for the catalog manifest.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    replay_parser = subparsers.add_parser(
        "replay", help="Run the parallel replay and write reports"
    )
    replay_parser.add_argument("--manifest", default="migration/manifest.json")
    replay_parser.add_argument(
        "--records-root",
        default="migration",
        help="Base directory for manifest-relative record paths (default: the manifest directory)",
    )
    replay_parser.add_argument("--out", default="migration/reports")
    replay_parser.add_argument(
        "--backends",
        default="auto",
        help="auto (installed, Parsel precedence), all (same as auto here), or comma list",
    )

    verify_parser = subparsers.add_parser(
        "verify-snapshot",
        help="Re-run old queries and verify the published-value snapshot",
    )
    verify_parser.add_argument("--manifest", default="migration/manifest.json")
    verify_parser.add_argument(
        "--snapshot", default="migration/reports/published-old-snapshot.json"
    )
    verify_parser.add_argument(
        "--records-root",
        default="migration",
        help="Base directory for manifest-relative record paths (default: the manifest directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "replay":
        payload = run_replay(
            manifest_path=args.manifest,
            records_root=args.records_root,
            out_dir=args.out,
            backends=args.backends,
        )
        summary = payload["summary"]
        print(
            f"replay {payload['run_id']}: migrated={summary['migrated']} "
            f"retained={summary['retained']} snapshot_verified={summary['snapshot_verified']}"
        )
        print(f"report: {Path(args.out) / 'replay-report.md'}")
        return 0 if summary["snapshot_verified"] else 2
    if args.command == "verify-snapshot":
        result = verify_snapshot(args.snapshot, args.manifest, args.records_root)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
