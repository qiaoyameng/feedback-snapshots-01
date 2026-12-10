#!/usr/bin/env python3
"""Query the GSB63028 UTF-8 alias catalog (standalone, stdlib only).

Usage examples
--------------
    python3 search_catalog.py search 曜衡校准
    python3 search_catalog.py search 同衡校准 --include-history
    python3 search_catalog.py search LIGHT-GUIDE --contains --json
    python3 search_catalog.py list --status current

The script reads ``aliases_utf8.json`` from the same directory, so the whole
``current_catalog/`` folder can be copied anywhere and queried without
installing pydicom or the gsb63028_registry package.  Every hit carries the
original DICOM sample path, raw field bytes and Specific Character Set
declaration used to produce the UTF-8 alias.
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parent / "aliases_utf8.json"


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def load_catalog() -> dict:
    if not CATALOG_PATH.exists():
        raise SystemExit(f"catalog not found: {CATALOG_PATH}")
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def match(record: dict, needle: str, contains: bool) -> bool:
    target = nfc(needle)
    if not contains:
        return nfc(record.get("alias_utf8", "")) == target
    haystack = "\n".join(
        [
            nfc(record.get("alias_utf8", "")),
            record.get("alias_en", ""),
            record.get("component_code", ""),
            record.get("registration_id", ""),
        ]
    ).casefold()
    return target.casefold() in haystack


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Search the fictional GSB63028 DICOM component-alias catalog."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="search aliases (exact Chinese alias by default)")
    search.add_argument("query", help="alias text, e.g. 曜衡校准")
    search.add_argument("--contains", action="store_true", help="substring/fuzzy match")
    search.add_argument(
        "--include-history",
        action="store_true",
        help="include superseded generations (e.g. G-1 GEN1)",
    )
    search.add_argument("--json", action="store_true", help="emit JSON hits")

    list_cmd = sub.add_parser("list", help="list catalog records")
    list_cmd.add_argument(
        "--status",
        choices=("current", "history", "all"),
        default="current",
    )
    list_cmd.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    payload = load_catalog()
    records = payload["records"]

    if args.command == "list":
        if args.status != "all":
            records = [r for r in records if r.get("catalog_status") == args.status]
        if args.json:
            print(json.dumps(records, ensure_ascii=False, indent=2))
            return 0
        for row in records:
            print(
                f"{row['occ_id']:28} {row['alias_utf8']:<8} "
                f"{row['workstation_id']:<16} {row['catalog_status']:<7} "
                f"{row['artifact_path']}"
            )
        print(f"\n{len(records)} record(s) from {CATALOG_PATH.name}")
        return 0

    hits = []
    for row in records:
        if not args.include_history and row.get("catalog_status") != "current":
            continue
        if match(row, args.query, args.contains):
            hits.append(row)

    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0 if hits else 1

    print(f"query: {args.query!r}  (history={args.include_history}, contains={args.contains})")
    print(f"catalog: {CATALOG_PATH}")
    print(f"{len(hits)} hit(s)\n")
    for row in hits:
        print(f"- {row['occ_id']}  [{row['catalog_status']}]  alias={row['alias_utf8']}")
        print(f"    registration : {row['registration_id']} / {row['component_code']} {row['component_name_zh']}")
        print(f"    workstation  : {row['workstation_id']} ({row['site_name_zh']})")
        print(f"    sample        : deliverables/{row['artifact_path']}")
        print(f"    field         : {row['dicom_locator_human']}")
        print(f"    declaration   : {json.dumps(row['scs_declared'], ensure_ascii=False)}"
              f"  -> python {row['effective_python_encodings']}")
        print(f"    raw bytes     : {row['raw_field_hex']}")
        print(f"    generation    : {row['generation']}  parent-dependent={row['parent_dependent']}")
    return 0 if hits else 1


if __name__ == "__main__":
    sys.exit(main())
