"""GSB1109-PERSONAL-63136 结算同版双读者的验收测试。

这些测试把题面叙述固化为可重复执行的规格：

* 旧工具物理行语法与 M02 换行备注的兼容失败；
* R1 已发布可读、R2 机器成品待发布而官方入口仍给 R1；
* 补签只改 M02 时 M01/M03 不重复转换；
* M03 换源修订、M01 换兼容合同后的证据与重新产生语义；
* 损坏隔离、恢复报告中的 reused/regenerated、重复领用幂等；
* 发布切换期间并发领取不会读到半版，已打开的 R1 下载可读完整。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from settlement import (
    ArtifactStore,
    FieldNotExportable,
    ReleaseNotReady,
    SettlementService,
    SourceItem,
    SignatureSheet,
    TEXT_CONTRACT_V1,
    TEXT_CONTRACT_V2,
    read_legacy_text,
    run_scenario,
)
from settlement import demo_data as demo
from settlement.contracts import get_text_contract
from settlement.legacy import LegacyImportError
from settlement.model import (
    MachineRecord,
    decode_machine_record,
    encode_machine_record,
)


@pytest.fixture
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(tmp_path / "settlement-store")


@pytest.fixture
def service(store: ArtifactStore) -> SettlementService:
    return SettlementService(store)


def publish_r1(service: SettlementService) -> None:
    service.submit_sheet(demo.SHEET_R1, demo.R1_RELEASE, demo.RUN_R1_SEED)
    service.publish(demo.R1_RELEASE)


# ---------------------------------------------------------------------------
# 合同与旧工具语法
# ---------------------------------------------------------------------------


def test_v1_contract_emits_exact_quoted_lines() -> None:
    contract = get_text_contract(TEXT_CONTRACT_V1)
    assert contract.encode_line("M01", 12, "北仓") == demo.R2_M01_LINE
    assert contract.encode_line("M03", 0, "复核") == demo.R2_M03_LINE
    assert contract.encode_line("M02", 8, "已复核") == demo.R2_FIXED_M02_LINE
    assert contract.render_document(
        ["M01|12|北仓", "M02|8|已复核", "M03|0|复核"]
    ) == demo.R2_TEXT_EXPECTED


def test_v2_contract_keeps_line_grammar_and_adds_final_newline() -> None:
    contract_v2 = get_text_contract(TEXT_CONTRACT_V2)
    line = contract_v2.encode_line("M01", 12, "北仓")
    assert line == "M01|12|北仓"
    document = contract_v2.render_document(
        ["M01|12|北仓", "M02|8|已复核", "M03|0|复核"]
    )
    assert document == demo.R3_TEXT_EXPECTED
    assert document.endswith("\n")
    parsed = read_legacy_text(document)
    assert [(r.original_id, r.amount, r.note) for r in parsed] == [
        ("M01", 12, "北仓"),
        ("M02", 8, "已复核"),
        ("M03", 0, "复核"),
    ]


@pytest.mark.parametrize(
    "note,code",
    [
        ("北仓\n已复核", "newline_in_note"),
        ("北仓\r\n已复核", "newline_in_note"),
        ("仓|库", "pipe_in_note"),
    ],
)
def test_unsafe_notes_are_rejected_by_compatibility_contract(
    note: str, code: str
) -> None:
    contract = get_text_contract(TEXT_CONTRACT_V1)
    with pytest.raises(FieldNotExportable) as excinfo:
        contract.encode_line("M02", 8, note)
    assert excinfo.value.code == code


def test_old_tool_detects_broken_physical_lines_from_newline_note() -> None:
    with pytest.raises(LegacyImportError) as excinfo:
        read_legacy_text(demo.R2_BROKEN_NAIVE_DOCUMENT)
    assert "第 3 个物理行" in str(excinfo.value)
    assert "已复核" in str(excinfo.value)


def test_old_tool_round_trips_published_r2_text() -> None:
    records = read_legacy_text(demo.R2_TEXT_EXPECTED)
    assert [(r.original_id, r.amount, r.note) for r in records] == [
        ("M01", 12, "北仓"),
        ("M02", 8, "已复核"),
        ("M03", 0, "复核"),
    ]
    assert [r.line_number for r in records] == [1, 2, 3]


def test_machine_record_roundtrips_through_cattrs() -> None:
    record = MachineRecord(record_id="M02", amount=8, note="北仓\n已复核")
    decoded = decode_machine_record(encode_machine_record(record))
    assert decoded == record
    assert decoded.chinese_view() == {
        "原件号": "M02",
        "整数金额": 8,
        "备注": "北仓\n已复核",
    }


def test_sheet_rejects_duplicate_item_ids() -> None:
    with pytest.raises(ValueError):
        SignatureSheet(
            sheet_id="BAD",
            items=(
                SourceItem("M01", 1, "a", "r1"),
                SourceItem("M01", 2, "b", "r2"),
            ),
        )


# ---------------------------------------------------------------------------
# 完整叙述演练
# ---------------------------------------------------------------------------


def test_canonical_narrative_scenario_passes(tmp_path: Path) -> None:
    result = run_scenario(tmp_path / "canonical", print_transcript=False)
    failures = [check for check in result.checks if not check.ok]
    assert result.ok, "叙述检查失败: " + "; ".join(
        f"{check.name}: {check.detail}" for check in failures
    )
    assert len(result.checks) >= 50
    assert (tmp_path / "canonical" / "official.json").is_file()


# ---------------------------------------------------------------------------
# R2 首次尝试：机器成功不等于正式发布
# ---------------------------------------------------------------------------


def test_r2_machine_ready_but_board_keeps_r1_official(service: SettlementService) -> None:
    publish_r1(service)
    run_r2_1 = service.submit_sheet(
        demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT
    )

    assert run_r2_1.state == "blocked"
    board = service.board()
    assert board.official_release_id == demo.R1_RELEASE
    r2_row = board.get(demo.R2_RELEASE)
    assert r2_row.state == "pending"
    assert r2_row.state_label == "待发布"
    assert r2_row.machine_ready is True
    assert r2_row.text_ready is False
    assert r2_row.is_official is False

    # 正式入口仍然交付同一版 R1 的机器数据与文本。
    assert service.official_release_id() == demo.R1_RELEASE
    assert service.text_document() == demo.R1_TEXT_EXPECTED
    assert [r.record_id for r in service.machine_records()] == ["M01", "M02", "M03"]

    # R2 机器成品可查为待发布，M02 结构化记录合法。
    r2_release = service.get_release(demo.R2_RELEASE)
    assert r2_release.machine_bundle_artifact_id is not None
    assert r2_release.text_bundle_artifact_id is None
    m02_machine = service.machine_record(demo.R2_RELEASE, "M02", "rev-2")
    assert (m02_machine.amount, m02_machine.note) == (8, "北仓\n已复核")


def test_r2_per_item_results_and_rule_version_are_independently_readable(
    service: SettlementService,
) -> None:
    publish_r1(service)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)

    m01 = service.run_text_readback(demo.RUN_R2_INIT, "M01")
    m03 = service.run_text_readback(demo.RUN_R2_INIT, "M03")
    m02 = service.run_text_readback(demo.RUN_R2_INIT, "M02")

    assert (m01.status, m01.line, m01.rule_version) == (
        "converted",
        "M01|12|北仓",
        TEXT_CONTRACT_V1,
    )
    assert (m03.status, m03.line, m03.rule_version) == (
        "converted",
        "M03|0|复核",
        TEXT_CONTRACT_V1,
    )
    assert m02.status == "failed"
    assert m02.error_code == "newline_in_note"
    assert m02.rule_version == TEXT_CONTRACT_V1
    assert m02.source_note == "北仓\n已复核"


def test_publish_gate_blocks_incomplete_r2(service: SettlementService) -> None:
    publish_r1(service)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)
    with pytest.raises(ReleaseNotReady) as excinfo:
        service.publish(demo.R2_RELEASE)
    assert any("兼容通道" in problem or "text" in problem for problem in excinfo.value.problems)
    assert service.get_release(demo.R2_RELEASE).state == "pending_verification"
    assert service.official_release_id() == demo.R1_RELEASE


# ---------------------------------------------------------------------------
# 补签：只改 M02，M01/M03 复用
# ---------------------------------------------------------------------------


def test_supplementary_signature_only_reconverts_m02(
    service: SettlementService,
) -> None:
    publish_r1(service)
    run_r2_1 = service.submit_sheet(
        demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT
    )
    log_size = len(service.conversion_log)
    run_r2_2 = service.submit_sheet(
        demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX
    )
    invoked_keys = [entry["key"] for entry in service.conversion_log[log_size:]]
    assert invoked_keys == [
        "machine|M02|rev-3|machine-record-v1",
        "text|M02|rev-3|legacy-line-v1",
    ]

    decisions = {d.item_id: d for d in run_r2_2.decisions}
    first = {d.item_id: d for d in run_r2_1.decisions}
    for item_id in ("M01", "M03"):
        assert decisions[item_id].machine.status == "reused"
        assert decisions[item_id].text.status == "reused"
        assert decisions[item_id].machine.artifact_id == first[item_id].machine.artifact_id
        assert decisions[item_id].text.artifact_id == first[item_id].text.artifact_id

    assert decisions["M02"].machine.status == "converted"
    assert decisions["M02"].text.status == "converted"
    assert decisions["M02"].text.line == "M02|8|已复核"
    assert run_r2_2.state == "complete"

    service.publish(demo.R2_RELEASE)
    assert service.text_document() == demo.R2_TEXT_EXPECTED
    m02 = next(r for r in service.machine_records() if r.record_id == "M02")
    assert (m02.amount, m02.note) == (8, "已复核")

    # 带换行的旧 M02 材料与失败证据仍可查。
    archived = service.run_text_readback(demo.RUN_R2_INIT, "M02")
    assert archived.status == "failed"
    assert archived.error_code == "newline_in_note"
    archived_sheet = service.store.load_sheet("SHEET-R2-INIT")
    assert archived_sheet["items"][1]["note"] == "北仓\n已复核"


def test_open_r1_download_remains_readable_after_r2_publish(
    service: SettlementService,
) -> None:
    publish_r1(service)
    handle = service.open_text_download(demo.R1_RELEASE)
    prefix = handle.read(7)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)
    service.submit_sheet(demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX)
    service.publish(demo.R2_RELEASE)
    rest = handle.read()
    handle.close()

    full = prefix + rest
    r1_bundle_id = service.get_release(demo.R1_RELEASE).text_bundle_artifact_id
    r1_artifact = service.store.load_artifact(r1_bundle_id)
    assert full == service.store.read_blob(r1_artifact.sha256)
    assert full.decode("utf-8") == demo.R1_TEXT_EXPECTED
    assert service.text_document() == demo.R2_TEXT_EXPECTED


# ---------------------------------------------------------------------------
# 另一份签单：修订号与合同版次驱动的复用/重生
# ---------------------------------------------------------------------------


def test_second_sheet_binds_evidence_to_revision_and_contract(
    service: SettlementService,
) -> None:
    publish_r1(service)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)
    run_fix = service.submit_sheet(
        demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX
    )
    service.publish(demo.R2_RELEASE)

    assert service.machine_evidence("M03", "rev-3") is None
    old_m03 = service.machine_evidence("M03", "rev-2")
    assert old_m03 is not None and old_m03.source_revision == "rev-2"

    run_s3 = service.submit_sheet(demo.SHEET_S3, demo.R3_RELEASE, demo.RUN_S3)
    decisions = {d.item_id: d for d in run_s3.decisions}
    fix = {d.item_id: d for d in run_fix.decisions}

    # M01 机器端同对象同规则沿用；文本合同 v1 -> v2 必须真实重产。
    assert decisions["M01"].machine.status == "reused"
    assert decisions["M01"].machine.artifact_id == fix["M01"].machine.artifact_id
    assert decisions["M01"].text.status == "converted"
    assert decisions["M01"].text.rule_version == TEXT_CONTRACT_V2
    assert decisions["M01"].text.line == "M01|12|北仓"
    assert decisions["M01"].text.artifact_id != fix["M01"].text.artifact_id

    # M03 源修订改变，即使显示内容相同，机器记录也必须按新修订重新产生。
    assert decisions["M03"].machine.status == "converted"
    assert decisions["M03"].machine.artifact_id != old_m03.artifact_id
    new_m03 = service.machine_evidence("M03", "rev-3")
    assert new_m03 is not None
    assert new_m03.artifact_id == decisions["M03"].machine.artifact_id
    record = service.machine_record(demo.R3_RELEASE, "M03", "rev-3")
    assert (record.amount, record.note) == (0, "复核")

    # 旧 rev-2 记录仍然存在，但不能充当 rev-3 的证据。
    assert service.machine_evidence("M03", "rev-2").artifact_id == old_m03.artifact_id

    assert run_s3.state == "complete"
    board = service.board()
    assert board.official_release_id == demo.R2_RELEASE
    assert board.get(demo.R3_RELEASE).state == "pending"
    assert service.text_document(demo.R3_RELEASE) == demo.R3_TEXT_EXPECTED


# ---------------------------------------------------------------------------
# 损坏隔离与恢复
# ---------------------------------------------------------------------------


def test_corruption_of_new_release_is_isolated_and_recovery_reports_mixed(
    service: SettlementService, store: ArtifactStore
) -> None:
    publish_r1(service)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)
    service.submit_sheet(demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX)
    service.publish(demo.R2_RELEASE)
    run_s3 = service.submit_sheet(demo.SHEET_S3, demo.R3_RELEASE, demo.RUN_S3)

    m03_ref = next(
        ref for ref in service.get_release(demo.R3_RELEASE).item_refs
        if ref["item_id"] == "M03"
    )
    corrupted = store.load_artifact(m03_ref["machine_artifact_id"])
    store.corrupt_blob(corrupted.sha256)

    verification = service.inspect_release(demo.R3_RELEASE)
    assert not verification.ok
    with pytest.raises(ReleaseNotReady):
        service.publish(demo.R3_RELEASE)
    assert service.get_release(demo.R3_RELEASE).state == "pending_verification"

    # 已发布的 R1/R2 与官方指针不受影响。
    assert service.official_release_id() == demo.R2_RELEASE
    assert service.text_document() == demo.R2_TEXT_EXPECTED
    assert service.text_document(demo.R1_RELEASE) == demo.R1_TEXT_EXPECTED

    # 模拟进程重启：全新服务实例指向同一状态库执行恢复。
    restarted = SettlementService(ArtifactStore(store.root))
    report = restarted.recover(demo.R3_RELEASE)
    assert report.verified_after is True
    assert report.reused and report.regenerated

    m03_entry = next(
        entry for entry in report.entries
        if entry.scope == "item" and entry.channel == "machine" and entry.item_id == "M03"
    )
    assert m03_entry.status == "regenerated"
    assert m03_entry.previous_artifact_id == corrupted.artifact_id
    assert m03_entry.artifact_id != corrupted.artifact_id

    m01_machine_entry = next(
        entry for entry in report.entries
        if entry.scope == "item" and entry.channel == "machine" and entry.item_id == "M01"
    )
    assert m01_machine_entry.status == "reused"
    assert m01_machine_entry.artifact_id == run_s3.decision_for("M01").machine.artifact_id

    assert restarted.inspect_release(demo.R3_RELEASE).ok
    restarted.publish(demo.R3_RELEASE)
    assert restarted.official_release_id() == demo.R3_RELEASE
    assert restarted.text_document() == demo.R3_TEXT_EXPECTED
    assert store.list_recovery_reports(demo.R3_RELEASE)


def test_corrupted_text_bundle_is_regenerated_while_items_reused(
    service: SettlementService, store: ArtifactStore
) -> None:
    sheet = SignatureSheet(
        sheet_id="SHEET-R3-DIRECT",
        items=(
            SourceItem("M01", 12, "北仓", "rev-2"),
            SourceItem("M02", 8, "已复核", "rev-3"),
            SourceItem("M03", 0, "复核", "rev-3"),
        ),
        text_contract_version=TEXT_CONTRACT_V2,
    )
    service.submit_sheet(sheet, "R3", "RUN-R3-DIRECT")
    bundle_id = service.get_release("R3").text_bundle_artifact_id
    bundle = store.load_artifact(bundle_id)
    store.corrupt_blob(bundle.sha256)

    report = service.recover("R3")
    bundle_entries = [entry for entry in report.entries if entry.scope == "bundle" and entry.channel == "text"]
    assert len(bundle_entries) == 1
    assert bundle_entries[0].status == "regenerated"
    assert bundle_entries[0].previous_artifact_id == bundle_id
    item_text_entries = [
        entry for entry in report.entries
        if entry.scope == "item" and entry.channel == "text"
    ]
    assert all(entry.status == "reused" for entry in item_text_entries)
    assert report.verified_after is True
    service.publish("R3")
    assert service.text_document("R3") == demo.R3_TEXT_EXPECTED


def test_repeated_recovery_is_idempotent_and_all_reused(
    tmp_path: Path,
) -> None:
    result = run_scenario(tmp_path / "idempotent", print_transcript=False)
    assert result.ok
    service = result.service
    report_one = service.recover(demo.R3_RELEASE)
    report_two = service.recover(demo.R3_RELEASE)
    assert not report_one.regenerated
    assert not report_two.regenerated
    assert len(report_one.entries) == len(report_two.entries)
    assert service.official_release_id() == demo.R3_RELEASE


# ---------------------------------------------------------------------------
# 重复领用与并发原子性
# ---------------------------------------------------------------------------


def test_duplicate_claims_share_artifact_and_append_audit(
    service: SettlementService, store: ArtifactStore
) -> None:
    publish_r1(service)
    service.submit_sheet(demo.SHEET_R2_INIT, demo.R2_RELEASE, demo.RUN_R2_INIT)
    service.submit_sheet(demo.SHEET_R2_FIX, demo.R2_RELEASE, demo.RUN_R2_FIX)
    service.publish(demo.R2_RELEASE)

    before = store.count_artifact_records()
    with service.claim_text_download(demo.R2_RELEASE, "a") as first:
        with service.claim_text_download(demo.R2_RELEASE, "b") as second:
            assert first.receipt.artifact_id == second.receipt.artifact_id
            assert first.read_text() == demo.R2_TEXT_EXPECTED
            assert second.read_text() == demo.R2_TEXT_EXPECTED
    with service.claim_machine_bundle(demo.R2_RELEASE, "c") as machine_claim:
        assert machine_claim.receipt.channel == "machine"
        assert machine_claim.download.read_bytes() != b""

    assert store.count_artifact_records() == before
    claims = store.list_claims()
    assert [claim["channel"] for claim in claims] == ["text", "text", "machine"]
    assert {claim["claimant"] for claim in claims} == {"a", "b", "c"}


def test_concurrent_claims_during_official_switch_never_serve_half_version(
    tmp_path: Path,
) -> None:
    store = ArtifactStore(tmp_path / "race-store")
    service = SettlementService(store)
    publish_r1(service)
    final_r2_sheet = SignatureSheet(
        sheet_id="SHEET-R2-FINAL",
        items=(
            SourceItem("M01", 12, "北仓", "rev-2"),
            SourceItem("M02", 8, "已复核", "rev-3"),
            SourceItem("M03", 0, "复核", "rev-2"),
        ),
        text_contract_version=TEXT_CONTRACT_V1,
    )
    service.submit_sheet(final_r2_sheet, demo.R2_RELEASE, "RUN-R2-FINAL")

    allowed_texts = {demo.R1_TEXT_EXPECTED, demo.R2_TEXT_EXPECTED}
    allowed_triples = {
        (
            ("M01", 10, "北仓"),
            ("M02", 5, "旧备注"),
            ("M03", 0, "复核"),
        ),
        (
            ("M01", 12, "北仓"),
            ("M02", 8, "已复核"),
            ("M03", 0, "复核"),
        ),
    }
    barrier = threading.Barrier(8 + 1)
    errors: list[BaseException] = []

    def claim_worker(worker_id: int) -> None:
        barrier.wait()
        try:
            for _ in range(120):
                claim = service.claim_text_download(
                    claimant=f"worker-{worker_id}"
                )
                try:
                    text = claim.read_text()
                    assert text in allowed_texts
                    triples = tuple(
                        (record.original_id, record.amount, record.note)
                        for record in read_legacy_text(text)
                    )
                    assert triples in allowed_triples
                finally:
                    claim.close()
        except BaseException as exc:  # noqa: BLE001 - 汇总线程异常
            errors.append(exc)

    threads = [threading.Thread(target=claim_worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    barrier.wait()
    service.publish(demo.R2_RELEASE)
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert errors == [], errors
    assert service.official_release_id() == demo.R2_RELEASE
    assert service.text_document() == demo.R2_TEXT_EXPECTED
