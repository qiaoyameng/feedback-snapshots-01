"""The A-product quality-confirmation incident as a runnable sample."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .ledger import ARTIFACT_SCHEMA, ConfirmationLedger

PRODUCT = "A"
OLD_PERIOD = "2026-10"
NEW_PERIOD = "2026-11"
SAVEPOINT_PERIOD = "2026-12"

MEASUREMENT_REQUEST = "req-measurement-7"
MANUAL_SAME_VALUE_REQUEST = "req-manual-7"
ROLLED_BACK_MANUAL_REQUEST = "req-manual-9"
SAVEPOINT_MANUAL_REQUEST = "req-manual-savepoint-11"

OLD_MEASUREMENT_RECEIPT = f"rcpt:{MEASUREMENT_REQUEST}"
NEW_MANUAL_RECEIPT = f"rcpt:{MANUAL_SAME_VALUE_REQUEST}"
ROLLED_BACK_RECEIPT = f"rcpt:{ROLLED_BACK_MANUAL_REQUEST}"
SAVEPOINT_RECEIPT = f"rcpt:{SAVEPOINT_MANUAL_REQUEST}"

MEASUREMENT_RECEIVED_AT = "2026-10-02T09:15:00+00:00"
MANUAL_RECEIVED_AT = "2026-11-03T10:20:00+00:00"
ROLLED_BACK_RECEIVED_AT = "2026-11-03T11:40:00+00:00"
SAVEPOINT_RECEIVED_AT = "2026-12-01T08:05:00+00:00"

OLD_POSTED_AT = "2026-10-02T09:15:05+00:00"
NEW_POSTED_AT = "2026-11-03T10:20:05+00:00"


async def seed_old_period(ledger: ConfirmationLedger) -> None:
    """Initial state: A has no confirmation, then an automatic 7 is posted."""

    await ledger.record_measurement(
        request_id=MEASUREMENT_REQUEST,
        product=PRODUCT,
        period=OLD_PERIOD,
        issuer="db:measurement-worker",
        received_at=MEASUREMENT_RECEIVED_AT,
        note="initial automatic measurement import",
        lines=[("calibrated_length", 7)],
    )
    result = await ledger.post(
        OLD_MEASUREMENT_RECEIPT,
        posted_at=OLD_POSTED_AT,
        attempted_at="2026-10-02T09:15:04+00:00",
    )
    assert result.committed


async def seed_new_period(ledger: ConfirmationLedger) -> None:
    """A human signs off the same value 7 for a new period."""

    await ledger.record_manual(
        request_id=MANUAL_SAME_VALUE_REQUEST,
        product=PRODUCT,
        period=NEW_PERIOD,
        issuer="human:reviewer-zhang",
        value=7,
        ticket_no="QA-2026-11-0042",
        reviewer="reviewer-zhang",
        reason="visual re-inspection confirmed the measured quantity",
        received_at=MANUAL_RECEIVED_AT,
        note="same value as the old period, different issuer",
    )
    result = await ledger.post(
        NEW_MANUAL_RECEIPT,
        posted_at=NEW_POSTED_AT,
        attempted_at="2026-11-03T10:20:04+00:00",
    )
    assert result.committed


async def seed_rolled_back_request(ledger: ConfirmationLedger) -> None:
    """A durable manual request for 9 is applied, then rolled back whole."""

    await ledger.record_manual(
        request_id=ROLLED_BACK_MANUAL_REQUEST,
        product=PRODUCT,
        period=NEW_PERIOD,
        issuer="human:reviewer-li",
        value=9,
        ticket_no="QA-2026-11-0051",
        reviewer="reviewer-li",
        reason="requested correction pending approval",
        received_at=ROLLED_BACK_RECEIVED_AT,
        note="request kept after rollback",
    )
    result = await ledger.post(
        ROLLED_BACK_RECEIPT,
        replace_existing=True,
        simulate_outer_rollback=True,
        attempted_at="2026-11-03T11:40:04+00:00",
    )
    assert result.applied and not result.committed


async def seed_savepoint_request(ledger: ConfirmationLedger) -> None:
    """A manual write applies inside a savepoint, but the outer transaction dies.

    A short-lived second connection receives the source receipt inside its own
    savepoint and commits it.  The official posting then applies on the main
    connection inside the same savepoint, but its outer transaction is rolled
    back.  The source receipt stays queryable while the posting does not.
    """

    async with await ConfirmationLedger.open(ledger.path) as writer:
        await writer.begin()
        await writer.savepoint("intake")
        await writer.record_manual(
            request_id=SAVEPOINT_MANUAL_REQUEST,
            product=PRODUCT,
            period=SAVEPOINT_PERIOD,
            issuer="human:reviewer-wang",
            value=11,
            ticket_no="QA-2026-12-0007",
            reviewer="reviewer-wang",
            reason="monthly manual confirmation",
            received_at=SAVEPOINT_RECEIVED_AT,
            note="source receipt must survive the cancelled outer transaction",
        )
        await writer.release_savepoint("intake")
        await writer.commit()

    result = await ledger.post(
        SAVEPOINT_RECEIPT,
        use_savepoint=True,
        simulate_outer_rollback=True,
        attempted_at="2026-12-01T08:05:04+00:00",
    )
    assert result.applied and not result.committed


async def build_sample(directory: Any) -> dict[str, Path]:
    """Create the database and statement artifact under ``directory``."""

    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    database = base / "quality-confirmation.sqlite"
    artifact = base / "quality-confirmation.statement.json"

    async with await ConfirmationLedger.open(database) as ledger:
        await seed_old_period(ledger)
        await seed_new_period(ledger)
        await seed_rolled_back_request(ledger)
        await seed_savepoint_request(ledger)
        await ledger.write_artifact(artifact)

    return {"database": database, "artifact": artifact}


def load_artifact(path: Any) -> dict[str, Any]:
    artifact = json.loads(Path(path).read_text(encoding="utf-8"))
    if artifact.get("schema") != ARTIFACT_SCHEMA:
        raise ValueError(f"unexpected artifact schema {artifact.get('schema')!r}")
    return artifact


async def main(directory: Any = None) -> dict[str, Any]:
    """Build the sample and reconcile it after a full reopen."""

    if directory is None:
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            paths = await build_sample(tmp)
            report = await reopen_and_verify(paths)
            report["database"] = str(paths["database"])
            report["artifact"] = str(paths["artifact"])
            return report

    paths = await build_sample(directory)
    return await reopen_and_verify(paths)


async def reopen_and_verify(paths: dict[str, Path]) -> dict[str, Any]:
    async with await ConfirmationLedger.open(paths["database"]) as ledger:
        verification = await ledger.verify_artifact(paths["artifact"])
        old = await ledger.official_row(PRODUCT, OLD_PERIOD)
        new = await ledger.official_row(PRODUCT, NEW_PERIOD)
        rolled_back = await ledger.get_receipt(ROLLED_BACK_RECEIPT)
        savepoint = await ledger.get_receipt(SAVEPOINT_RECEIPT)
        attempts = await ledger.posting_attempts()
        totals = await ledger.totals()

    return {
        "verification": verification,
        "old_period": old,
        "new_period": new,
        "rolled_back": rolled_back,
        "savepoint": savepoint,
        "attempts": attempts,
        "totals": totals,
        "integrity": integrity_report(paths["database"]),
    }


def integrity_report(database: Any) -> dict[str, Any]:
    """Read the official and attempt rows with the standard sqlite3 module."""

    with sqlite3.connect(str(database)) as conn:
        conn.row_factory = sqlite3.Row
        official = [
            dict(row)
            for row in conn.execute(
                """
                SELECT o.product, o.period, o.value, o.issuer, r.kind,
                       o.receipt_id, o.superseded_at
                FROM official_confirmation AS o
                JOIN source_receipt AS r ON r.receipt_id = o.receipt_id
                ORDER BY o.product, o.period, o.confirmation_id
                """
            )
        ]
        attempts = [
            dict(row)
            for row in conn.execute(
                """
                SELECT receipt_id, internal_result, outer_result, detail
                FROM posting_attempt
                ORDER BY attempted_at, attempt_id
                """
            )
        ]
        receipt_values = [
            int(row["value"])
            for row in conn.execute(
                "SELECT value FROM source_receipt ORDER BY received_at, receipt_id"
            )
        ]

    return {
        "official_rows": official,
        "attempts": attempts,
        "receipt_values": receipt_values,
        "receipt_total": sum(receipt_values),
        "statement_total": sum(
            int(row["value"])
            for row in official
            if row["superseded_at"] is None
        ),
    }


if __name__ == "__main__":
    import asyncio
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else None
    print(json.dumps(asyncio.run(main(target)), indent=2, sort_keys=True))
