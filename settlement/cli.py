"""Rebuild the reference reconciliation and its formal artifacts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .ledger import Ledger
from .report import export_reference, verify_artifacts, write_json
from .scenario import build_crash_recovery_ledger, build_reference_ledger


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish the reference settlement closes and handoff."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts"),
        help="directory for formal close and handoff artifacts",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="optional durable SQLite ledger path",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the ledger and fail on any invariant violation",
    )
    args = parser.parse_args(argv)

    if args.db is not None:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        if args.db.exists():
            ledger = Ledger(args.db)
        else:
            ledger = build_reference_ledger(args.db)
    else:
        ledger = build_reference_ledger()

    summary = export_reference(ledger, args.output)

    checks = ledger.verify() + verify_artifacts(args.output)
    write_json(args.output / "verification.json", checks)
    receipt = ledger.receipt()
    write_json(args.output / "handoff.json", receipt.as_dict())

    print(
        json.dumps(
            {
                "output": str(args.output),
                "reconciliation_totals": summary["reconciliation_totals"],
                "published_totals": summary["published_totals"],
                "checks": len(checks),
                "checks_ok": all(check["ok"] for check in checks),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if args.check and not all(check["ok"] for check in checks):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
