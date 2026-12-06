r"""Command-line entry point for the local catalog importer.

Usage::

    python -m parsel.catalog_import --old old-page.html \\
        --batch batch-page.html \\
        --reconciliation acknowledgement-1.html \\
        --report old --edition S1

The command reads every page through the same Parsel node schema as the
library, applies the reconciliation deliveries in the order given, and prints
either the verified old-edition report or the batch publication view.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import CatalogImport, CatalogImportError


def _pages(values: list[str]) -> list[tuple[str, str]]:
    pages: list[tuple[str, str]] = []
    for value in values:
        path = Path(value)
        pages.append((str(path), path.read_text(encoding="utf-8")))
    return pages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m parsel.catalog_import",
        description="Import a supplier catalog reconciliation over Parsel nodes.",
    )
    parser.add_argument(
        "--old",
        action="append",
        required=True,
        metavar="PAGE",
        help="old-edition catalog page (repeat for supplements)",
    )
    parser.add_argument(
        "--batch",
        action="append",
        required=True,
        metavar="PAGE",
        help="batch catalog page",
    )
    parser.add_argument(
        "--reconciliation",
        action="append",
        default=[],
        metavar="PAGE",
        help="reconciliation page, applied in the order given",
    )
    parser.add_argument(
        "--report",
        choices=["old", "batch", "history", "inbound"],
        default="old",
        help="report to print",
    )
    parser.add_argument("--edition", required=True, help="edition id")
    parser.add_argument(
        "--cutoff",
        type=int,
        default=None,
        help="evaluate the report at this revision cutoff",
    )
    args = parser.parse_args(argv)

    importer = CatalogImport()
    try:
        for page_id, text in _pages(args.old):
            importer.load_old(page_id, text)
        for page_id, text in _pages(args.batch):
            importer.load_batch(page_id, text)
        for page_id, text in _pages(args.reconciliation):
            page = importer.load_reconciliation(page_id, text)
            importer.import_page(page)
    except CatalogImportError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.report == "old":
        payload = importer.report_old(args.edition, args.cutoff)
    elif args.report == "batch":
        payload = importer.report_batch(args.edition, args.cutoff)
    elif args.report == "history":
        payload = {
            "edition": args.edition,
            "revisions": [
                {
                    "revision": revision.revision,
                    "claim": revision.claim_id,
                    "action": revision.action,
                    "variant": revision.old_location.variant,
                    "official": revision.official,
                    "supersedes": revision.supersedes,
                    "evidence": revision.evidence,
                }
                for revision in importer.history(args.edition)
            ],
        }
    else:
        payload = {
            "edition": args.edition,
            "rows": importer.warehouse_rows(args.edition),
        }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
