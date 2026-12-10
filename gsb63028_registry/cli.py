"""Command line entry point: ``python -m gsb63028_registry <command>``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import catalog, spec
from .build import build_all
from .verify import main as verify_main


def _cmd_build(_args: argparse.Namespace) -> int:
    build_all()
    return 0


def _cmd_verify(_args: argparse.Namespace) -> int:
    return verify_main()


def _cmd_search(args: argparse.Namespace) -> int:
    catalog_path = spec.CURRENT_CATALOG_DIR / "aliases_utf8.json"
    if not catalog_path.exists():
        print(f"Catalog missing: {catalog_path}. Run 'build' first.", file=sys.stderr)
        return 2
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    hits = catalog.search_rows(
        payload["records"],
        args.query,
        include_history=args.include_history,
        mode="substring" if args.contains else "exact",
    )
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0 if hits else 1
    print(f"{len(hits)} hit(s) for {args.query!r}")
    for hit in hits:
        print(
            f"- {hit['occ_id']} [{hit['catalog_status']}] {hit['alias_utf8']} "
            f"<- {hit['workstation_id']} | {hit['artifact_path']} | {hit['raw_field_hex']}"
        )
    return 0 if hits else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gsb63028_registry",
        description="GSB1109-PERSONAL-63028 bilingual DICOM alias registry tooling.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("build", help="generate all DICOM samples, catalog and evidence")
    sub.add_parser("verify", help="reopen samples and run every invariant check")

    search = sub.add_parser("search", help="query the UTF-8 current catalog")
    search.add_argument("query")
    search.add_argument("--contains", action="store_true")
    search.add_argument("--include-history", action="store_true")
    search.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "build":
        return _cmd_build(args)
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "search":
        return _cmd_search(args)
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
