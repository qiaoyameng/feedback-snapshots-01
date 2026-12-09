"""Command line entry point: ``python -m inventory``.

Without arguments it runs the full offline acceptance scenario against the
deterministic in-memory read port (no MongoDB required).  With
``--mongo-uri`` it runs the same byte/equivalence contract against a real
MongoDB deployment; ``--seed`` optionally populates the benchmark catalog.
"""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

from inventory.acceptance import (
    DEFAULT_ACCEPTANCE_BODY_BYTES,
    DEFAULT_ACCEPTANCE_DOCS,
    format_report,
    run_offline_acceptance,
)
from inventory.benchmark import (
    check_preview_matches_same_version_full,
    run_byte_contract,
    seed_product_catalog,
)
from inventory.service import InventoryService

if TYPE_CHECKING:
    from collections.abc import Sequence


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m inventory",
        description="Consistent store inventory read contract verification.",
    )
    parser.add_argument(
        "--docs",
        type=int,
        default=DEFAULT_ACCEPTANCE_DOCS,
        help="offline benchmark catalog size (default: %(default)s)",
    )
    parser.add_argument(
        "--body-bytes",
        type=int,
        default=DEFAULT_ACCEPTANCE_BODY_BYTES,
        help="large body field size in bytes per product (default: %(default)s)",
    )
    parser.add_argument("--mongo-uri", default=None, help="MongoDB URI for the real read port")
    parser.add_argument("--db", default="commerce", help="MongoDB database name")
    parser.add_argument("--collection", default="products", help="product collection name")
    parser.add_argument("--shop", default="shop-bench", help="shop filter for the Mongo contract")
    parser.add_argument(
        "--seed",
        type=int,
        default=0,
        help="seed this many benchmark products before running the Mongo contract",
    )
    return parser


def run_mongo_mode(args: argparse.Namespace) -> int:
    from inventory.mongo_port import PyMongoReadPort

    port = PyMongoReadPort.from_uri(args.mongo_uri, database=args.db, collection=args.collection)
    try:
        if args.seed:
            seeded = seed_product_catalog(
                port,
                shop_id=args.shop,
                document_count=args.seed,
                body_bytes=args.body_bytes,
            )
            print(f"seeded {seeded} products for shop {args.shop!r}")
        contract = run_byte_contract(port, shop_id=args.shop, narrow_query_count=20)
        print(contract.as_dict())
        service = InventoryService(port)
        ok, problems = check_preview_matches_same_version_full(service, port, args.shop)
        print("preview equivalence:", "PASS" if ok else "FAIL", problems or "")
        return 0 if contract.passed and ok else 1
    finally:
        port.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.mongo_uri:
        return run_mongo_mode(args)
    report = run_offline_acceptance(
        benchmark_docs=args.docs,
        body_bytes=args.body_bytes,
    )
    print(format_report(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
