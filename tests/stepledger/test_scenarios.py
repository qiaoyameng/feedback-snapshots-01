"""End-to-end acceptance narrative from the ledger brief.

Walks the exact sequence in the requirements and checks the actual amount at
the activity / month / step grain after every kind of change, including
reopening a fresh store from disk.
"""

from __future__ import annotations

from decimal import Decimal

from stepledger import LedgerService

from .conftest import event, legacy, share

D = Decimal


def test_full_narrative_reconciles_every_activity_month_step(tmp_path):
    service = LedgerService(tmp_path)

    # 1. old contract: activity A carries one activity-level total
    service.ingest_legacy_records([legacy("A", "2026-01", "0.05")])

    # 2. new monthly report: 0.05 signed X .02 / Y .02 / Z .01
    service.ingest_events(
        [
            event(
                "approval_issue",
                "n1",
                "B",
                "2026-01",
                shares=[
                    share("X", "0.02"),
                    share("Y", "0.02"),
                    share("Z", "0.01"),
                ],
            ),
            # Y only changes execution month; amount and identity preserved
            event(
                "move_month",
                "n2",
                "B",
                "2026-01",
                steps=["Y"],
                target_month="2026-02",
            ),
            # correction re-signs all three quantiles, even an unchanged one
            event(
                "resign",
                "n3",
                "B",
                "2026-01",
                shares=[
                    share("X", "0.02"),
                    share("Y", "0.01"),
                    share("Z", "0.01"),
                ],
            ),
        ]
    )

    # after resign the moved Y is re-created in Jan at the new amount
    assert service.reopen().activity_months("B") == {
        "2026-01": {"X": D("0.02"), "Y": D("0.01"), "Z": D("0.01")},
        "2026-02": {"Y": D("0.02")},
    }

    # 3. two steps share an amount; cross-month refund leaves one cent behind
    service.ingest_events(
        [
            event(
                "approval_issue",
                "p1",
                "C",
                "2026-01",
                shares=[share("X", "0.02"), share("Y", "0.02")],
            ),
            event(
                "move_month",
                "p2",
                "C",
                "2026-01",
                steps=["X"],
                target_month="2026-02",
            ),
            event(
                "refund",
                "p3",
                "C",
                "2026-02",
                shares=[share("X", "0.01")],
            ),
        ]
    )
    assert service.reopen().activity_months("C") == {
        "2026-01": {"Y": D("0.02")},
        "2026-02": {"X": D("0.01")},
    }

    # 4. legacy refund read back twice from the old format applies once
    service.ingest_legacy_records(
        [
            legacy("L", "2026-01", "0.03"),
            legacy("L", "2026-01", "-0.01"),
        ]
    )
    service.ingest_legacy_records([legacy("L", "2026-01", "-0.01")])
    assert service.reopen().activity_months("L") == {
        "2026-01": {"MAIN": D("0.02")}
    }

    # 5. publish Jan, then a late correction rewrites the older month
    service.publish_month("2026-01")
    service.ingest_events(
        [
            event(
                "correction",
                "late",
                "B",
                "2026-03",
                target_month="2026-01",
                shares=[share("X", "0.04")],
            )
        ]
    )

    expected_current = service.reconcile()
    service.close()

    # 6. a brand-new process reopening the files reaches the identical books
    reopened = LedgerService(tmp_path)
    assert reopened.reconcile() == expected_current
    assert reopened.current_report("2026-01")["B"] == {"X": D("0.04")}

    # the published history still answers with the approval in force then
    historical = reopened.historical_report("2026-01")
    assert historical["B"] == {
        "X": D("0.02"),
        "Y": D("0.01"),
        "Z": D("0.01"),
    }
    assert historical["L"] == {"MAIN": D("0.02")}
    assert reopened.historical_revisions("2026-01") == 1

    # month totals are exact cent sums, never float noise
    assert reopened.reopen().month_total("2026-02") == D("0.03")
