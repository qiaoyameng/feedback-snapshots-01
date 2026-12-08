"""Unit tests for interval algebra and receipt evidence ordering."""

from __future__ import annotations

from datetime import date

from schema_retirement import coverage
from schema_retirement.archive import Receipt


def test_add_and_subtract_split_a_window():
    base = [(date(2025, 1, 1), date(2025, 6, 30))]
    cut = coverage.subtract(base, (date(2025, 5, 1), date(2025, 5, 31)))
    assert cut == [
        (date(2025, 1, 1), date(2025, 4, 30)),
        (date(2025, 6, 1), date(2025, 6, 30)),
    ]


def test_subtract_at_edges_trims_without_creating_empty_ranges():
    base = [(date(2025, 1, 1), date(2025, 3, 31))]
    cut = coverage.subtract(base, (date(2025, 3, 31), date(2025, 5, 1)))
    assert cut == [(date(2025, 1, 1), date(2025, 3, 30))]
    cut2 = coverage.subtract(cut, (date(2025, 1, 1), date(2025, 1, 2)))
    assert cut2 == [(date(2025, 1, 3), date(2025, 3, 30))]


def _receipt(receipt_id, kind, start, end, recorded, consumer="C001"):
    return Receipt(
        receipt_id=receipt_id,
        consumer=consumer,
        site="S01",
        subject=consumer,
        kind=kind,
        range_start=start,
        range_end=end,
        recorded_at=recorded,
        schema_version="1.0",
        generation="core",
    )


def _provenance(receipt_id, signed_at="2025-01-01T00:00:00Z"):
    return {
        "receipt_id": receipt_id,
        "signer": "urn:governance:coverage",
        "signature": f"sig-{receipt_id}",
        "signed_at": signed_at,
        "observed_at": signed_at,
        "schema_version": "1.0",
    }


def test_later_cancellation_beats_earlier_approval():
    receipts = [
        _receipt("r1", "approve", "2025-01-01", "2025-06-30", "2025-01-10T00:00:00Z"),
        _receipt("r2", "cancel", "2025-05-01", "2025-05-31", "2025-07-02T00:00:00Z"),
    ]
    prov = {key: _provenance(key) for key in ("r1", "r2")}
    states = coverage.build_coverage(receipts, prov, as_of=date(2025, 12, 9))
    state = states["C001"]
    assert state.approved == [(date(2025, 1, 1), date(2025, 6, 30))]
    assert state.intervals == [
        (date(2025, 1, 1), date(2025, 4, 30)),
        (date(2025, 6, 1), date(2025, 6, 30)),
    ]
    assert state.cancelled == [(date(2025, 5, 1), date(2025, 5, 31))]


def test_late_cancellation_after_decision_is_not_applied():
    receipts = [
        _receipt("r1", "approve", "2025-01-01", "2025-06-30", "2025-01-10T00:00:00Z"),
        _receipt("r2", "cancel", "2025-05-01", "2025-05-31", "2025-12-10T00:00:00Z"),
    ]
    prov = {key: _provenance(key) for key in ("r1", "r2")}
    states = coverage.build_coverage(receipts, prov, as_of=date(2025, 12, 9))
    state = states["C001"]
    assert state.intervals == [(date(2025, 1, 1), date(2025, 6, 30))]
    assert any("after decision date" in issue.reason for issue in state.issues)


def test_receipt_without_provenance_cannot_cover_anything():
    receipts = [
        _receipt("r1", "approve", "2025-01-01", "2025-06-30", "2025-01-10T00:00:00Z")
    ]
    states = coverage.build_coverage(receipts, {}, as_of=date(2025, 12, 9))
    state = states["C001"]
    assert state.intervals == []
    assert state.issues and "no provenance" in state.issues[0].reason


def test_uncovered_reports_the_gap_not_the_covered_part():
    assert coverage.uncovered(
        [(date(2025, 1, 1), date(2025, 3, 15))],
        (date(2025, 1, 1), date(2025, 6, 30)),
    ) == [(date(2025, 3, 16), date(2025, 6, 30))]


def test_adjacent_intervals_merge():
    assert coverage.normalise(
        [
            (date(2025, 1, 1), date(2025, 1, 31)),
            (date(2025, 2, 1), date(2025, 2, 28)),
        ]
    ) == [(date(2025, 1, 1), date(2025, 2, 28))]
