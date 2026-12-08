"""Shared fixtures and wire-format builders for the stepledger tests.

Builders return plain ``dict`` envelopes exactly as they would arrive on the
wire, so every test exercises the real marshmallow load path.
"""

from __future__ import annotations

import pytest

from stepledger import LedgerService


def share(step: str, amount: str) -> dict:
    return {"step": step, "amount": amount}


def legacy(activity_id: str, month: str, amount: str, event_id=None) -> dict:
    record = {
        "activity_id": activity_id,
        "month": month,
        "amount": amount,
    }
    if event_id is not None:
        record["event_id"] = event_id
    return record


def event(
    event_type: str,
    event_id: str,
    activity_id: str,
    month: str,
    *,
    shares=None,
    steps=None,
    target_month=None,
) -> dict:
    record = {
        "type": event_type,
        "event_id": event_id,
        "activity_id": activity_id,
        "month": month,
    }
    if shares is not None:
        record["shares"] = shares
    if steps is not None:
        record["steps"] = steps
    if target_month is not None:
        record["target_month"] = target_month
    return record


@pytest.fixture
def service(tmp_path):
    ledger = LedgerService(tmp_path)
    yield ledger
    ledger.close()
