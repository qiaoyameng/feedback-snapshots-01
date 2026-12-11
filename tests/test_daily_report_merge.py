from __future__ import annotations

import json

import pytest

from daily_report.cli import main as cli_main
from daily_report.scenario import (
    EFFECTIVE_AT,
    NEW_A_COUNT,
    NEW_SCOPE_A_COUNT,
    OLD_A_COUNT,
    QC_A_NEW_SCOPE,
    QC_B,
    REPORT_DATE,
    REPORT_KEY,
    entry_by_key,
    seed_initial_world,
)
from daily_report.service import DailyReportService, ReportDependencyNotReady


@pytest.fixture
def service(tmp_path):
    db_path = tmp_path / "daily-report.sqlite3"
    with DailyReportService(db_path, clock=lambda: "2026-12-12T11:00:00Z") as svc:
        yield svc


def publish_initial_report(svc: DailyReportService) -> dict:
    seed_initial_world(svc)
    return svc.publish_report(
        request_id="REQ-TEST-V1",
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        device_codes=["A", "B"],
        effective_at=EFFECTIVE_AT,
        duty_officer="测试值班员",
    )


def add_corrected_a_count(svc: DailyReportService) -> dict:
    return svc.record_meter_count(
        count_id=NEW_A_COUNT,
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        group_code="A",
        device_code="A-1001",
        device_name="A 线主电表（更正归属）",
        account_no="ACC-A-NEW-001",
        scope_code="SCOPE-A-BASE",
        reading="2104.75",
        usage="126.75",
        source_document_no="METER-A-NEW-20261212",
        issued_at="2026-12-12T08:45:00Z",
        correction_of_count_id=OLD_A_COUNT,
        attribution_revision=2,
    )


def test_corrected_a_publishes_new_edition_without_recomputing_b_or_dictionary(
    tmp_path,
):
    db_path = tmp_path / "persistent-daily-report.sqlite3"

    first = DailyReportService(db_path, clock=lambda: "2026-12-12T11:00:00Z")
    try:
        v1 = publish_initial_report(first)
        assert v1["version"] == 1
        old_a = entry_by_key(v1, "meter:A")
        assert old_a is not None
        assert old_a["payload"]["attribution"]["device_code"] == "A-1001-old"
        assert old_a["payload"]["usage"]["value"] == "100.00"
    finally:
        first.close()

    reopened = DailyReportService(db_path, clock=lambda: "2026-12-12T11:05:00Z")
    try:
        add_corrected_a_count(reopened)
        new_count = reopened.get_meter_count(NEW_A_COUNT)
        assert new_count is not None
        assert new_count["publication"]["state"] == "unpublished"

        assert reopened.get_report(REPORT_KEY)["version"] == 1
        plan = reopened.build_plan(
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        assert plan["ok"] is True
        assert plan["devices"][0]["meter_count_id"] == NEW_A_COUNT

        v2 = reopened.publish_report(
            request_id="REQ-TEST-V2-A",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
            duty_officer="测试值班员",
        )
        assert v2["version"] == 2
        assert v2["already_applied"] is False

        new_a = entry_by_key(v2, "meter:A")
        b_quality = entry_by_key(v2, "quality:B")
        b_device = entry_by_key(v2, "device_report:B")
        dictionary_entry = entry_by_key(v2, "dictionary:quality:pass")
        assert new_a is not None
        assert b_quality is not None
        assert b_device is not None
        assert dictionary_entry is not None

        assert new_a["payload"]["count_id"] == NEW_A_COUNT
        assert new_a["payload"]["attribution"]["device_code"] == "A-1001"
        assert new_a["payload"]["usage"] == {"value": "126.75", "unit": "kwh"}

        assert b_quality["payload"]["quality_id"] == QC_B
        assert b_quality["payload"]["conclusion"] == "pass"
        assert b_quality["basis"]["sources"][0]["source_id"] == QC_B
        assert b_quality["basis"]["reused_calculation"] is True
        assert b_device["basis"]["sources"][1]["source_id"] == QC_B
        assert any(
            source["source_id"] == "zh-CN:device:B" and source["reused"] is True
            for source in b_device["basis"]["sources"]
        )
        assert dictionary_entry["basis"]["reused_calculation"] is True

        replay = reopened.publish_report(
            request_id="REQ-TEST-V2-A",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        assert replay["already_applied"] is True
        assert replay["replayed"] is True
        assert [report["version"] for report in reopened.list_reports(REPORT_KEY)] == [1, 2]

        counts = reopened.calculation_counts()
        b_groups = [
            group
            for group in counts["groups"]
            if group["kind"] == "quality_assessment" and QC_B in group["subject_key"]
        ]
        dictionary_groups = [
            group for group in counts["groups"] if group["kind"] == "dictionary_compile"
        ]
        assert sum(group["count"] for group in b_groups) == 1
        assert sum(group["count"] for group in dictionary_groups) == 1
        assert counts["total_actual_calculations"] == 3

        old_report = reopened.get_report(REPORT_KEY, 1)
        assert old_report is not None
        old_a_after = entry_by_key(old_report, "meter:A")
        assert old_a_after is not None
        assert old_a_after["payload"]["attribution"]["device_code"] == "A-1001-old"
        assert old_a_after["payload"]["usage"]["value"] == "100.00"

        latest = reopened.get_report(REPORT_KEY)
        assert latest is not None
        assert latest["version"] == 2
    finally:
        reopened.close()


def test_scope_change_waits_for_quality_and_keeps_new_count_unpublished(service):
    publish_initial_report(service)
    add_corrected_a_count(service)
    service.publish_report(
        request_id="REQ-TEST-V2",
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        device_codes=["A", "B"],
        effective_at=EFFECTIVE_AT,
    )

    service.record_meter_count(
        count_id=NEW_SCOPE_A_COUNT,
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        group_code="A",
        device_code="A-1001",
        account_no="ACC-A-NEW-001",
        scope_code="SCOPE-A-NEW",
        usage="130.00",
        issued_at="2026-12-12T10:20:00Z",
        correction_of_count_id=NEW_A_COUNT,
        attribution_revision=3,
    )

    plan = service.build_plan(
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        device_codes=["A", "B"],
        effective_at=EFFECTIVE_AT,
    )
    assert plan["status"] == "blocked"
    assert any(blocker["code"] == "quality_scope_not_covered:A" for blocker in plan["blockers"])
    assert plan["devices"][0]["required_scope"] == "SCOPE-A-NEW"

    with pytest.raises(ReportDependencyNotReady):
        service.publish_report(
            request_id="REQ-TEST-V3-WAIT",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )

    latest = service.get_report(REPORT_KEY)
    assert latest is not None
    assert latest["version"] == 2
    scope_count = service.get_meter_count(NEW_SCOPE_A_COUNT)
    assert scope_count is not None
    assert scope_count["publication"]["state"] == "unpublished"
    assert [report["version"] for report in service.list_reports(REPORT_KEY)] == [1, 2]

    service.record_quality_conclusion(
        quality_id=QC_A_NEW_SCOPE,
        group_code="A",
        device_code="A-1001",
        scope_code="SCOPE-A-NEW",
        covered_scopes=["SCOPE-A-NEW"],
        conclusion="pass",
        source_document_no="QA-A-2026-12-003",
        inspected_at="2026-12-12T10:30:00Z",
        valid_from="2026-12-12T00:00:00Z",
        version=2,
    )
    v3 = service.publish_report(
        request_id="REQ-TEST-V3-SCOPE",
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        device_codes=["A", "B"],
        effective_at=EFFECTIVE_AT,
    )
    assert v3["version"] == 3
    a_meter = entry_by_key(v3, "meter:A")
    a_quality = entry_by_key(v3, "quality:A")
    assert a_meter is not None
    assert a_quality is not None
    assert a_meter["payload"]["count_id"] == NEW_SCOPE_A_COUNT
    assert a_quality["payload"]["quality_id"] == QC_A_NEW_SCOPE
    assert service.get_meter_count(NEW_SCOPE_A_COUNT)["publication"]["state"] == "published"


def test_blocked_dependencies_never_create_visible_half_edition(service):
    seed_initial_world(service)
    service.publish_report(
        request_id="REQ-TEST-ONLY-V1",
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        device_codes=["A", "B"],
        effective_at=EFFECTIVE_AT,
    )

    service.record_meter_count(
        count_id="CNT-A-MISSING-QC-SCOPE",
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        group_code="A",
        device_code="A-1001",
        scope_code="SCOPE-A-CHANGED",
        usage="999",
        issued_at="2026-12-12T10:40:00Z",
    )

    with pytest.raises(ReportDependencyNotReady):
        service.publish_report(
            request_id="REQ-TEST-HALF",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )

    rows = service._conn.execute(
        "SELECT version, status FROM report_version WHERE report_key = ? ORDER BY version",
        (REPORT_KEY,),
    ).fetchall()
    assert [(row["version"], row["status"]) for row in rows] == [(1, "published")]
    assert service.get_report(REPORT_KEY, 2) is None


def test_cli_demo_and_read_commands(tmp_path, capsys):
    db_path = tmp_path / "cli-demo.sqlite3"
    exit_code = cli_main(["demo", "--db", str(db_path)])
    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["ok"] is True
    assert all(check["passed"] for check in result["checks"])

    exit_code = cli_main(
        ["report", "--db", str(db_path), "--report-key", REPORT_KEY, "--version", "2"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["report"]["version"] == 2

    exit_code = cli_main(["meter", "--db", str(db_path), "--count-id", NEW_A_COUNT])
    captured = capsys.readouterr()
    assert exit_code == 0
    meter_payload = json.loads(captured.out)
    assert meter_payload["meter_count"]["publication"]["state"] == "published"
