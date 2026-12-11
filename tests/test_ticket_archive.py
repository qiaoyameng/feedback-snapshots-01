"""Scenario tests for occurrence-based imports and immutable releases."""

from __future__ import annotations

import pytest
from ticket_archive import Archive, FormStatus, TicketError, TicketForm, cli
from ticket_archive.render import columns, render_csv


def source(
    form_no: str,
    origin_no: str,
    value: int,
    *,
    activity: str = "活动甲",
    run_no: int | str = 17,
    start_batch: str | None = None,
    device: str | None = None,
) -> TicketForm:
    return TicketForm(
        form_no=form_no,
        kind="source",
        origin_no=origin_no,
        activity=activity,
        run_no=run_no,
        start_batch=start_batch,
        device=device,
        value=value,
    )


def test_device_generation_keeps_every_occurrence_queryable() -> None:
    archive = Archive()
    archive.import_many(
        [
            source("T-1", "A-1", 4, device="旧设备"),
            source("T-2", "B-1", 6, device="新设备"),
            source("T-3", "C-1", 3, device="独立设备"),
        ]
    )
    archive.import_form(
        TicketForm(
            form_no="K-1",
            kind="correction",
            origin_no="A-1",
            value=5,
            note="明确指向旧设备那一次",
        )
    )

    # Activity name plus run number is not an occurrence key.
    same_name_and_run = archive.find(activity="活动甲", run_no=17)
    assert {item.origin_no for item in same_name_and_run} == {"A-1", "B-1", "C-1"}
    assert {item.current_value for item in same_name_and_run} == {5, 6, 3}

    old_device = archive.occurrence("A-1")
    assert (old_device.baseline_value, old_device.current_value) == (4, 5)
    assert old_device.device == "旧设备"
    assert old_device.forms[-1].form_no == "K-1"
    assert old_device.forms[-1].status is FormStatus.APPLIED

    new_device = archive.occurrence("B-1")
    assert (new_device.baseline_value, new_device.current_value) == (6, 6)

    independent = archive.occurrence("C-1")
    assert independent.current_value == 3

    release = archive.release("首版")
    assert [row.measured_value for row in release.rows] == [5, 6, 3]
    assert release.total == 14
    assert release.pending_form_nos == ()


def test_ambiguous_correction_waits_and_supplement_then_cancellation(tmp_path) -> None:
    archive = Archive()
    archive.import_many(
        [
            source("T-1", "A-1", 4, activity="复位活动", run_no=9, start_batch="批前"),
            source("T-2", "B-1", 6, activity="复位活动", run_no=9, start_batch="批后"),
            source("T-3", "C-1", 3, activity="独立活动", run_no=9),
        ]
    )

    ambiguous = archive.import_form(
        TicketForm(
            form_no="K-5",
            kind="correction",
            targets=("A-1", "B-1"),
            value=5,
            revision=1,
        )
    )
    assert ambiguous.status is FormStatus.PENDING
    assert "同时引用 2 次发生" in ambiguous.reason

    first = archive.release("K-5 待核")
    assert first.version == 1
    assert [row.measured_value for row in first.rows] == [4, 6, 3]
    assert first.total == 13
    assert first.pending_form_nos == ("K-5",)

    supplement = archive.import_form(
        TicketForm(
            form_no="F-1", kind="supplement", origin_no="A-1", value=5, revision=1
        )
    )
    assert supplement.status is FormStatus.APPLIED

    second = archive.release("补证生效")
    assert second.version == 2
    assert [row.measured_value for row in second.rows] == [5, 6, 3]
    assert second.total == 14
    assert second.pending_form_nos == ("K-5",)
    assert second.form_status("F-1") is FormStatus.APPLIED

    cancelled = archive.import_form(
        TicketForm(
            form_no="X-1", kind="cancellation", cancels="F-1", value=None, revision=1
        )
    )
    assert cancelled.status is FormStatus.APPLIED

    third = archive.release("撤销 F-1")
    assert third.version == 3
    assert [row.measured_value for row in third.rows] == [4, 6, 3]
    assert third.total == 13
    assert third.pending_form_nos == ("K-5",)
    assert third.form_status("F-1") is FormStatus.CANCELLED

    # Late resends of the old supplement and the original ambiguous
    # correction are duplicates and must not revive or settle anything.
    resend_supplement = archive.import_form(
        TicketForm(
            form_no="F-1", kind="supplement", origin_no="A-1", value=5, revision=1
        )
    )
    resend_correction = archive.import_form(
        TicketForm(
            form_no="K-5",
            kind="correction",
            targets=("A-1", "B-1"),
            value=5,
            revision=1,
        )
    )
    assert resend_supplement.duplicate
    assert resend_supplement.status is FormStatus.CANCELLED
    assert resend_correction.duplicate
    assert resend_correction.status is FormStatus.PENDING

    fourth = archive.release("迟到重送")
    assert fourth.total == 13
    assert [row.measured_value for row in fourth.rows] == [4, 6, 3]

    # The earlier finished product remains intact and auditable.
    assert archive.release_at(2).total == 14
    assert archive.release_at(2).form_status("F-1") is FormStatus.APPLIED
    assert archive.release_at(2).rows[0].measured_value == 5
    assert archive.release_at(1).total == 13
    assert archive.release_at(1).form_status("F-1") is None
    assert tuple(row.measured_value for row in archive.release_at(1).rows) == (4, 6, 3)

    # Later imports never rewrite an earlier snapshot.
    snapshot_before = archive.release_at(2)
    archive.import_form(
        TicketForm(form_no="K-9", kind="correction", origin_no="C-1", value=9)
    )
    assert archive.release_at(2) is snapshot_before
    assert archive.release_at(2).total == 14

    # Every version opens with exactly the agreed three columns.
    expected_headers = ("原票号", "测次号", "测量值")
    for version in (1, 2, 3, 4):
        release = archive.release_at(version)
        csv_text = render_csv(release, labels="zh")
        assert csv_text.splitlines()[0].split(",") == list(expected_headers)
        assert len(release.to_rows(labels="zh")[0]) == 3
        with (tmp_path / f"v{version}.csv").open("w", encoding="utf-8") as handle:
            handle.write(csv_text)
    assert columns() == ("origin_no", "run_no", "measured_value")


def test_same_displayed_value_still_gets_separate_tickets() -> None:
    archive = Archive()
    archive.import_many(
        [
            source("T-1", "A-1", 3, device="设备一"),
            source("T-2", "B-1", 3, device="设备二"),
        ]
    )

    release = archive.release()
    assert [row.origin_no for row in release.rows] == ["A-1", "B-1"]
    assert [row.measured_value for row in release.rows] == [3, 3]
    assert release.total == 6


def test_original_ticket_numbers_cannot_be_reused() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))

    with pytest.raises(TicketError, match="不能重用"):
        archive.import_form(source("T-1", "A-1", 9))
    with pytest.raises(TicketError, match="不能重用"):
        archive.import_form(source("T-9", "A-1", 9))


def test_correction_must_use_expected_value_when_supplied() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))
    archive.import_form(
        TicketForm(form_no="K-1", kind="correction", origin_no="A-1", value=5)
    )
    stale = archive.import_form(
        TicketForm(
            form_no="K-2", kind="correction", origin_no="A-1", value=7, expected_value=4
        )
    )
    assert stale.status is FormStatus.PENDING
    assert archive.occurrence("A-1").current_value == 5


def test_chinese_headers_from_csv() -> None:
    archive = Archive()
    results = archive.import_csv(
        "表单号,类型,原票号,活动名,测次号,设备,测量值\n"
        "T-1,来票,A-1,活动甲,17,旧设备,4\n"
        "K-1,校订,A-1,,, ,5\n"
    )
    assert results[0].status is FormStatus.APPLIED
    assert results[1].status is FormStatus.APPLIED
    assert archive.current().total == 5
    assert archive.occurrence("A-1").baseline_value == 4


def test_cancellation_before_its_target_arrives() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))
    early = archive.import_form(
        TicketForm(form_no="X-1", kind="cancellation", cancels="F-9")
    )
    assert early.status is FormStatus.PENDING
    assert "尚未收到" in early.reason

    archive.import_form(
        TicketForm(form_no="F-9", kind="supplement", origin_no="A-1", value=5)
    )
    assert archive.form("X-1").status is FormStatus.APPLIED
    assert archive.form("F-9").status is FormStatus.CANCELLED
    assert archive.current().total == 4
    assert {record.form_no for record in archive.occurrence("A-1").forms} == {
        "T-1",
        "F-9",
        "X-1",
    }


def test_source_ticket_cannot_be_cancelled() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))
    refused = archive.import_form(
        TicketForm(form_no="X-1", kind="cancellation", cancels="T-1")
    )
    assert refused.status is FormStatus.PENDING
    assert "不能撤销" in refused.reason
    assert archive.current().total == 4


def test_stacked_corrections_apply_in_arrival_order() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))
    archive.import_form(
        TicketForm(form_no="K-1", kind="correction", origin_no="A-1", value=5)
    )
    archive.import_form(
        TicketForm(form_no="K-2", kind="correction", origin_no="A-1", value=7)
    )

    occurrence = archive.occurrence("A-1")
    assert occurrence.baseline_value == 4
    assert occurrence.current_value == 7
    assert [record.form_no for record in occurrence.forms] == ["T-1", "K-1", "K-2"]
    assert archive.current().total == 7


def test_duplicate_supplement_after_cancellation_stays_cancelled() -> None:
    archive = Archive()
    archive.import_form(source("T-1", "A-1", 4))
    archive.import_form(
        TicketForm(form_no="F-1", kind="supplement", origin_no="A-1", value=5)
    )
    archive.import_form(TicketForm(form_no="X-1", kind="cancellation", cancels="F-1"))
    resend = archive.import_form(
        TicketForm(form_no="F-1", kind="supplement", origin_no="A-1", value=5)
    )

    assert resend.duplicate
    assert resend.status is FormStatus.CANCELLED
    assert archive.occurrence("A-1").current_value == 4


def test_cli_persists_versions_across_processes(tmp_path, capsys) -> None:
    store = tmp_path / "events.jsonl"
    forms = tmp_path / "forms.json"
    forms.write_text(
        '[{"form_no": "T-1", "kind": "source", "origin_no": "A-1",'
        ' "activity": "活动甲", "run_no": 9, "value": 4},'
        ' {"form_no": "K-5", "kind": "correction",'
        ' "targets": ["A-1", "B-1"], "value": 5}]',
        encoding="utf-8",
    )
    assert cli.main(["--store", str(store), "import", str(forms), "--release"]) == 0
    capsys.readouterr()

    assert cli.main(["--store", str(store), "show", "--version", "1", "--csv"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines() == ["原票号,测次号,测量值", "A-1,9,4"]

    assert cli.main(["--store", str(store), "form", "K-5"]) == 0
    assert "pending" in capsys.readouterr().out
