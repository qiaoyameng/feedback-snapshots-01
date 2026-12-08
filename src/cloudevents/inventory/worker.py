#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Subprocess worker that ingests proofs and can hard-crash at receipt points.

The worker reads a JSON scenario and runs against an on-disk SQLite store so a
separate process can reopen the database afterwards.  Crash checkpoints use
``os._exit`` (no ``finally``/``atexit`` cleanup), modelling a hard kill:

* ``before_receipt:<event-id>`` fires inside the receipt transaction, before
  commit — the receipt must be absent after restart;
* ``after_receipt:<event-id>`` fires right after the commit — the receipt must
  survive and redelivery must be deduplicated.

Scenario schema::

    {
      "grants": [{"source": "...", "warehouse": "...", "category": "..."}],
      "events": [{"mode": "binary|structured", "id": "...", "source": "...",
                  "type": "com.example.inventory.<kind>.v1", "data": {...}}],
      "crashes": ["before_receipt:evt-2", "after_receipt:evt-3"],
      "recover": true
    }
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from typing import Any, Sequence

from .engine import InventoryService
from .messages import build_message
from .model import MessageMode
from .store import Store

CRASH_EXIT_CODE = 42


def _crash_hook(checkpoint: str) -> None:
    sys.stderr.write(f"[inventory-worker] hard crash at checkpoint {checkpoint}\n")
    sys.stderr.flush()
    os._exit(CRASH_EXIT_CODE)


def run_scenario(db_path: str, scenario: dict[str, Any]) -> dict[str, Any]:
    store = Store(db_path)
    checkpoints: list[str] = list(scenario.get("crashes", []))
    if checkpoints:
        store.install_crash_hook(_crash_hook, checkpoints)

    service = InventoryService(store)
    for grant in scenario.get("grants", []):
        service.grant(grant["source"], grant["warehouse"], grant["category"])

    receipts = []
    for raw in scenario.get("events", []):
        request = build_message(
            MessageMode(raw.get("mode", "structured")),
            raw["id"],
            raw["source"],
            raw["type"],
            raw["data"],
        )
        receipt = service.ingest_http(request.headers, request.body)
        receipts.append(asdict(receipt))

    report = None
    if scenario.get("recover"):
        report = asdict(service.recover())

        def _scope_pair(scope: Any) -> list[str]:
            if isinstance(scope, dict):
                return [scope["warehouse"], scope["category"]]
            return list(scope)

        for field_name in (
            "materialized_scopes",
            "skipped_incomplete",
            "skipped_unauthorized",
            "up_to_date_scopes",
        ):
            report[field_name] = [_scope_pair(scope) for scope in report[field_name]]

    result = {
        "receipts": receipts,
        "report": report,
        "ledger": [asdict(row) for row in service.all_rows()],
    }
    store.close()
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inventory recovery worker")
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--scenario", required=True, help="Scenario JSON path")
    parser.add_argument("--out", help="Optional path for the JSON result")
    args = parser.parse_args(argv)

    with open(args.scenario, encoding="utf-8") as handle:
        scenario = json.load(handle)

    result = run_scenario(args.db, scenario)
    rendered = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(rendered)
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
