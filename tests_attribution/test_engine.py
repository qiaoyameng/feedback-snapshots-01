"""视图引擎与台账规则的单元测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from temporal_attribution import (
    GroupWarrant,
    Ledger,
    RelationReport,
    SegmentStatus,
    materialize_relation,
)
from temporal_attribution.engine import derive_authorizations

T0 = datetime(2026, 3, 1)
H = timedelta(hours=1)


def _report(hour: int, doc_id: str | None = None) -> RelationReport:
    return RelationReport(
        doc_id=doc_id or f"obs-{hour}",
        relation_id="R",
        measured_at=T0 + hour * H,
        issued_at=T0 + hour * H,
    )


def _warrant(
    doc_id: str,
    group: str,
    start_hour: int,
    end_hour: int | None,
    issued_hour: int = 0,
    corrects: str | None = None,
) -> GroupWarrant:
    return GroupWarrant(
        doc_id=doc_id,
        relation_id="R",
        group_name=group,
        valid_from=T0 + start_hour * H,
        valid_to=None if end_hour is None else T0 + end_hour * H,
        issued_at=T0 + issued_hour * H,
        corrects_doc_id=corrects,
    )


def test_reports_alone_yield_unsupported_segments() -> None:
    segments = materialize_relation(
        tuple(_report(h) for h in range(4)), ()
    )
    assert len(segments) == 1
    assert segments[0].status is SegmentStatus.UNSUPPORTED
    assert segments[0].valid_from == T0
    assert segments[0].valid_to == T0 + 3 * H
    assert segments[0].terminal is True


def test_warrants_without_reports_produce_nothing() -> None:
    segments = materialize_relation((), (_warrant("W1", "甲组", 0, 4),))
    assert segments == ()


def test_adjacent_same_group_warrants_form_continuous_attribution() -> None:
    reports = tuple(_report(h) for h in range(8))
    warrants = (
        _warrant("W1", "甲组", 0, 4),
        _warrant("W2", "甲组", 4, 8),
    )
    segments = materialize_relation(reports, warrants)
    attributed = [s for s in segments if s.status is SegmentStatus.ATTRIBUTED]
    # 同组相邻段对查询者呈现为一条连续的甲组归属
    assert {s.group_name for s in attributed} == {"甲组"}
    assert attributed[0].valid_from == T0
    assert attributed[-1].valid_to == T0 + 7 * H
    assert [s.valid_from for s in attributed] == [T0, T0 + 4 * H]
    # 支持文件逐段可追溯，不跨段混合
    assert attributed[0].supporting_doc_ids == ("W1",)
    assert attributed[1].supporting_doc_ids == ("W2",)


def test_conflict_is_local_and_surroundings_stay_attributed() -> None:
    reports = tuple(_report(h) for h in range(10))
    warrants = (
        _warrant("W1", "甲组", 0, 10),
        _warrant("W2", "乙组", 3, 6, issued_hour=1),
    )
    segments = materialize_relation(reports, warrants)
    statuses = [(s.status, s.group_name) for s in segments]
    assert statuses == [
        (SegmentStatus.ATTRIBUTED, "甲组"),
        (SegmentStatus.FROZEN_DISPUTE, None),
        (SegmentStatus.ATTRIBUTED, "甲组"),
    ]
    frozen = next(s for s in segments if s.status is SegmentStatus.FROZEN_DISPUTE)
    assert frozen.valid_from == T0 + 3 * H
    assert frozen.valid_to == T0 + 6 * H
    assert frozen.supporting_doc_ids == ("W1", "W2")


def test_same_group_overlapping_warrants_are_not_a_dispute() -> None:
    reports = tuple(_report(h) for h in range(6))
    warrants = (
        _warrant("W1", "甲组", 0, 6),
        _warrant("W2", "甲组", 2, 4, issued_hour=1),
    )
    segments = materialize_relation(reports, warrants)
    assert all(s.status is SegmentStatus.ATTRIBUTED for s in segments)
    assert {s.group_name for s in segments} == {"甲组"}


def test_correction_clips_superseded_warrant_only_inside_window() -> None:
    warrants = (
        _warrant("W1", "甲组", 0, 10),
        _warrant("W2", "乙组", 4, 6, issued_hour=2, corrects="W1"),
    )
    authorizations = derive_authorizations(warrants)
    by_doc: dict[str, list] = {}
    for auth in authorizations:
        by_doc.setdefault(auth.doc_id, []).append(auth)

    assert len(by_doc["W1"]) == 2
    assert by_doc["W1"][0].valid_to == T0 + 4 * H
    assert by_doc["W1"][1].valid_from == T0 + 6 * H
    assert by_doc["W2"][0].group_name == "乙组"

    reports = tuple(_report(h) for h in range(10))
    segments = materialize_relation(reports, warrants)
    labels = [
        (s.valid_from, s.group_name, s.status) for s in segments
    ]
    assert labels == [
        (T0, "甲组", SegmentStatus.ATTRIBUTED),
        (T0 + 4 * H, "乙组", SegmentStatus.ATTRIBUTED),
        (T0 + 6 * H, "甲组", SegmentStatus.ATTRIBUTED),
    ]


def test_open_ended_correction_clips_everything_after_window_start() -> None:
    warrants = (
        _warrant("W1", "甲组", 0, None),
        _warrant("W2", "乙组", 4, None, issued_hour=2, corrects="W1"),
    )
    authorizations = derive_authorizations(warrants)
    by_doc: dict[str, list] = {}
    for auth in authorizations:
        by_doc.setdefault(auth.doc_id, []).append(auth)

    assert len(by_doc["W1"]) == 1
    assert by_doc["W1"][0].valid_from == T0
    assert by_doc["W1"][0].valid_to == T0 + 4 * H
    assert by_doc["W2"][0].valid_to is None

    reports = tuple(_report(h) for h in range(6))
    segments = materialize_relation(reports, warrants)
    labels = [(s.group_name, s.status) for s in segments]
    assert labels[0] == ("甲组", SegmentStatus.ATTRIBUTED)
    assert labels[-1] == ("乙组", SegmentStatus.ATTRIBUTED)


def test_correction_chain_resolves_regardless_of_input_order() -> None:
    first = _warrant("W1", "甲组", 0, 12)
    second = _warrant("W2", "乙组", 2, 10, issued_hour=1, corrects="W1")
    third = _warrant("W3", "丙组", 4, 6, issued_hour=2, corrects="W2")
    forward = derive_authorizations((first, second, third))
    reverse = derive_authorizations((third, second, first))
    assert forward == reverse


def test_as_of_hides_future_knowledge() -> None:
    reports = tuple(_report(h) for h in range(8))
    warrants = (
        _warrant("W1", "甲组", 0, 8, issued_hour=0),
        _warrant("W2", "乙组", 0, 8, issued_hour=5),
    )
    early = materialize_relation(reports, warrants, as_of=T0 + 2 * H)
    assert all(s.status is SegmentStatus.ATTRIBUTED for s in early)
    assert {s.group_name for s in early} == {"甲组"}

    later = materialize_relation(reports, warrants, as_of=T0 + 6 * H)
    assert any(s.status is SegmentStatus.FROZEN_DISPUTE for s in later)


def test_ledger_rejects_dangling_cross_relation_and_invalid_warrants() -> None:
    ledger = Ledger()
    orphan = _warrant("WX", "甲组", 0, 4, corrects="missing")
    assert ledger.ingest(orphan) is False
    assert not ledger.has_document("WX")
    result = ledger.finalize()
    assert result.rejected[-1].reason == "dangling_correction"

    ledger.ingest(
        GroupWarrant(
            doc_id="W1",
            relation_id="OTHER",
            group_name="甲组",
            valid_from=T0,
            valid_to=T0 + 4 * H,
            issued_at=T0,
        )
    )
    cross = GroupWarrant(
        doc_id="W2",
        relation_id="R",
        group_name="乙组",
        valid_from=T0,
        valid_to=T0 + 2 * H,
        issued_at=T0 + H,
        corrects_doc_id="W1",
    )
    assert ledger.ingest(cross) is False
    assert ledger.events[-1].reason == "correction_cross_relation"

    bad_window = GroupWarrant(
        doc_id="W3",
        relation_id="R",
        group_name="乙组",
        valid_from=T0 + 4 * H,
        valid_to=T0,
        issued_at=T0,
    )
    assert ledger.ingest(bad_window) is False
    assert ledger.events[-1].reason == "invalid_validity_window"


def test_duplicate_ingestion_is_idempotent() -> None:
    ledger = Ledger()
    report = _report(1)
    assert ledger.ingest(report) is True
    assert ledger.ingest(report) is False
    assert ledger.events[-1].reason == "duplicate_ignored"
    assert len(ledger.reports("R")) == 1

    conflicting = RelationReport(
        doc_id=report.doc_id,
        relation_id="R",
        measured_at=report.measured_at + H,
        issued_at=report.issued_at,
    )
    assert ledger.ingest(conflicting) is False
    assert ledger.events[-1].reason == "duplicate_conflict"
    assert len(ledger.reports("R")) == 1


def test_unauthorized_source_is_rejected() -> None:
    ledger = Ledger(authorized_sources=frozenset({"registry"}))
    warrant = GroupWarrant(
        doc_id="W1",
        relation_id="R",
        group_name="甲组",
        valid_from=T0,
        valid_to=T0 + H,
        issued_at=T0,
        source="rogue",
    )
    assert ledger.ingest(warrant) is False
    assert ledger.events[-1].reason == "unauthorized_source"
    assert ledger.warrants("R") == ()

    safe = RelationReport(
        doc_id="O1",
        relation_id="R",
        measured_at=T0,
        issued_at=T0,
        source="telemetry",
    )
    assert ledger.ingest(safe) is True


@pytest.mark.parametrize(
    ("start_hour", "end_hour", "moment_hour", "expected"),
    [
        (0, None, 99, True),
        (2, 5, 2, True),
        (2, 5, 5, False),
        (2, 5, 1, False),
    ],
)
def test_half_open_interval_semantics(
    start_hour: int,
    end_hour: int | None,
    moment_hour: int,
    expected: bool,
) -> None:
    warrant = _warrant("W1", "甲组", start_hour, end_hour)
    assert warrant.covers(T0 + moment_hour * H) is expected
