from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .service import DailyReportService, ReportDependencyNotReady

REPORT_KEY = "DAILY-2026-12-12"
REPORT_DATE = "2026-12-12"
EFFECTIVE_AT = "2026-12-12T10:00:00Z"
DEMO_CLOCK = "2026-12-12T11:00:00Z"

OLD_A_COUNT = "CNT-A-OLD-001"
NEW_A_COUNT = "CNT-A-NEW-002"
NEW_SCOPE_A_COUNT = "CNT-A-SCOPE-NEW-003"
B_COUNT = "CNT-B-001"
QC_A_BASE = "QC-A-001"
QC_A_NEW_SCOPE = "QC-A-002"
QC_B = "QC-B-001"


def entry_by_key(report: dict[str, Any], entry_key: str) -> dict[str, Any] | None:
    return next(
        (entry for entry in report["entries"] if entry["entry_key"] == entry_key),
        None,
    )


def seed_dictionary(service: DailyReportService) -> None:
    entries = [
        ("report:title", "2026-12-12 值班日报", 1),
        ("device:A", "A 线电表", 1),
        ("device:B", "B 线电表", 1),
        ("quality:pass", "质检合格", 1),
        ("unit:kwh", "千瓦时", 1),
    ]
    for dict_key, label, version in entries:
        service.upsert_dictionary_entry(dict_key, label, version=version)


def seed_initial_world(service: DailyReportService) -> None:
    seed_dictionary(service)

    service.record_meter_count(
        count_id=OLD_A_COUNT,
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        group_code="A",
        device_code="A-1001-old",
        device_name="A 线主电表（旧归属）",
        account_no="ACC-A-OLD-002",
        scope_code="SCOPE-A-BASE",
        reading="1000.00",
        usage="100.00",
        source_document_no="METER-A-OLD-20261212",
        issued_at="2026-12-12T07:30:00Z",
        attribution_revision=1,
    )
    service.record_meter_count(
        count_id=B_COUNT,
        report_key=REPORT_KEY,
        report_date=REPORT_DATE,
        group_code="B",
        device_code="B-2001",
        device_name="B 线冷却泵电表",
        account_no="ACC-B-003",
        scope_code="SCOPE-B-BASE",
        reading="2400.00",
        usage="80.25",
        source_document_no="METER-B-20261212",
        issued_at="2026-12-12T07:35:00Z",
        attribution_revision=1,
    )

    service.record_quality_conclusion(
        quality_id=QC_A_BASE,
        group_code="A",
        device_code="A-1001",
        scope_code="SCOPE-A-BASE",
        covered_scopes=["SCOPE-A-BASE"],
        conclusion="pass",
        source_document_no="QA-A-2026-12-001",
        inspected_at="2026-12-11T16:00:00Z",
        valid_from="2026-01-01T00:00:00Z",
        version=1,
    )
    service.record_quality_conclusion(
        quality_id=QC_B,
        group_code="B",
        device_code="B-2001",
        scope_code="SCOPE-B-BASE",
        covered_scopes=["SCOPE-B-BASE"],
        conclusion="pass",
        source_document_no="QA-B-2026-12-002",
        inspected_at="2026-12-11T16:20:00Z",
        valid_from="2026-01-01T00:00:00Z",
        version=1,
    )


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: Any) -> None:
    checks.append({"name": name, "passed": bool(passed), "detail": detail})


def run_demo(db_path: str | os.PathLike[str] = ":memory:", *, reset: bool = True) -> dict[str, Any]:
    path = str(db_path)
    if reset and path != ":memory:" and Path(path).exists():
        Path(path).unlink()

    checks: list[dict[str, Any]] = []
    stages: dict[str, Any] = {}

    service = DailyReportService(path, clock=lambda: DEMO_CLOCK)
    try:
        seed_initial_world(service)
        v1 = service.publish_report(
            request_id="REQ-DEMO-V1-INITIAL",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
            duty_officer="值班员-周",
        )
        stages["01-v1-published"] = {
            "version": v1["version"],
            "request_id": v1["request_id"],
            "already_applied": v1["already_applied"],
        }
        old_a_entry = entry_by_key(v1, "meter:A")
        assert old_a_entry is not None
        _check(
            checks,
            "v1 preserves original A attribution and usage",
            old_a_entry["payload"]["attribution"]["device_code"] == "A-1001-old"
            and old_a_entry["payload"]["usage"]["value"] == "100.00",
            old_a_entry["payload"],
        )
    finally:
        service.close()

    reopened = DailyReportService(path, clock=lambda: DEMO_CLOCK)
    try:
        reopened.record_meter_count(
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
        new_count_state = reopened.get_meter_count(NEW_A_COUNT)
        assert new_count_state is not None
        stages["02-new-a-count-queryable-unpublished"] = {
            "count_id": NEW_A_COUNT,
            "publication": new_count_state["publication"],
        }
        _check(
            checks,
            "new A count is queryable but unpublished before parent edition",
            new_count_state["publication"]["state"] == "unpublished",
            new_count_state["publication"],
        )

        latest_before_v2 = reopened.get_report(REPORT_KEY)
        assert latest_before_v2 is not None
        latest_a_before = entry_by_key(latest_before_v2, "meter:A")
        assert latest_a_before is not None
        _check(
            checks,
            "official reader still shows old v1 before reopening publication",
            latest_before_v2["version"] == 1
            and latest_a_before["payload"]["usage"]["value"] == "100.00"
            and latest_a_before["payload"]["attribution"]["device_code"] == "A-1001-old",
            {"version": latest_before_v2["version"], "a_entry": latest_a_before["payload"]},
        )

        preflight_v2 = reopened.build_plan(
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        stages["03-preflight-v2"] = preflight_v2
        _check(
            checks,
            "v2 plan selects corrected A count and covered B quality",
            preflight_v2["ok"]
            and preflight_v2["devices"][0]["meter_count_id"] == NEW_A_COUNT
            and preflight_v2["devices"][1]["quality_id"] == QC_B,
            preflight_v2["devices"],
        )

        v2 = reopened.publish_report(
            request_id="REQ-DEMO-V2-A-CORRECTION",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
            duty_officer="值班员-周",
        )
        stages["04-v2-published"] = {
            "version": v2["version"],
            "request_id": v2["request_id"],
            "already_applied": v2["already_applied"],
            "calculations": v2["summary"]["calculations"],
        }
        new_a_entry = entry_by_key(v2, "meter:A")
        b_quality_entry = entry_by_key(v2, "quality:B")
        b_device_entry = entry_by_key(v2, "device_report:B")
        dictionary_a_entry = entry_by_key(v2, "dictionary:device:A")
        dictionary_quality_pass = entry_by_key(v2, "dictionary:quality:pass")
        assert new_a_entry is not None and b_quality_entry is not None
        assert b_device_entry is not None and dictionary_a_entry is not None
        assert dictionary_quality_pass is not None

        _check(
            checks,
            "v2 uses corrected A count and usage",
            v2["version"] == 2
            and new_a_entry["payload"]["count_id"] == NEW_A_COUNT
            and new_a_entry["payload"]["attribution"]["device_code"] == "A-1001"
            and new_a_entry["payload"]["usage"]["value"] == "126.75",
            new_a_entry["payload"],
        )
        _check(
            checks,
            "v2 keeps B original quality conclusion and adoption basis",
            b_quality_entry["payload"]["quality_id"] == QC_B
            and b_quality_entry["payload"]["conclusion"] == "pass"
            and b_quality_entry["basis"]["sources"][0]["source_id"] == QC_B
            and b_quality_entry["basis"]["reused_calculation"] is True,
            b_quality_entry["basis"],
        )
        _check(
            checks,
            "common dictionary adoption is recorded in v2 entries",
            dictionary_a_entry["basis"]["sources"][0]["source_id"] == "zh-CN:device:A"
            and dictionary_quality_pass["basis"]["reused_calculation"] is True
            and b_device_entry["basis"]["sources"][2]["source_id"] == "zh-CN:device:B",
            {
                "dictionary_a": dictionary_a_entry["basis"],
                "dictionary_quality": dictionary_quality_pass["basis"],
                "b_device_basis": b_device_entry["basis"],
            },
        )

        v2_replay = reopened.publish_report(
            request_id="REQ-DEMO-V2-A-CORRECTION",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        reports_after_replay = reopened.list_reports(REPORT_KEY)
        stages["05-v2-replay"] = {
            "already_applied": v2_replay["already_applied"],
            "replayed": v2_replay.get("replayed"),
            "published_versions": [report["version"] for report in reports_after_replay],
        }
        _check(
            checks,
            "same publish request replays without a second edition",
            v2_replay["already_applied"] is True
            and [report["version"] for report in reports_after_replay] == [1, 2],
            stages["05-v2-replay"],
        )

        calculation_counts = reopened.calculation_counts()
        b_quality_calcs = [
            group
            for group in calculation_counts["groups"]
            if group["kind"] == "quality_assessment" and QC_B in group["subject_key"]
        ]
        dictionary_calcs = [
            group for group in calculation_counts["groups"] if group["kind"] == "dictionary_compile"
        ]
        stages["06-calculation-counts-after-a-only"] = calculation_counts
        _check(
            checks,
            "B quality and common dictionary actual calculations do not increase",
            sum(group["count"] for group in b_quality_calcs) == 1
            and sum(group["count"] for group in dictionary_calcs) == 1
            and calculation_counts["total_actual_calculations"] == 3,
            {
                "b_quality": b_quality_calcs,
                "dictionary": dictionary_calcs,
                "total": calculation_counts["total_actual_calculations"],
            },
        )

        old_v1_after_v2 = reopened.get_report(REPORT_KEY, 1)
        old_a_after = entry_by_key(old_v1_after_v2 or {}, "meter:A")
        _check(
            checks,
            "old v1 remains readable with original attribution and usage",
            old_v1_after_v2 is not None
            and old_a_after is not None
            and old_a_after["payload"]["attribution"]["device_code"] == "A-1001-old"
            and old_a_after["payload"]["usage"]["value"] == "100.00",
            old_a_after["payload"] if old_a_after else None,
        )

        reopened.record_meter_count(
            count_id=NEW_SCOPE_A_COUNT,
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            group_code="A",
            device_code="A-1001",
            device_name="A 线主电表（新质检范围）",
            account_no="ACC-A-NEW-001",
            scope_code="SCOPE-A-NEW",
            reading="2180.00",
            usage="130.00",
            source_document_no="METER-A-SCOPE-NEW-20261212",
            issued_at="2026-12-12T10:20:00Z",
            correction_of_count_id=NEW_A_COUNT,
            attribution_revision=3,
        )
        blocked_plan = reopened.build_plan(
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        blocked_error: ReportDependencyNotReady | None = None
        try:
            reopened.publish_report(
                request_id="REQ-DEMO-V3-A-SCOPE-WAIT",
                report_key=REPORT_KEY,
                report_date=REPORT_DATE,
                device_codes=["A", "B"],
                effective_at=EFFECTIVE_AT,
            )
        except ReportDependencyNotReady as exc:
            blocked_error = exc
        latest_after_block = reopened.get_report(REPORT_KEY)
        scope_count_state = reopened.get_meter_count(NEW_SCOPE_A_COUNT)
        stages["07-scope-blocked"] = {
            "plan": blocked_plan,
            "error": blocked_error.plan if blocked_error is not None else None,
            "latest_version": latest_after_block["version"] if latest_after_block else None,
            "new_scope_count_publication": scope_count_state["publication"]
            if scope_count_state
            else None,
        }
        _check(
            checks,
            "formal edition waits when old quality does not cover new A scope",
            blocked_error is not None
            and blocked_plan["status"] == "blocked"
            and any(
                blocker["code"] == "quality_scope_not_covered:A"
                for blocker in blocked_plan["blockers"]
            )
            and latest_after_block is not None
            and latest_after_block["version"] == 2
            and scope_count_state is not None
            and scope_count_state["publication"]["state"] == "unpublished",
            stages["07-scope-blocked"],
        )

        reopened.record_quality_conclusion(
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
        v3 = reopened.publish_report(
            request_id="REQ-DEMO-V3-A-SCOPE-COVERED",
            report_key=REPORT_KEY,
            report_date=REPORT_DATE,
            device_codes=["A", "B"],
            effective_at=EFFECTIVE_AT,
        )
        v3_a_entry = entry_by_key(v3, "meter:A")
        v3_q_entry = entry_by_key(v3, "quality:A")
        final_versions = [report["version"] for report in reopened.list_reports(REPORT_KEY)]
        stages["08-v3-after-scope-quality"] = {
            "version": v3["version"],
            "a_count": v3_a_entry["payload"]["count_id"] if v3_a_entry else None,
            "a_quality": v3_q_entry["payload"]["quality_id"] if v3_q_entry else None,
            "published_versions": final_versions,
        }
        _check(
            checks,
            "new scope edition publishes only after covering quality arrives",
            v3["version"] == 3
            and v3_a_entry is not None
            and v3_a_entry["payload"]["count_id"] == NEW_SCOPE_A_COUNT
            and v3_q_entry is not None
            and v3_q_entry["payload"]["quality_id"] == QC_A_NEW_SCOPE
            and final_versions == [1, 2, 3],
            stages["08-v3-after-scope-quality"],
        )

        b_calcs_final = [
            group
            for group in reopened.calculation_counts()["groups"]
            if group["kind"] == "quality_assessment" and QC_B in group["subject_key"]
        ]
        dict_calcs_final = [
            group
            for group in reopened.calculation_counts()["groups"]
            if group["kind"] == "dictionary_compile"
        ]
        _check(
            checks,
            "later A scope change still does not recalculate B or dictionary",
            sum(group["count"] for group in b_calcs_final) == 1
            and sum(group["count"] for group in dict_calcs_final) == 1,
            {"b_quality": b_calcs_final, "dictionary": dict_calcs_final},
        )
    finally:
        reopened.close()

    return {
        "schema": "daily-report-merge-demo/v1",
        "ok": all(check["passed"] for check in checks),
        "checks": checks,
        "stages": stages,
    }
