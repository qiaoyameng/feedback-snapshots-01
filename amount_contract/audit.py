"""Readback of signed values after upgrade, correction, and downgrade."""

from __future__ import annotations

import json
from typing import Any, Mapping

import sqlalchemy as sa


def verify_history(
    conn: sa.Connection,
    *,
    message_id: str,
    expected_original_amount: int,
    expected_original_currency: str = "CNY",
) -> dict[str, Any]:
    """Return the contract, audits, decisions, and archived source value.

    The function never repairs data.  It raises ``AssertionError`` when the
    signed pre-correction amount is no longer discoverable.
    """

    current = conn.execute(
        sa.text("SELECT * FROM amount_contract WHERE message_id = :id"),
        {"id": message_id},
    ).mappings().first()
    audits = [
        dict(row)
        for row in conn.execute(
            sa.text(
                "SELECT * FROM correction_audit WHERE message_id = :id "
                "ORDER BY audit_id"
            ),
            {"id": message_id},
        ).mappings()
    ]
    decisions = [
        dict(row)
        for row in conn.execute(
            sa.text(
                "SELECT * FROM decision_log WHERE message_id = :id "
                "ORDER BY decision_id"
            ),
            {"id": message_id},
        ).mappings()
    ]
    archived = conn.execute(
        sa.text(
            "SELECT * FROM source_backup WHERE message_id = :id "
            "AND backup_generation = 'legacy'"
        ),
        {"id": message_id},
    ).mappings().first()
    if not audits:
        raise AssertionError(f"no correction audit exists for {message_id}")
    if audits[0]["previous_amount_minor"] != expected_original_amount:
        raise AssertionError(
            "signed original amount changed: "
            f"{audits[0]['previous_amount_minor']} != {expected_original_amount}"
        )
    if audits[0]["previous_currency_code"] != expected_original_currency:
        raise AssertionError(
            "signed original currency changed: "
            f"{audits[0]['previous_currency_code']} != "
            f"{expected_original_currency}"
        )
    if archived is None:
        raise AssertionError(f"legacy source value is not archived for {message_id}")
    archived_row = json.loads(archived["row_json"])
    archived_amount = archived_row.get("amount_minor")
    if archived_amount is not None and int(archived_amount) != expected_original_amount:
        raise AssertionError(
            "archived source amount changed: "
            f"{archived_amount} != {expected_original_amount}"
        )
    return {
        "contract": dict(current) if current is not None else None,
        "audits": audits,
        "decisions": decisions,
        "source_backup": dict(archived) if archived is not None else None,
        "signed_original": {
            "amount_minor": audits[0]["previous_amount_minor"],
            "currency_code": audits[0]["previous_currency_code"],
        },
    }
