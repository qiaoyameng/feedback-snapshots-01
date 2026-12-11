# Copyright Amethyst Reese
# Licensed under the MIT license

"""
Quality-desk hand-over walkthrough.

Run from the repository root:

    python examples/quality_handover.py

The script uses a temporary database and prints the values the shift team can
review: the two publication reports, the per-row rule attribution, the legacy
alias probe, the stale-index diagnosis and the evidence stored for each step.
"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import aiosqlite

from aiosqlite.quality import QualityDesk, seed_reference_scenario


async def build(desk: QualityDesk) -> None:
    await desk.install()
    await seed_reference_scenario(desk)
    await desk.publish("2025-Q4")
    await desk.publish("2026-Q1")


def show(title: str, value: Any) -> None:
    print(f"\n== {title} ==")
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


async def run(database: Path) -> None:
    async with aiosqlite.connect(database) as db:
        desk = QualityDesk(db)
        await build(desk)

        old = await desk.report("2025-Q4")
        new = await desk.report("2026-Q1")
        show(
            "2025-Q4 report",
            [
                {
                    "source": row.source,
                    "measure": row.measure,
                    "applied_rule": row.applied_rule,
                    "status": row.status,
                }
                for row in old
            ],
        )
        show(
            "2026-Q1 report",
            [
                {
                    "source": row.source,
                    "measure": row.measure,
                    "applied_rule": row.applied_rule,
                    "status": row.status,
                    "issuer": row.issuer,
                    "evidence": row.evidence,
                }
                for row in new
            ],
        )

        filtered = await desk.report("2026-Q1", max_measure=4)
        show("2026-Q1 measure < 4", [row.source for row in filtered])

        old_filtered = await desk.report("2025-Q4", max_measure=4)
        show("2025-Q4 measure < 4", [row.source for row in old_filtered])

        artifact = await desk.artifact("2026-Q1")
        show("2026-Q1 audit", artifact["audit"])
        show("2026-Q1 rule usage", artifact["rule_usage"])
        show("2026-Q1 publish calls", artifact["rule_calls"])

        # A conflict must withhold only the affected source.
        await desk.add_declarations(
            "2026-Q1", [("A", "v2", "other-issuer", "conflicting declaration")]
        )
        await desk.publish("2026-Q1", replace=True)
        conflict = await desk.report("2026-Q1")
        show(
            "2026-Q1 after conflicting declaration",
            [
                {
                    "source": row.source,
                    "measure": row.measure,
                    "status": row.status,
                }
                for row in conflict
            ],
        )

    # Reopen to prove both publications survive a connection close.
    async with aiosqlite.connect(database) as db:
        desk = QualityDesk(db)
        await desk.install()
        show(
            "reopened publications",
            {
                publication: [
                    (row.source, row.measure, row.applied_rule, row.status)
                    for row in await desk.report(publication)
                ]
                for publication in await desk.publications()
            },
        )

        # Hand the shared legacy function over to v2 without rebuilding yet.
        await desk.bind_legacy("v2")
        broken = await desk.diagnose("2026-Q1")
        show(
            "diagnosis before index rebuild",
            {
                "cause": broken.cause,
                "index_is_stale": broken.index_is_stale,
                "connection_rule_is_old": broken.connection_rule_is_old,
                "indexed": broken.indexed,
                "scanned": broken.scanned,
                "expected": broken.expected,
                "query_plans": {
                    key: list(value) for key, value in broken.query_plans.items()
                },
            },
        )

        await desk.rebuild_indexes()
        fixed = await desk.diagnose("2026-Q1")
        show(
            "diagnosis after index rebuild",
            {
                "cause": fixed.cause,
                "index_is_stale": fixed.index_is_stale,
                "connection_rule_is_old": fixed.connection_rule_is_old,
                "query_plans": {
                    key: list(value) for key, value in fixed.query_plans.items()
                },
            },
        )

        new_rows = await desk.versioned_report("2026-Q1", max_measure=4)
        old_rows = await desk.legacy_report("2026-Q1", max_measure=4)
        show("new entry point < 4", [(row.source, row.measure) for row in new_rows])
        show("old entry point < 4", [(row.source, row.measure) for row in old_rows])
        show(
            "entrypoint evidence phases",
            [item["entrypoint"] for item in await desk.entrypoint_evidence("2026-Q1")],
        )


def main() -> None:
    with TemporaryDirectory() as td:
        asyncio.run(run(Path(td) / "quality.db"))


if __name__ == "__main__":
    main()
