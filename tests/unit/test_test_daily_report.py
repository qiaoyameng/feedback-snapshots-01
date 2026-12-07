"""测试日报汇报过程接入 python-gitlab 既有报告接口的验收测试。

覆盖：
* 内置四阶段场景（job 11/12/21 + 制品索引 + 两份摘要 + 无归属明细）全检查点；
* :func:`test_daily_report.gitlab_source.fetch_pipeline_reports` 能通过
  python-gitlab 读取同一 pipeline 的 ``test_report_summary`` 与 ``test_report``。
"""

from __future__ import annotations

import responses

from test_daily_report.gitlab_source import fetch_pipeline_reports
from test_daily_report.scenario import run_scenario


def test_daily_report_scenario_timeline() -> None:
    result = run_scenario()
    failed = [check for check in result.checks if not check.ok]
    assert result.ok, "\n".join(check.line() for check in failed)
    assert len(result.stages) == 5


def test_platform_outcomes_at_each_narrative_stage() -> None:
    stages = run_scenario().stages
    t0, t1, t2, t3, t4 = stages

    assert t0.report.platforms["linux"].adopted_job_ids == [11]
    assert t0.report.platforms["linux"].state == "failed"
    assert t0.report.platforms["windows"].adopted_job_ids == [21]

    assert t1.report.platforms["linux"].state == "pending"
    assert t1.report.platforms["linux"].adopted_job_ids == []
    assert t1.report.dispositions[11] == "superseded_history"

    assert t2.report.platforms["linux"].adopted_job_ids == [12]
    assert t2.report.platforms["linux"].state == "passed"
    assert t2.report.platforms["windows"].state == "passed"

    assert t3.report.platforms["linux"].adopted_job_ids == [12]
    assert t3.report.platforms["windows"].adopted_job_ids == [21]
    assert t3.report.reconciliation is not None
    assert t3.report.reconciliation.aligned

    assert len(t4.report.pending) == 1
    assert t4.report.pending[0].case_name == "linux-check-lint"
    assert t4.report.platforms["linux"].counts.total == 4


@responses.activate
def test_fetch_pipeline_reports_uses_existing_gitlab_endpoints() -> None:
    import gitlab

    responses.add(
        responses.GET,
        "http://localhost/api/v4/projects/1",
        json={"id": 1, "path_with_namespace": "group/project"},
        status=200,
    )
    responses.add(
        responses.GET,
        "http://localhost/api/v4/projects/1/pipelines/1001",
        json={"id": 1001, "project_id": 1, "status": "success"},
        status=200,
    )
    responses.add(
        responses.GET,
        "http://localhost/api/v4/projects/1/pipelines/1001/test_report_summary",
        json={
            "total": {"count": 2, "success": 2, "failed": 0, "skipped": 0, "error": 0},
            "test_suites": [
                {
                    "name": "linux-build-check",
                    "build_ids": [12],
                    "failed_count": 0,
                    "error_count": 0,
                }
            ],
        },
        status=200,
    )
    responses.add(
        responses.GET,
        "http://localhost/api/v4/projects/1/pipelines/1001/test_report",
        json={
            "total_count": 2,
            "success_count": 2,
            "failed_count": 0,
            "test_suites": [
                {
                    "name": "check",
                    "test_cases": [
                        {
                            "status": "success",
                            "name": "linux-check-lint",
                            "classname": "linux.check.Lint",
                        },
                        {
                            "status": "success",
                            "name": "linux-check-unit",
                            "classname": "linux.check.Unit",
                        },
                    ],
                }
            ],
        },
        status=200,
    )

    client = gitlab.Gitlab("http://localhost", private_token="token", api_version="4")
    reports = fetch_pipeline_reports(client, project_id=1, pipeline_id=1001)

    assert reports["summary"]["total"]["count"] == 2
    assert reports["summary"]["test_suites"][0]["build_ids"] == [12]
    assert reports["detail"]["test_suites"][0]["name"] == "check"
    assert (
        reports["detail"]["test_suites"][0]["test_cases"][0]["name"]
        == "linux-check-lint"
    )
    assert reports["pipeline"]["id"] == 1001
