"""Tests for correction resolution and authority ordering."""

from __future__ import annotations

from datetime import date, datetime, timezone

from daily_report.model import CorrectionDocument, CorrectionOperation, DeviceConfig, SegmentRecord
from daily_report.resolve import resolve_day_account

UTC = timezone.utc
DEVICE = DeviceConfig(device_id="d1", timezone="UTC", anchor_hour=0)
DAY = date(2026, 1, 10)


def dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, 10, hour, minute, tzinfo=UTC)


def seg(seg_id: str, start_h: int, end_h: int) -> SegmentRecord:
    return SegmentRecord(segment_id=seg_id, device_id="d1", start=dt(start_h), end=dt(end_h))


def correction(
    cid: str, authority_hour: int, ops: list[CorrectionOperation], seq: int = 0
) -> CorrectionDocument:
    return CorrectionDocument(
        correction_id=cid,
        authority_at=datetime(2026, 1, 11, authority_hour, 0, tzinfo=UTC),
        operations=ops,
        device_ids=["d1"],
        covers=[("d1", DAY.isoformat())],
        authority_seq=seq,
    )


def test_plain_segments_partition() -> None:
    account = resolve_day_account(
        DEVICE,
        DAY,
        segments=[seg("s1", 1, 3), seg("s2", 5, 6)],
        downtime_records=[],
        corrections=[],
    )
    assert account.window_ms == 24 * 3600 * 1000
    assert account.covered_ms == 3 * 3600 * 1000
    assert account.unobserved_ms == 21 * 3600 * 1000
    assert account.explicit_downtime_ms == 0


def test_void_segments_by_id() -> None:
    c = correction("c-void", 10, [CorrectionOperation(op="void_segments", segment_ids=["s1"])])
    account = resolve_day_account(
        DEVICE,
        DAY,
        segments=[seg("s1", 1, 3), seg("s2", 5, 6)],
        downtime_records=[],
        corrections=[c],
    )
    assert account.covered_ms == 1 * 3600 * 1000  # only s2


def test_older_late_void_loses_to_newer_add() -> None:
    """The core late-supplement rule: old authority applied first, so a newer
    correction that re-adds the same range wins.
    """
    old = correction(
        "c-old-late",
        8,
        [
            CorrectionOperation(op="void_observation_intervals", intervals=[(dt(2), dt(4))]),
            CorrectionOperation(op="add_downtime", intervals=[(dt(2), dt(4))]),
        ],
    )
    new = correction(
        "c-new-signed",
        12,
        [
            CorrectionOperation(op="add_observations", intervals=[(dt(2), dt(4))]),
        ],
        seq=1,
    )
    account = resolve_day_account(
        DEVICE,
        DAY,
        segments=[],
        downtime_records=[],
        corrections=[new, old],  # deliberately unordered input
    )
    assert account.covered_ms == 2 * 3600 * 1000
    # The old doc's downtime on the same range is neutralized by coverage.
    assert account.explicit_downtime_ms == 0
    assert account.unobserved_ms == 22 * 3600 * 1000


def test_newer_void_beats_older_add() -> None:
    old = correction(
        "c-old-add",
        8,
        [
            CorrectionOperation(op="add_observations", intervals=[(dt(2), dt(4))]),
        ],
    )
    new = correction(
        "c-new-void",
        12,
        [
            CorrectionOperation(op="void_observation_intervals", intervals=[(dt(2), dt(4))]),
        ],
    )
    account = resolve_day_account(
        DEVICE,
        DAY,
        segments=[],
        downtime_records=[],
        corrections=[old, new],
    )
    assert account.covered_ms == 0
    assert account.unobserved_ms == 24 * 3600 * 1000


def test_ingestion_order_does_not_change_result() -> None:
    c_old = correction(
        "c-old",
        8,
        [
            CorrectionOperation(op="add_observations", intervals=[(dt(1), dt(2))]),
        ],
    )
    c_new = correction(
        "c-new",
        9,
        [
            CorrectionOperation(op="add_observations", intervals=[(dt(3), dt(4))]),
        ],
    )
    a = resolve_day_account(
        DEVICE, DAY, segments=[], downtime_records=[], corrections=[c_old, c_new]
    )
    b = resolve_day_account(
        DEVICE, DAY, segments=[], downtime_records=[], corrections=[c_new, c_old]
    )
    assert a.to_cell_dict() == b.to_cell_dict()


def test_anchor_shift_window_uses_device_timezone() -> None:
    ny = DeviceConfig(device_id="ny", timezone="America/New_York", anchor_hour=8)
    account = resolve_day_account(
        ny,
        date(2026, 10, 31),
        segments=[],
        downtime_records=[],
        corrections=[],
    )
    assert account.window_ms == 25 * 3600 * 1000
    assert account.unobserved_ms == 25 * 3600 * 1000
