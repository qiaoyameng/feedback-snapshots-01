"""Step-level ledger demo on top of real marshmallow.

Run with the repository installed (``pip install -e .``)::

    python examples/stepledger_demo.py

It reopens an old activity-level contract and a new step-level monthly book,
applies every change kind in the ledger brief, reconciles the actual amount at
the activity / month / step grain, and shows why a single-activity change does
not read unrelated activity bodies.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from stepledger import LedgerService


def share(step: str, amount: str) -> dict:
    return {"step": step, "amount": amount}


def event(event_type: str, event_id: str, activity_id: str, month: str, **kw):
    return {"type": event_type, "event_id": event_id,
            "activity_id": activity_id, "month": month, **kw}


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        service = LedgerService(directory)

        # old contract: one activity total, two-decimal text money
        service.ingest_legacy_records([
            {"activity_id": "A", "month": "2026-01", "amount": "0.05"},
        ])

        # new monthly report: 0.05 split X .02 / Y .02 / Z .01
        service.ingest_events([
            event("approval_issue", "n1", "B", "2026-01", shares=[
                share("X", "0.02"), share("Y", "0.02"), share("Z", "0.01")]),
            # Y only moves execution month; step identity and amount persist
            event("move_month", "n2", "B", "2026-01",
                  steps=["Y"], target_month="2026-02"),
            # approval quantile update re-signs every step of the month
            event("resign", "n3", "B", "2026-01", shares=[
                share("X", "0.03"), share("Y", "0.01"), share("Z", "0.01")]),
        ])

        # cross-month partial refund with a one-cent residual in the old book
        service.ingest_events([
            event("approval_issue", "p1", "C", "2026-01", shares=[
                share("X", "0.02"), share("Y", "0.02")]),
            event("move_month", "p2", "C", "2026-01",
                  steps=["X"], target_month="2026-02"),
            event("refund", "p3", "C", "2026-02",
                  shares=[share("X", "0.01")]),
        ])

        # a legacy refund read back twice is applied once
        service.ingest_legacy_records([
            {"activity_id": "L", "month": "2026-01", "amount": "0.03"},
            {"activity_id": "L", "month": "2026-01", "amount": "-0.01"},
        ])
        service.ingest_legacy_records([
            {"activity_id": "L", "month": "2026-01", "amount": "-0.01"},
        ])

        print("== reconciled actual amounts (activity / month / step) ==")
        print(json.dumps(service.reconcile(), indent=2, default=str))

        service.publish_month("2026-01")

        # late correction arrives in March but rewrites the published Jan book
        service.ingest_events([
            event("correction", "late", "B", "2026-03",
                  target_month="2026-01", shares=[share("X", "0.05")]),
        ])

        print("\ncurrent Jan B:", service.current_report("2026-01")["B"])
        print("published Jan B (historical approval):",
              service.historical_report("2026-01")["B"])

        # full replay vs continued publishing must be identical
        expected = service.reconcile()
        service.close()
        reopened = LedgerService(directory)
        assert reopened.reconcile() == expected
        print("\nreopened store reconciles to the same books")

        # read amplification: selective reopen only touches one activity body
        reopened.metrics.reset()
        reopened.reopen()
        full_reads = reopened.metrics.records_read
        reopened.metrics.reset()
        reopened.reopen_activity("B")
        selective_reads = reopened.metrics.records_read
        print(f"\nfull reopen read {full_reads} records; "
              f"selective reopen read {selective_reads}")

        journal = Path(directory) / "ledger.events.jsonl"
        print("\njournal is plain marshmallow envelopes, one per line:")
        print(journal.read_text()[:300], "...")


if __name__ == "__main__":
    main()
