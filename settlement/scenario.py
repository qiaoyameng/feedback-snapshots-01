"""GSB1109-PERSONAL-63136 端到端叙述演练（可直接运行的验收脚本）。

运行：

    .venv/bin/python -m settlement
    .venv/bin/python -m settlement --state-dir /tmp/gsb63136

它按题面时间线驱动 ``SettlementService``，对每一条不变量做检查并打印
中文流水；任何检查失败都会以非零状态退出。pytest 中的
``test_canonical_narrative_scenario`` 直接复用本演练。
"""

from __future__ import annotations

import argparse
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import demo_data as demo
from .legacy import LegacyImportError, read_legacy_text
from .service import (
    STATE_PENDING,
    STATE_PENDING_VERIFICATION,
    STATE_PUBLISHED,
    ReleaseNotReady,
    SettlementService,
)
from .store import ArtifactStore


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class ScenarioResult:
    root: Path
    checks: list[Check] = field(default_factory=list)
    service: SettlementService | None = None
    refs: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


class Recorder:
    def __init__(self, result: ScenarioResult, print_transcript: bool) -> None:
        self.result = result
        self.print_transcript = print_transcript

    def line(self, text: str = "") -> None:
        if self.print_transcript:
            print(text)

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        check = Check(name=name, ok=bool(condition), detail=detail)
        self.result.checks.append(check)
        marker = "PASS" if check.ok else "FAIL"
        self.line(f"  [{marker}] {name}" + (f" — {detail}" if detail else ""))
        return check.ok


def run_scenario(
    state_dir: str | Path | None = None,
    print_transcript: bool = True,
) -> ScenarioResult:
    root = Path(state_dir) if state_dir is not None else Path(
        tempfile.mkdtemp(prefix="gsb63136-settlement-")
    )
    root.mkdir(parents=True, exist_ok=True)
    store = ArtifactStore(root)
    service = SettlementService(store)
    result = ScenarioResult(root=root, service=service)
    rec = Recorder(result, print_transcript)
    check = rec.check
    refs = result.refs

    rec.line("=" * 72)
    rec.line("结算同版双读者演练 GSB1109-PERSONAL-63136")
    rec.line(f"状态库: {root}")
    rec.line("=" * 72)

    # ------------------------------------------------------------------
    # 阶段 0：R1 已发布，两个出口成品均可读；提前打开 R1 文本下载句柄。
    # ------------------------------------------------------------------
    rec.line("\n[阶段 1] 基线 R1 正式发布，两份成品均可读")
    run_r1 = service.submit_sheet(demo.SHEET_R1, demo.R1_RELEASE, demo.RUN_R1_SEED)
    service.publish(demo.R1_RELEASE)
    check("R1 首次运行完整", run_r1.state == "complete", run_r1.state)
    check("官方指针初始为 R1", service.official_release_id() == demo.R1_RELEASE)
    r1_text = service.text_document(demo.R1_RELEASE)
    check(
        "R1 兼容文本逐字可读",
        r1_text == demo.R1_TEXT_EXPECTED,
        repr(r1_text),
    )
    r1_machine = service.machine_records(demo.R1_RELEASE)
    check(
        "R1 机器记录经 cattrs 回读为 3 条",
        [(r.record_id, r.amount, r.note) for r in r1_machine]
        == [("M01", 10, "北仓"), ("M02", 5, "旧备注"), ("M03", 0, "复核")],
    )
    r1_handle = service.open_text_download(demo.R1_RELEASE)
    r1_prefix = r1_handle.read(20)
    refs["r1_text_artifact"] = service.get_release(
        demo.R1_RELEASE
    ).text_bundle_artifact_id
    rec.line("  已打开 R1 下载句柄并读取前 20 字节，稍后验证可读完")

    # ------------------------------------------------------------------
    # 阶段 2：R2 首次签单。机器三条合法；M02 备注含真实换行，兼容失败。
    # 正确看板：R2 仅为待发布；正式入口继续交付 R1 的机器数据与文本。
    # ------------------------------------------------------------------
    rec.line("\n[阶段 2] R2 首次签单：机器全合法，M02 兼容导出失败")
    run_r2_1 = service.submit_sheet(
        demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT
    )
    refs["run_r2_1"] = run_r2_1
    check("R2-1 运行状态为 blocked（兼容通道不完整）", run_r2_1.state == "blocked")
    machine_decisions = {d.item_id: d.machine for d in run_r2_1.decisions}
    check(
        "R2 三条机器记录全部转换成功",
        all(d.status == "converted" for d in machine_decisions.values()),
        ", ".join(f"{k}:{v.status}" for k, v in machine_decisions.items()),
    )
    m02_machine = service.machine_record(demo.R2_RELEASE, "M02", "rev-2")
    check(
        "机器端 M02 仍为 8 + 含换行备注（结构化合法）",
        (m02_machine.record_id, m02_machine.amount, m02_machine.note)
        == ("M02", 8, "北仓\n已复核"),
        repr(m02_machine.note),
    )

    rb_m01 = service.run_text_readback(demo.RUN_R2_INIT, "M01")
    rb_m03 = service.run_text_readback(demo.RUN_R2_INIT, "M03")
    rb_m02 = service.run_text_readback(demo.RUN_R2_INIT, "M02")
    check(
        "M01 正常行可独立回读且带规则版次",
        rb_m01.status == "converted"
        and rb_m01.line == demo.R2_M01_LINE
        and rb_m01.rule_version == "legacy-line-v1",
        f"{rb_m01.line} [{rb_m01.rule_version}]",
    )
    check(
        "M03 正常行可独立回读且带规则版次",
        rb_m03.status == "converted"
        and rb_m03.line == demo.R2_M03_LINE
        and rb_m03.rule_version == "legacy-line-v1",
        f"{rb_m03.line} [{rb_m03.rule_version}]",
    )
    check(
        "M02 兼容失败可独立回读，原因是备注含实际换行",
        rb_m02.status == "failed"
        and rb_m02.error_code == "newline_in_note"
        and rb_m02.rule_version == "legacy-line-v1"
        and rb_m02.source_note == "北仓\n已复核"
        and "\n" in (rb_m02.source_note or ""),
        f"{rb_m02.error_code}: {rb_m02.message}",
    )
    r2_release = service.get_release(demo.R2_RELEASE)
    check("R2 没有兼容整包成品（不产出半套文本）", r2_release.text_bundle_artifact_id is None)
    check("R2 机器整包成品可查", r2_release.machine_bundle_artifact_id is not None)

    board = service.board()
    board_r2 = board.get(demo.R2_RELEASE)
    board_r1 = board.get(demo.R1_RELEASE)
    check("看板官方版本仍是 R1", board.official_release_id == demo.R1_RELEASE)
    check(
        "看板把 R2 列为待发布而非正式发布",
        board_r2.state == STATE_PENDING and board_r2.state_label == "待发布"
        and not board_r2.is_official,
        board_r2.state_label,
    )
    check(
        "看板如实显示 R2 机器就绪/兼容未就绪",
        board_r2.machine_ready and not board_r2.text_ready,
    )
    check("R1 在看板中仍为正式发布", board_r1.state == STATE_PUBLISHED and board_r1.is_official)
    check(
        "正式文本入口仍交付 R1",
        service.text_document() == demo.R1_TEXT_EXPECTED,
    )
    check(
        "正式机器入口仍交付同一版 R1 数据",
        [r.record_id for r in service.machine_records()] == ["M01", "M02", "M03"],
    )

    try:
        read_legacy_text(demo.R2_BROKEN_NAIVE_DOCUMENT)
    except LegacyImportError as exc:
        check(
            "旧工具模拟器证明带换行材料会破坏物理行读数",
            True,
            f"旧工具拒绝: {exc}",
        )
    else:
        check("旧工具模拟器证明带换行材料会破坏物理行读数", False, "未报错")

    # ------------------------------------------------------------------
    # 阶段 3：补签只改 M02（单行 已复核）。M01/M03 同对象同规则复用，
    # 仅 M02 重新转换；R2 双通道齐备后原子发布，官方旧读口给出目标行。
    # ------------------------------------------------------------------
    rec.line("\n[阶段 3] 补签 SHEET-R2-FIX：只改 M02，其余复用，R2 正式发布")
    log_before = len(service.conversion_log)
    run_r2_2 = service.submit_sheet(
        demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX
    )
    fix_log_keys = [
        entry["key"] for entry in service.conversion_log[log_before:]
    ]
    refs["run_r2_2"] = run_r2_2
    check(
        "补签处理实际编码只触及 M02 的两个通道",
        all(key.split("|")[1] == "M02" for key in fix_log_keys)
        and len(fix_log_keys) == 2,
        ", ".join(fix_log_keys),
    )
    d_fix = {d.item_id: d for d in run_r2_2.decisions}
    r2_1_m01 = run_r2_1.decision_for("M01")
    r2_1_m03 = run_r2_1.decision_for("M03")
    check(
        "M01 机器/文本出件全部复用 RUN-R2-1",
        d_fix["M01"].machine.status == "reused"
        and d_fix["M01"].text.status == "reused"
        and d_fix["M01"].machine.artifact_id == r2_1_m01.machine.artifact_id
        and d_fix["M01"].text.artifact_id == r2_1_m01.text.artifact_id,
    )
    check(
        "M03 机器/文本出件全部复用 RUN-R2-1",
        d_fix["M03"].machine.status == "reused"
        and d_fix["M03"].text.status == "reused"
        and d_fix["M03"].machine.artifact_id == r2_1_m03.machine.artifact_id
        and d_fix["M03"].text.artifact_id == r2_1_m03.text.artifact_id,
    )
    check(
        "M02 新修订 rev-3 两通道均重新产生",
        d_fix["M02"].machine.status == "converted"
        and d_fix["M02"].text.status == "converted"
        and d_fix["M02"].text.line == demo.R2_FIXED_M02_LINE
        and d_fix["M02"].machine.artifact_id
        != run_r2_1.decision_for("M02").machine.artifact_id,
    )
    check("补签运行完整", run_r2_2.state == "complete")

    published_r2 = service.publish(demo.R2_RELEASE)
    check("R2 发布成功并切换官方指针", published_r2.state == STATE_PUBLISHED)
    check("官方指针现在为 R2", service.official_release_id() == demo.R2_RELEASE)

    official_text_r2 = service.text_document()
    check(
        "正式旧读口逐字给出 M02|8|已复核 的完整 R2 文本",
        official_text_r2 == demo.R2_TEXT_EXPECTED,
        repr(official_text_r2),
    )
    legacy_r2 = read_legacy_text(official_text_r2)
    check(
        "R2 兼容文本可被旧工具直接导回为 3 条",
        [(r.original_id, r.amount, r.note) for r in legacy_r2]
        == [("M01", 12, "北仓"), ("M02", 8, "已复核"), ("M03", 0, "复核")],
    )
    official_machine_r2 = {
        record.record_id: record for record in service.machine_records()
    }
    check(
        "同版机器读口为 原件 M02 / 整数 8 / 备注 已复核",
        (
            official_machine_r2["M02"].record_id,
            official_machine_r2["M02"].amount,
            official_machine_r2["M02"].note,
        )
        == ("M02", 8, "已复核"),
        str(official_machine_r2["M02"].chinese_view()),
    )

    # 已打开的 R1 下载在官方切换后仍能读完，字节与 R1 成品一致。
    r1_rest = r1_handle.read()
    r1_handle.close()
    r1_bytes = r1_prefix + r1_rest
    r1_bundle = service.store.load_artifact(refs["r1_text_artifact"])
    check(
        "切换期间已打开的 R1 下载仍可完整读完且字节不变",
        r1_bytes == service.store.read_blob(r1_bundle.sha256)
        and r1_bytes.decode("utf-8") == demo.R1_TEXT_EXPECTED,
        f"{len(r1_bytes)} 字节",
    )

    # 原来待发布的带换行材料仍可独立查回。
    rb_m02_archive = service.run_text_readback(demo.RUN_R2_INIT, "M02")
    archived_sheet = service.store.load_sheet("SHEET-R2-INIT")
    archived_m02_note = archived_sheet["items"][1]["note"]
    check(
        "原 R2 带换行 M02 失败材料仍可查（失败证据 + 原始签单）",
        rb_m02_archive.status == "failed"
        and rb_m02_archive.error_code == "newline_in_note"
        and archived_m02_note == "北仓\n已复核"
        and service.store.load_artifact(
            run_r2_1.decision_for("M01").text.artifact_id
        ).artifact_id
        == rb_m01.artifact_id,
    )

    # 重复领用：同一成品多次领取返回同一不可变出件，不产生新出件。
    artifact_count_before_claims = store.count_artifact_records()
    claim_a = service.claim_text_download(demo.R2_RELEASE, claimant="reader-a")
    claim_b = service.claim_text_download(demo.R2_RELEASE, claimant="reader-b")
    check(
        "重复领用 R2 文本返回同一 artifact 且内容完整",
        claim_a.receipt.artifact_id == claim_b.receipt.artifact_id
        == refs["run_r2_2"].text_bundle_artifact_id
        and claim_a.read_text() == demo.R2_TEXT_EXPECTED,
    )
    claim_a.close()
    claim_b.close()
    claim_c = service.claim_machine_bundle(demo.R2_RELEASE, claimant="reader-c")
    check(
        "机器成品重复领用同样指向同一出件",
        claim_c.receipt.artifact_id == refs["run_r2_2"].machine_bundle_artifact_id,
    )
    claim_c.close()
    check(
        "领用只追加审计事件，不新增转换出件",
        store.count_artifact_records() == artifact_count_before_claims,
        f"claims={len(store.list_claims())}",
    )

    # ------------------------------------------------------------------
    # 阶段 4：另一份签单 S3。M03 源修订号变化但显示相同；
    # M01 兼容合同版次变化。旧 M03 机器记录不能充当新修订已核证据。
    # ------------------------------------------------------------------
    rec.line("\n[阶段 4] 另一份签单 SHEET-S3：M03 换修订、M01 换兼容合同")
    evidence_m03_rev3_before = service.machine_evidence("M03", "rev-3")
    evidence_m03_rev2 = service.machine_evidence("M03", "rev-2")
    check(
        "处理前不存在 M03@rev-3 的已核机器证据",
        evidence_m03_rev3_before is None,
    )
    check(
        "旧 M03@rev-2 机器记录仍在，但只能证明旧修订",
        evidence_m03_rev2 is not None
        and evidence_m03_rev2.item_id == "M03"
        and evidence_m03_rev2.source_revision == "rev-2",
    )

    run_s3 = service.submit_sheet(demo.SHEET_S3, demo.R3_RELEASE, demo.RUN_S3)
    refs["run_s3"] = run_s3
    d_s3 = {d.item_id: d for d in run_s3.decisions}
    check("S3 运行完整（新合同下全部可导出）", run_s3.state == "complete")
    check(
        "M01 机器端同对象同规则可沿用（reused， artifact 与 R2 相同）",
        d_s3["M01"].machine.status == "reused"
        and d_s3["M01"].machine.artifact_id == d_fix["M01"].machine.artifact_id,
    )
    check(
        "M01 旧文本（v1）不能充作新合同输出，v2 文本真实重新产生",
        d_s3["M01"].text.status == "converted"
        and d_s3["M01"].text.rule_version == "legacy-line-v2"
        and d_s3["M01"].text.line == demo.R2_M01_LINE
        and d_s3["M01"].text.artifact_id != d_fix["M01"].text.artifact_id,
    )
    check(
        "M02 机器沿用 rev-3 记录；v2 文本按新合同重新产生",
        d_s3["M02"].machine.status == "reused"
        and d_s3["M02"].machine.artifact_id == d_fix["M02"].machine.artifact_id
        and d_s3["M02"].text.status == "converted"
        and d_s3["M02"].text.rule_version == "legacy-line-v2",
    )
    check(
        "M03 源修订变为 rev-3：机器记录必须重新产生并绑定新修订",
        d_s3["M03"].machine.status == "converted"
        and d_s3["M03"].machine.artifact_id != evidence_m03_rev2.artifact_id
        and d_s3["M03"].source_revision == "rev-3",
    )
    check(
        "M03 v2 文本同样重新产生，显示行仍是 M03|0|复核",
        d_s3["M03"].text.status == "converted"
        and d_s3["M03"].text.rule_version == "legacy-line-v2"
        and d_s3["M03"].text.line == demo.R2_M03_LINE,
    )
    evidence_m03_rev3_after = service.machine_evidence("M03", "rev-3")
    new_m03_record = service.machine_record(demo.R3_RELEASE, "M03", "rev-3")
    check(
        "新 M03@rev-3 已核证据可独立回读，内容碰巧相同但修订绑定不同",
        evidence_m03_rev3_after is not None
        and evidence_m03_rev3_after.artifact_id
        == d_s3["M03"].machine.artifact_id
        and (new_m03_record.record_id, new_m03_record.amount, new_m03_record.note)
        == ("M03", 0, "复核"),
    )
    board_r3 = service.board().get(demo.R3_RELEASE)
    check(
        "R3 仅为待发布，官方仍为 R2（机器成功不自动发布）",
        board_r3.state == STATE_PENDING and not board_r3.is_official
        and service.official_release_id() == demo.R2_RELEASE,
    )
    r3_text_pre = service.text_document(demo.R3_RELEASE)
    check(
        "R3 v2 成品保留最终换行且旧工具可导回",
        r3_text_pre == demo.R3_TEXT_EXPECTED
        and [(r.original_id, r.amount, r.note) for r in read_legacy_text(r3_text_pre)]
        == [("M01", 12, "北仓"), ("M02", 8, "已复核"), ("M03", 0, "复核")],
    )

    # ------------------------------------------------------------------
    # 阶段 5：损坏 R3 的新 M03 机器出件 → 只有 R3 转待核，官方 R2 不受影响。
    # 换新服务实例（模拟进程恢复）执行一次恢复，报告同时含复用与重新产生。
    # ------------------------------------------------------------------
    rec.line("\n[阶段 5] 损坏隔离 + 一次恢复：复用与重新产生同框可查")
    r3_refs = service.get_release(demo.R3_RELEASE).item_refs
    m03_machine_ref = next(
        ref for ref in r3_refs if ref["item_id"] == "M03"
    )
    corrupted_artifact = service.store.load_artifact(
        m03_machine_ref["machine_artifact_id"]
    )
    store.corrupt_blob(corrupted_artifact.sha256)
    refs["corrupted_artifact_id"] = corrupted_artifact.artifact_id

    verification = service.inspect_release(demo.R3_RELEASE)
    check("校验发现 R3 M03 机器出件损坏", not verification.ok and verification.problems)
    try:
        service.publish(demo.R3_RELEASE)
    except ReleaseNotReady as exc:
        check(
            "损坏使 R3 发布门拒绝并转入待核",
            service.get_release(demo.R3_RELEASE).state
            == STATE_PENDING_VERIFICATION
            and "校验和损坏" in exc.problems[0],
            exc.problems[0],
        )
    else:
        check("损坏使 R3 发布门拒绝并转入待核", False, "发布未被阻止")

    check(
        "损坏期间官方入口仍是完整 R2，R1/R2 读取不受影响",
        service.official_release_id() == demo.R2_RELEASE
        and service.text_document() == demo.R2_TEXT_EXPECTED
        and service.text_document(demo.R1_RELEASE) == demo.R1_TEXT_EXPECTED,
    )

    recovered_store = ArtifactStore(root)
    recovered_service = SettlementService(recovered_store)
    report = recovered_service.recover(demo.R3_RELEASE)
    refs["recovery_report"] = report
    regenerated = report.regenerated
    reused = report.reused
    m03_machine_entry = next(
        entry
        for entry in report.entries
        if entry.scope == "item"
        and entry.channel == "machine"
        and entry.item_id == "M03"
    )
    m01_machine_entry = next(
        entry
        for entry in report.entries
        if entry.scope == "item"
        and entry.channel == "machine"
        and entry.item_id == "M01"
    )
    check(
        "恢复报告同时列出 reused 与 regenerated 出件",
        bool(reused) and bool(regenerated),
        f"reused={len(reused)} regenerated={len(regenerated)}",
    )
    check(
        "损坏的 M03 机器出件被重新产生（新 artifact，旧 id 留痕）",
        m03_machine_entry.status == "regenerated"
        and m03_machine_entry.previous_artifact_id
        == corrupted_artifact.artifact_id
        and m03_machine_entry.artifact_id != corrupted_artifact.artifact_id
        and m03_machine_entry.reason == "checksum_mismatch",
    )
    check(
        "未损坏的 M01 机器出件在恢复中直接复用",
        m01_machine_entry.status == "reused"
        and m01_machine_entry.artifact_id == d_s3["M01"].machine.artifact_id,
    )
    check("恢复后 R3 校验全部通过", report.verified_after)
    check(
        "恢复报告已持久化可查",
        bool(recovered_store.list_recovery_reports(demo.R3_RELEASE)),
    )

    published_r3 = recovered_service.publish(demo.R3_RELEASE)
    check("恢复并复核后 R3 正式发布", published_r3.state == STATE_PUBLISHED)
    check("官方指针原子切换到 R3", recovered_service.official_release_id() == demo.R3_RELEASE)
    final_text = recovered_service.text_document()
    check(
        "最终正式旧读口交付 R3 v2 真实输出",
        final_text == demo.R3_TEXT_EXPECTED,
        repr(final_text),
    )
    final_machine_m03 = next(
        record
        for record in recovered_service.machine_records()
        if record.record_id == "M03"
    )
    check(
        "最终机器读口 M03 绑定新修订且内容为 整数 0 / 备注 复核",
        (final_machine_m03.amount, final_machine_m03.note) == (0, "复核"),
    )

    rec.line("\n[阶段 6] 历史版本与历史材料终检")
    check(
        "R1/R2/R3 三版成品均可独立回读",
        service.text_document(demo.R1_RELEASE) == demo.R1_TEXT_EXPECTED
        and service.text_document(demo.R2_RELEASE) == demo.R2_TEXT_EXPECTED
        and recovered_service.text_document(demo.R3_RELEASE) == demo.R3_TEXT_EXPECTED,
    )
    check(
        "RUN-R2-1 的带换行 M02 失败证据始终可查",
        service.run_text_readback(demo.RUN_R2_INIT, "M02").status == "failed",
    )
    check(
        "所有签单均已留档",
        set(service.store.list_sheet_ids())
        == {"SHEET-R1", "SHEET-R2-INIT", "SHEET-R2-FIX", "SHEET-S3"},
    )
    check(
        "所有运行均已留档",
        set(service.store.list_run_ids())
        == {demo.RUN_R1_SEED, demo.RUN_R2_INIT, demo.RUN_R2_FIX, demo.RUN_S3},
    )

    rec.line("\n" + "=" * 72)
    passed = sum(1 for check in result.checks if check.ok)
    total = len(result.checks)
    rec.line(f"检查完成：{passed}/{total} 通过")
    if not result.ok:
        rec.line("存在失败检查：")
        for check in result.checks:
            if not check.ok:
                rec.line(f"  - {check.name} {check.detail}")
    rec.line("=" * 72)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB1109-PERSONAL-63136 结算双读者演练")
    parser.add_argument("--state-dir", default=None, help="持久化状态库目录（默认临时目录）")
    parser.add_argument("--quiet", action="store_true", help="只输出结果摘要")
    args = parser.parse_args(argv)
    result = run_scenario(args.state_dir, print_transcript=not args.quiet)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
