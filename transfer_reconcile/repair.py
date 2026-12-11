"""Runnable repair entry point.

Rebuilds the current account (``TransferRecord``) from the immutable event
stream. This is the actual repair for data corrupted by importing a historical
dump whose missing destination column was wrongly written as NULL: the
original revision events still hold the destination, and a replay restores it.

Usage::

    # in-memory
    .venv/bin/python -m transfer_reconcile.repair
    # relative file (note the two slashes; three would resolve to the FS root)
    .venv/bin/python -m transfer_reconcile.repair --db-url sqlite://ledger.sqlite3
    # absolute file
    .venv/bin/python -m transfer_reconcile.repair --db-url sqlite:////data/ledger.sqlite3
"""

from __future__ import annotations

import argparse
import asyncio

from transfer_reconcile.service import LedgerService


async def _run(db_url: str) -> None:
    service = LedgerService(db_url)
    await service.init()
    try:
        projection = await service.rebuild_projection()
        print(f"rebuilt {len(projection)} transfer records from event stream")
        for order_code in sorted(projection):
            state = projection[order_code]
            print(
                f"  {order_code}: active={state['is_active']} "
                f"region={state['current_region']} "
                f"destination={state['destination_warehouse']} "
                f"counted={state['counted_in_inventory']} "
                f"pending_review={state['pending_destination_review']}"
            )
    finally:
        await service.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild the ledger projection from events.")
    parser.add_argument("--db-url", default="sqlite://:memory:")
    args = parser.parse_args()
    asyncio.run(_run(args.db_url))


if __name__ == "__main__":
    main()
