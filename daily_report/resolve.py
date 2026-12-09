"""Resolve the effective intervals for one device/shift-day and build a cell.

The resolver is pure: it receives already-fetched documents and returns a
:class:`~daily_report.model.DayAccount`.  The store/service layer is
responsible for fetching exactly the documents that can affect a window
(see ``segments_overlapping``).

Correction ordering
-------------------
All corrections affecting a day are applied oldest-authority-first using
``(authority_at, authority_seq, correction_id)``.  Additive operations
(``add_observations`` / ``add_downtime``) contribute intervals to the
union; void operations remove ranges or named segments.  Because an older
late supplement is applied before a newer signed correction, the newer
correction's adds and voids always win on conflict -- arrival order
(``ingested_at``) is never used for precedence.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from .intervals import (
    Interval,
    clip_many,
    merge_intervals,
    partition_window,
    raw_duration_ms,
)
from .model import (
    CorrectionDocument,
    DayAccount,
    DeviceConfig,
    DowntimeRecord,
    SegmentRecord,
    fingerprint_documents,
)
from .timegrid import ShiftSchedule


def _remove_ranges_from_entries(
    entries: list[tuple[str, Interval]], removals: list[Interval]
) -> list[tuple[str, Interval]]:
    """Remove overlaps with ``removals`` from each tagged interval entry."""
    from .intervals import subtract_union

    removal_union = merge_intervals(removals)
    result: list[tuple[str, Interval]] = []
    for source, interval in entries:
        for piece in subtract_union(interval, removal_union):
            result.append((source, piece))
    return result


def resolve_day_account(
    device: DeviceConfig,
    shift_date: date | str,
    *,
    segments: list[SegmentRecord],
    downtime_records: list[DowntimeRecord],
    corrections: list[CorrectionDocument],
    source_fingerprint_docs: list[Any] | None = None,
) -> DayAccount:
    """Compute the immutable cell for ``(device.device_id, shift_date)``.

    ``segments``/``downtime_records`` are the raw records whose intervals
    overlap the shift window (the service scopes the query);
    ``corrections`` are all signed corrections covering this day.
    """
    if isinstance(shift_date, str):
        shift_date = date.fromisoformat(shift_date)
    schedule = ShiftSchedule(
        timezone_name=device.timezone,
        anchor_hour=device.anchor_hour,
        anchor_minute=device.anchor_minute,
    )
    window = schedule.window_for_date(shift_date)

    # Tagged entries keep segment-id identity for void_segments directives.
    obs_entries: list[tuple[str, Interval]] = [
        (f"segment:{seg.segment_id}", seg.interval) for seg in segments
    ]
    down_entries: list[tuple[str, Interval]] = [
        (f"downtime:{rec.downtime_id}", rec.interval) for rec in downtime_records
    ]

    ordered_corrections = sorted(corrections, key=lambda c: c.authority_key)
    for correction in ordered_corrections:
        for op_index, op in enumerate(correction.operations):
            tag = f"correction:{correction.correction_id}:op{op_index}"
            if op.op == "add_observations":
                obs_entries.extend((tag, Interval(start, end)) for start, end in op.intervals)
            elif op.op == "add_downtime":
                down_entries.extend((tag, Interval(start, end)) for start, end in op.intervals)
            elif op.op == "void_segments":
                void_ids = {f"segment:{sid}" for sid in op.segment_ids}
                obs_entries = [entry for entry in obs_entries if entry[0] not in void_ids]
            elif op.op == "void_observation_intervals":
                removals = [Interval(start, end) for start, end in op.intervals]
                obs_entries = _remove_ranges_from_entries(obs_entries, removals)
            elif op.op == "void_downtime_intervals":
                removals = [Interval(start, end) for start, end in op.intervals]
                down_entries = _remove_ranges_from_entries(down_entries, removals)

    observation_intervals = [interval for _, interval in obs_entries]
    downtime_intervals = [interval for _, interval in down_entries]

    obs_clipped = clip_many(observation_intervals, window.start_utc, window.end_utc)
    down_clipped = clip_many(downtime_intervals, window.start_utc, window.end_utc)

    partition = partition_window(window.start_utc, window.end_utc, obs_clipped, down_clipped)

    raw_obs_ms = raw_duration_ms(obs_clipped)
    union_obs = merge_intervals(obs_clipped)
    duplicated_ms = max(0, raw_obs_ms - sum(iv.duration_ms for iv in union_obs))

    # Fingerprint the *resolved cell content* (effective interval sets and
    # totals), not the raw input list: two computations that resolve to the
    # same grid -- e.g. incremental vs full, or a neutralized late supplement
    # under authority ordering -- must carry the same basis fingerprint.
    fingerprint = fingerprint_documents(
        [
            ("cell", device.device_id, window.key, window.window_ms),
            [iv.to_dict() for iv in partition.covered_intervals],
            [iv.to_dict() for iv in partition.downtime_intervals],
            [iv.to_dict() for iv in partition.unobserved_intervals],
            partition.covered_ms,
            partition.explicit_downtime_ms,
            partition.unobserved_ms,
        ]
    )

    return DayAccount(
        device_id=device.device_id,
        shift_date=window.key,
        timezone=device.timezone,
        anchor_hour=device.anchor_hour,
        anchor_minute=device.anchor_minute,
        window_start_utc=window.start_utc,
        window_end_utc=window.end_utc,
        window_ms=window.window_ms,
        covered_ms=partition.covered_ms,
        explicit_downtime_ms=partition.explicit_downtime_ms,
        unobserved_ms=partition.unobserved_ms,
        raw_observation_ms=raw_obs_ms,
        duplicated_ms=duplicated_ms,
        observation_segment_count=len(segments),
        effective_observation_count=len(partition.covered_intervals),
        covered_intervals=[iv.to_dict() for iv in partition.covered_intervals],
        downtime_intervals=[iv.to_dict() for iv in partition.downtime_intervals],
        unobserved_intervals=[iv.to_dict() for iv in partition.unobserved_intervals],
        basis_fingerprint=fingerprint,
    )
