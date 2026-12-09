"""Scripted canonical narrative run used by the CLI ``demo`` command and by the
independent verification walkthrough.

Sequence (the order matters, mirroring the brief):

1. ALPHA/BETA/GAMMA signed full weekly v1 reports establish the baseline
   (ALPHA Monday A/B/D and Tuesday C/E; BETA R3 Tuesday accounts; GAMMA);
2. BETA's region-R3 blank first-page supplement is rejected for lack of
   complete coverage proof and cannot cancel BETA R3 accounts;
3. ALPHA's signed complete Monday-only v2 upload is first interrupted before
   commit: the external Monday view still shows the complete old v1 (A and old
   B), and Tuesday's C is untouched;
4. the same Monday v2 is re-processed cleanly: A is cancelled, B corrected,
   N added, and Tuesday C remains queryable on the original Tuesday edition;
5. the identical v2 batch is uploaded again: duplicate, no new edition/tx;
6. GAMMA's signed detail update merges the G-01 correction only.

The runner writes the outgoing documents, reconciliation audit and a
``demo-evidence.json`` with machine-checkable facts.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .engine import BatchOutcome, Pipeline, RunReport, utc_now_iso
from .fixtures import MON, TUE, build_canonical_workspace
from .model import jsonable
from .reconcile import build_reconciliation
from .report import write_run_artifacts
from .store import SimulatedInterruption, atomic_write_json

INTENDED_ORDER = [
    "ALPHA_weekly_20261207_v1.xls",
    "BETA_weekly_20261207_v1.xls",
    "GAMMA_weekly_20261207_v1.xls",
    "BETA_R3_supplement_blank_first_page.xls",
    "ALPHA_mon_20261207_v2_signed.xls",
    "GAMMA_tue_detail_20261208_v2.xls",
]


def write_order_manifest(inbox: Path) -> Path:
    manifest = inbox / "order.txt"
    manifest.write_text(
        "# Processing order for the canonical scenario; one file name per line.\n"
        + "\n".join(INTENDED_ORDER)
        + "\n",
        encoding="utf-8",
    )
    return manifest


def _view_ids(view: dict[str, Any] | None) -> list[str]:
    if not view:
        return []
    return sorted(record["record_id"] for record in view.get("records", []))


def _view_field(view: dict[str, Any] | None, record_id: str, field: str) -> str | None:
    if not view:
        return None
    for record in view.get("records", []):
        if record["record_id"] == record_id:
            return record.get("fields", {}).get(field)
    return None


def _outcome_scope_map(outcome: BatchOutcome) -> dict[tuple[str, str], Any]:
    return {(scope.supplier, scope.service_day): scope for scope in outcome.scopes}


def run_scripted_demo(workdir: str | Path) -> dict[str, Any]:
    workdir = Path(workdir).resolve()
    # The narrative is a fixed state machine; reset derived state so the demo
    # is safely re-runnable against the same workspace.
    shutil.rmtree(workdir / "state", ignore_errors=True)
    shutil.rmtree(workdir / "out", ignore_errors=True)
    scenario = build_canonical_workspace(workdir)
    write_order_manifest(scenario.inbox)
    state_dir = workdir / "state"
    out_dir = workdir / "out"

    evidence: dict[str, Any] = {"workdir": str(workdir), "steps": [], "checks": []}
    outcomes: list[BatchOutcome] = []
    started = utc_now_iso()

    def record_step(name: str, outcome: BatchOutcome | None = None, **facts: Any) -> None:
        step: dict[str, Any] = {"step": name}
        if outcome is not None:
            step["file"] = outcome.file_name
            step["status"] = outcome.status
        step.update(jsonable(facts))
        evidence["steps"].append(step)

    def check(check_id: str, passed: bool, detail: str, **observed: Any) -> None:
        evidence["checks"].append(
            {"id": check_id, "passed": bool(passed), "detail": detail,
             "observed": jsonable(observed)}
        )

    with Pipeline(state_dir) as pipeline:
        alpha_w1 = pipeline.process_file(scenario.alpha_w1)
        outcomes.append(alpha_w1)
        record_step("alpha_weekly_v1_accepted", alpha_w1,
                    scopes=[f"{s.supplier}/{s.service_day}#{s.seq}" for s in alpha_w1.scopes])

        beta_w1 = pipeline.process_file(scenario.beta_w1)
        outcomes.append(beta_w1)
        record_step("beta_weekly_v1_accepted", beta_w1)

        gamma_w1 = pipeline.process_file(scenario.gamma_w1)
        outcomes.append(gamma_w1)
        record_step("gamma_weekly_v1_accepted", gamma_w1)

        alpha_mon_before = pipeline.store.published_view("ALPHA", MON)
        alpha_tue_before = pipeline.store.published_view("ALPHA", TUE)
        beta_tue_before = pipeline.store.published_view("BETA", TUE)
        check("baseline_alpha_monday", _view_ids(alpha_mon_before) == ["ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004"],
              "基线周一含 A/B/D", ids=_view_ids(alpha_mon_before))
        check("baseline_alpha_tuesday_CE", _view_ids(alpha_tue_before) == ["ALPHA-C-003", "ALPHA-E-005"],
              "基线周二含 C/E", ids=_view_ids(alpha_tue_before))
        check("baseline_beta_r3", set(_view_ids(beta_tue_before)) == {"BETA-R3-01", "BETA-R3-02"},
              "BETA 周二 R3 账目存在", ids=_view_ids(beta_tue_before))

        blank = pipeline.process_file(scenario.beta_r3_blank)
        outcomes.append(blank)
        blank_batch_reasons = [
            code for rejection in blank.rejections if rejection.level == "batch"
            for code in rejection.reason_codes
        ]
        beta_tue_after_blank = pipeline.store.published_view("BETA", TUE)
        record_step("beta_r3_blank_rejected", blank, reasons=blank_batch_reasons)
        check("blank_supplement_rejected", blank.status == "rejected"
              and "blank_first_page" in blank_batch_reasons
              and "missing_signature" in blank_batch_reasons,
              "空白第一页补送被拒绝且原因含 blank_first_page/missing_signature",
              reasons=blank_batch_reasons)
        check("blank_did_not_cancel_beta_r3",
              set(_view_ids(beta_tue_after_blank)) == {"BETA-R3-01", "BETA-R3-02"},
              "空表未撤账：BETA R3 两条记录仍在", ids=_view_ids(beta_tue_after_blank),
              edition=beta_tue_after_blank.get("current_edition_uid"))

        crash_error: str | None = None
        try:
            pipeline.process_file(scenario.alpha_mon_v2, fault="before_commit")
        except SimulatedInterruption as exc:
            crash_error = str(exc)
        alpha_mon_crashed = pipeline.store.published_view("ALPHA", MON)
        alpha_tue_crashed = pipeline.store.published_view("ALPHA", TUE)
        record_step("alpha_v2_interrupted", crash=crash_error,
                    monday_view_after_crash=_view_ids(alpha_mon_crashed),
                    tuesday_view_after_crash=_view_ids(alpha_tue_crashed))
        check("interruption_keeps_old_monday_version", crash_error is not None
              and _view_ids(alpha_mon_crashed) == ["ALPHA-A-001", "ALPHA-B-002", "ALPHA-D-004"]
              and _view_field(alpha_mon_crashed, "ALPHA-B-002", "amount") == "1000",
              "中断回滚后对外仍是完整旧版周一（A 在、B 旧值 1000）",
              ids=_view_ids(alpha_mon_crashed), b_amount=_view_field(alpha_mon_crashed, "ALPHA-B-002", "amount"))
        check("interruption_keeps_tuesday_C",
              _view_ids(alpha_tue_crashed) == ["ALPHA-C-003", "ALPHA-E-005"],
              "中断不影响周二 C", ids=_view_ids(alpha_tue_crashed))

        alpha_v2 = pipeline.process_file(scenario.alpha_mon_v2)
        outcomes.append(alpha_v2)
        alpha_mon_after = pipeline.store.published_view("ALPHA", MON)
        alpha_tue_after = pipeline.store.published_view("ALPHA", TUE)
        mon_scope = _outcome_scope_map(alpha_v2).get(("ALPHA", MON))
        tue_scope_in_v2 = _outcome_scope_map(alpha_v2).get(("ALPHA", TUE))
        add_ids = [item.record_id for item in mon_scope.additions] if mon_scope else []
        corr_ids = [(item.record_id, item.changed_fields, item.before, item.after)
                    for item in mon_scope.corrections] if mon_scope else []
        cancel_ids = [item.record_id for item in mon_scope.cancellations] if mon_scope else []
        record_step("alpha_monday_v2_committed", alpha_v2,
                    additions=add_ids, corrections=corr_ids, cancellations=cancel_ids,
                    monday_ids=_view_ids(alpha_mon_after), tuesday_ids=_view_ids(alpha_tue_after))
        check("monday_v2_A_cancelled", cancel_ids == ["ALPHA-A-001"],
              "签明完整周一新件中 A 消失（撤销范围）", cancellations=cancel_ids)
        check("monday_v2_B_corrected",
              any(record_id == "ALPHA-B-002" and "amount" in changed and "quantity" in changed
                  for record_id, changed, _, _ in corr_ids)
              and _view_field(alpha_mon_after, "ALPHA-B-002", "amount") == "1200"
              and _view_field(alpha_mon_after, "ALPHA-B-002", "quantity") == "12",
              "B 改值：数量 10→12、金额 1000→1200", corrections=corr_ids,
              b_amount=_view_field(alpha_mon_after, "ALPHA-B-002", "amount"))
        check("monday_v2_N_added", add_ids == ["ALPHA-N-009"]
              and "ALPHA-N-009" in _view_ids(alpha_mon_after),
              "周一新件真实新增 N", additions=add_ids)
        check("monday_v2_D_unchanged", "ALPHA-D-004" in _view_ids(alpha_mon_after)
              and _view_field(alpha_mon_after, "ALPHA-D-004", "amount") == "300",
              "未变更记录 D 保持", )
        check("tuesday_C_still_queryable_after_monday_v2",
              _view_ids(alpha_tue_after) == ["ALPHA-C-003", "ALPHA-E-005"]
              and _view_field(alpha_tue_after, "ALPHA-C-003", "amount") == "700"
              and alpha_tue_after.get("edition_label") == "v1"
              and alpha_tue_after.get("seq") == 1,
              "周一新版只覆盖周一；原周二 C 仍在原 v1 版次可查",
              ids=_view_ids(alpha_tue_after),
              edition=alpha_tue_after.get("current_edition_uid"),
              edition_label=alpha_tue_after.get("edition_label"), seq=alpha_tue_after.get("seq"),
              v2_tuesday_scope_absent=tue_scope_in_v2 is None)
        check("monday_edition_bumped_to_v2_seq2",
              alpha_mon_after.get("edition_label") == "v2" and alpha_mon_after.get("seq") == 2,
              "周一版次推进到 v2/seq2",
              edition=alpha_mon_after.get("current_edition_uid"), seq=alpha_mon_after.get("seq"))

        batches_before_dup = pipeline.store.list_batches()
        duplicate = pipeline.process_file(scenario.alpha_mon_v2)
        outcomes.append(duplicate)
        batches_after_dup = pipeline.store.list_batches()
        alpha_mon_editions = pipeline.store.conn.execute(
            "SELECT edition_uid, seq, edition_label FROM editions WHERE supplier='ALPHA' AND service_day=?",
            (MON,),
        ).fetchall()
        record_step("alpha_v2_duplicate_upload", duplicate,
                    status=duplicate.status, original_status=duplicate.original_status,
                    batch_rows_before=len(batches_before_dup),
                    batch_rows_after=len(batches_after_dup),
                    alpha_monday_editions=[dict(row) for row in alpha_mon_editions])
        check("duplicate_is_noop", duplicate.status == "duplicate"
              and duplicate.original_status == "accepted",
              "同一批字节重复上传识别为重复", status=duplicate.status)
        check("duplicate_no_new_edition_or_batch",
              len(batches_after_dup) == len(batches_before_dup) == 5
              and len(alpha_mon_editions) == 2
              and [row["edition_label"] for row in alpha_mon_editions] == ["v1", "v2"],
              "重复上传不增加批次数（重复前后均为 5 个已处理指纹）或周一版次（仍 v1/v2 两条）",
              batch_rows_before=len(batches_before_dup), batch_rows_after=len(batches_after_dup),
              editions=[dict(row) for row in alpha_mon_editions])

        gamma_detail = pipeline.process_file(scenario.gamma_detail)
        outcomes.append(gamma_detail)
        gamma_tue_after = pipeline.store.published_view("GAMMA", TUE)
        gamma_mon_after = pipeline.store.published_view("GAMMA", MON)
        gamma_scope = _outcome_scope_map(gamma_detail).get(("GAMMA", TUE))
        gamma_corr = [(item.record_id, item.changed_fields) for item in gamma_scope.corrections] if gamma_scope else []
        record_step("gamma_tue_detail_applied", gamma_detail, corrections=gamma_corr,
                    tuesday_ids=_view_ids(gamma_tue_after))
        gamma_g01_fields = dict(gamma_scope.corrections[0].after) if gamma_scope and gamma_scope.corrections else {}
        check("gamma_detail_merges_correction",
              gamma_detail.status == "accepted" and gamma_scope is not None and gamma_scope.mode == "detail"
              and any(record_id == "GAMMA-G-01" and {"quantity", "amount"} <= set(changed)
                      for record_id, changed in gamma_corr)
              and gamma_g01_fields.get("amount") == "900"
              and gamma_g01_fields.get("quantity") == "9"
              and _view_field(gamma_tue_after, "GAMMA-G-01", "amount") == "900"
              and _view_field(gamma_tue_after, "GAMMA-G-01", "quantity") == "9"
              and "GAMMA-G-02" in _view_ids(gamma_tue_after)
              and _view_field(gamma_tue_after, "GAMMA-G-02", "amount") == "50"
              and "GAMMA-M-01" in _view_ids(gamma_mon_after)
              and _view_field(gamma_mon_after, "GAMMA-M-01", "amount") == "400",
              "更新明细只更正 G-01（数量 8→9、金额 800→900，含备注/操作留痕），不整日替换；"
              "G-02 与周一 M-01 不受影响",
              corrections=gamma_corr, tuesday_ids=_view_ids(gamma_tue_after),
              monday_ids=_view_ids(gamma_mon_after))
        check("all_six_unique_batches_recorded",
              len(pipeline.store.list_batches()) == 6,
              "六个不同文件指纹各一条批次记录（重复上传与中断均未多出批次）",
              batch_rows=len(pipeline.store.list_batches()))

        # Tail-total look-alikes were excluded and reported as row rejections.
        lookalike_rejections = [
            rejection for outcome in outcomes if outcome.status == "accepted"
            for rejection in outcome.rejections
            if "tail_total_lookalike_string" in rejection.reason_codes
        ]
        unique_lookalike_cells = {(r.target, r.evidence.get("cell_value")) for r in lookalike_rejections}
        check("tail_total_lookalikes_excluded",
              len(unique_lookalike_cells) == 4
              and all("TXN-" in cell_value for _, cell_value in unique_lookalike_cells),
              "4 个尾部总计中的疑似交易号字符串全部定位并排除，未成为实收记录",
              cells=sorted(cell for _, cell in unique_lookalike_cells),
              coords=sorted(coord for coord, _ in unique_lookalike_cells))
        phantom_ids = [
            record["record_id"]
            for scope_view in pipeline._published_snapshot()
            for record in scope_view.get("records", [])
            if str(record["record_id"]).startswith("TXN-")
        ]
        check("no_txn_like_string_in_ledger", phantom_ids == [],
              "账册中不存在任何尾部总计疑似交易号记录", phantom=phantom_ids)

        run = RunReport(
            run_id="canonical-demo", started_at=started, finished_at=utc_now_iso(),
            state_dir=str(state_dir), inbox=str(scenario.inbox), outcomes=outcomes,
            published=pipeline._published_snapshot(),
        )
        reconciliation = build_reconciliation(pipeline)
        artifacts = write_run_artifacts(run, reconciliation, out_dir)
        evidence["summary"] = run.summary()
        evidence["reconciliation_all_checks_passed"] = reconciliation["all_checks_passed"]
        evidence["artifacts"] = {name: str(path) for name, path in artifacts.items()}
        evidence["all_checks_passed"] = all(check["passed"] for check in evidence["checks"])

        atomic_write_json(workdir / "demo-evidence.json", evidence)
        return evidence
