"""GSB1109-PERSONAL-63016 理赔双账引擎的规格测试。

用 ``scenario_inputs/`` 中与题面同构的真实 .xls（含打印隐藏行）与回执
JSONL 夹具，逐条锁定：封存账口径、隐藏有效签、临时撤回、两周后补签、
追溯补签与次日撤回、同名同号跨页隔离、乙页账号/收件次数不变、
重发幂等、按业务时点排序、影响清单只含甲的两个业务时点，以及产物可重开。
"""

from __future__ import annotations

import csv
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
import xlrd

from claims_archive.cli import main as cli_main
from claims_archive.engine import ArchiveBuilder, IngestionLedger
from claims_archive.model import EventKind, parse_business_time
from claims_archive.receipts import load_receipt_events
from claims_archive.render import render_all
from claims_archive.xls_source import read_claims_workbook

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "scenario_inputs"
SEAL_XLS = SCENARIO / "理赔封存底稿_20261127.xls"
CURRENT_XLS = SCENARIO / "理赔XLS_两周后调整版.xls"
RECEIPT_DIR = SCENARIO / "回执"
MAIN_RECEIPTS = RECEIPT_DIR / "回执事件.jsonl"
RESEND_RECEIPTS = RECEIPT_DIR / "回执事件_重发副本.jsonl"
MANIFEST = SCENARIO / "seal_manifest.json"

SEALED_AT = datetime(2026, 11, 27, 18, 0, 0)
FINAL_AS_OF = datetime(2026, 12, 13, 23, 59, 59)
BATCH_AS_OF = datetime(2026, 12, 12, 23, 59, 59)


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def result(manifest) -> object:
    builder = ArchiveBuilder(
        seal_xls=str(SEAL_XLS),
        receipts=[str(RECEIPT_DIR)],
        current_xls=str(CURRENT_XLS),
        sealed_at=SEALED_AT,
        supplement_as_of=FINAL_AS_OF,
        batch_as_of=BATCH_AS_OF,
        sheet_roles=manifest["sheet_roles"],
    )
    return builder.build()


def _row(ledger, page_id: str, row_number: int) -> dict:
    matches = [row for row in ledger.rows if row.page_id == page_id and row.row_number == row_number]
    assert len(matches) == 1, f"{page_id}!{row_number} 应唯一"
    return matches[0]


# ---------------------------------------------------------------- XLS 隐藏布局

def test_xls_hidden_flags_are_read_with_formatting_info() -> None:
    workbook = xlrd.open_workbook(str(SEAL_XLS), formatting_info=True)
    jia = workbook.sheet_by_name("甲页")
    yi = workbook.sheet_by_name("乙页")
    assert jia.rowinfo_map[1].hidden == 1   # Excel 第2行：打印隐藏
    assert jia.rowinfo_map[2].hidden == 0   # Excel 第3行：未隐藏
    assert yi.rowinfo_map[1].hidden == 0
    adjusted = xlrd.open_workbook(str(CURRENT_XLS), formatting_info=True).sheet_by_name("甲页")
    assert adjusted.rowinfo_map[1].hidden == 0
    assert adjusted.rowinfo_map[2].hidden == 1


def test_reader_attributes_original_page_rows_and_layout() -> None:
    snapshot = read_claims_workbook(str(SEAL_XLS), {"甲页": "甲", "乙页": "乙"})
    jia = snapshot.page("jia")
    yi = snapshot.page("yi")
    assert jia is not None and yi is not None
    hidden = snapshot.layout_map()
    assert hidden[("jia", 2)] is True
    assert hidden[("jia", 3)] is False
    assert hidden[("yi", 2)] is False
    row2 = next(line for line in jia.lines if line.locator.row_number == 2)
    assert row2.doc_no == "CLM-2026-1127-0086"
    assert row2.amount == 12000.0
    assert row2.hidden_at_seal is True
    row3 = next(line for line in jia.lines if line.locator.row_number == 3)
    assert row3.seal_state == "withdrawn"
    assert row3.withdrawal_at == datetime(2026, 11, 26, 16, 40)


def test_time_and_amount_parsing() -> None:
    assert parse_business_time("2026/11/27 18:00") == datetime(2026, 11, 27, 18, 0)
    assert parse_business_time("2026年12月13日") == datetime(2026, 12, 13)
    assert parse_business_time("2026-12-13T00:00:00") == datetime(2026, 12, 13)
    from claims_archive.model import normalize_amount

    assert normalize_amount("12,000.00 元") == 12000.0
    assert normalize_amount("￥3,400") == 3400.0


# ------------------------------------------------------------- 封存账口径

def test_sealed_ledger_freezes_t0_basis(result) -> None:
    sealed = result.sealed
    assert sealed.as_of == SEALED_AT
    assert sealed.total_amount == pytest.approx(21800.0)
    jia_hidden = _row(sealed, "jia", 2)
    jia_withdrawn = _row(sealed, "jia", 3)
    yi_same = _row(sealed, "yi", 2)
    assert jia_hidden.state == "effective"
    assert jia_hidden.amount == pytest.approx(12000.0)
    assert jia_hidden.hidden_at_seal is True
    assert "隐藏" in jia_hidden.note and "有效签" in jia_hidden.note
    assert jia_withdrawn.state == "withdrawn"
    assert jia_withdrawn.amount == 0.0
    assert "临时撤回" in jia_withdrawn.note
    assert yi_same.state == "effective"
    assert yi_same.amount == pytest.approx(9800.0)
    assert yi_same.account == "62220211090099"
    # 封存账只含 T0 当时已收到的凭据：甲 R2 的依据只能来自封存底稿，
    # 2026-12-12 才收到的追溯补签不得进入封存账。
    assert all(event["source"] == "seal-xls-baseline" for event in jia_hidden.events)


def test_recomputed_seal_amount_can_increase_with_backdated_supplement(result) -> None:
    assert result.recomputed_seal_total == pytest.approx(25200.0)
    bridge = {(row.page_id, row.row_number, row.stage.split("|")[0]): row for row in result.bridge}
    recomputed_r2 = bridge[("jia", 2, "recomputed_seal")]
    assert recomputed_r2.amount == pytest.approx(15400.0)
    assert recomputed_r2.delta_from_prev == pytest.approx(3400.0)
    assert "追溯" in recomputed_r2.explanation and "增加 3400.00" in recomputed_r2.explanation


# ------------------------------------------------------------- 补发账与曲线

def test_supplement_ledger_includes_valid_resign_and_locators(result) -> None:
    supplement = result.supplement
    assert supplement.as_of == FINAL_AS_OF
    assert supplement.total_amount == pytest.approx(18400.0)
    r3 = _row(supplement, "jia", 3)
    r2 = _row(supplement, "jia", 2)
    yi = _row(supplement, "yi", 2)
    assert r3.state == "effective"
    assert r3.amount == pytest.approx(8600.0)
    assert r3.locator == "甲页!第3行"
    assert any(event["receipt_no"] == "HZ-JIA-20261211-BS01" for event in r3.events)
    assert r2.state == "removed" and r2.amount == 0.0
    assert "2026-12-13" in r2.note
    assert yi.state == "effective" and yi.amount == pytest.approx(9800.0)
    assert yi.locator == "乙页!第2行"


def test_batch_snapshot_still_contains_document_before_next_day(result) -> None:
    batch = result.supplement_batch
    assert batch is not None and batch.as_of == BATCH_AS_OF
    r2 = _row(batch, "jia", 2)
    assert r2.state == "effective" and r2.amount == pytest.approx(15400.0)
    assert batch.total_amount == pytest.approx(33800.0)


def test_bridge_explains_every_balance_line_by_line(result) -> None:
    stages = {row.stage.split("|")[0] for row in result.bridge}
    assert stages == {"sealed", "recomputed_seal", "supplement_batch", "supplement_current"}
    final_r2 = [row for row in result.bridge if row.page_id == "jia" and row.row_number == 2
                and row.stage.startswith("supplement_current")][0]
    assert final_r2.delta_from_prev == pytest.approx(-15400.0)
    assert "移除" in final_r2.explanation
    # 四个阶段 × 三条身份，每条都有解释
    assert len(result.bridge) == 12
    assert all(row.explanation for row in result.bridge)


def test_curve_archived_by_business_effective_time(result) -> None:
    times = [item["business_time"] for item in result.curve]
    assert times == sorted(times)
    kinds = [(item["locator"], item["kind"]) for item in result.curve]
    assert ("甲页!第3行", "withdraw") in kinds  # 封存前临时撤回也在曲线上


# ------------------------------------------------------------- 隔离与不变量

def test_same_name_same_number_pages_keep_independent_curves(result) -> None:
    yi = _row(result.supplement, "yi", 2)
    assert yi.doc_no == "CLM-2026-1127-0086"
    assert yi.doc_name == "住院医疗费用理赔申请"
    withdrawal_keys = {item["fact_key"] for item in result.curve if item["kind"] == "withdraw"}
    yi_events = [event for event in yi.events if event["kind"] == "withdraw"]
    assert yi_events == []
    assert "id:RCV-JIA-WITHDRAW-R2-NEXT-20261212" in withdrawal_keys
    assert all(item.page_id == "jia" for item in result.impact)


def test_yi_account_and_confirmed_receipt_count_remain(result) -> None:
    yi = next(item for item in result.invariants if item.page_id == "yi")
    jia = next(item for item in result.invariants if item.page_id == "jia")
    assert yi.account == "62220211090099"
    assert yi.confirmed_receipt_count == 1
    assert yi.unchanged_by_corrections is True
    assert yi.ledger_present is True
    assert jia.confirmed_receipt_count == 3  # 补签、追溯补签、次日撤回三条甲凭据


def test_impact_list_only_two_jia_business_time_points(result) -> None:
    assert len(result.impact) == 2
    first, second = result.impact
    assert (first.page_id, first.row_number) == ("jia", 2)
    assert first.business_time == datetime(2026, 11, 26, 17, 30)
    assert first.amount_delta == pytest.approx(3400.0)
    assert first.before_amount == pytest.approx(12000.0)
    assert first.after_amount == pytest.approx(15400.0)
    assert (second.page_id, second.row_number) == ("jia", 2)
    assert second.business_time == datetime(2026, 12, 13, 0, 0)
    assert second.amount_delta == pytest.approx(-15400.0)
    assert second.after_amount == 0.0


# ------------------------------------------------------------- 幂等重发

def test_resend_same_supplement_never_adds_row() -> None:
    main = load_receipt_events([str(MAIN_RECEIPTS)]).events
    resend = load_receipt_events([str(RESEND_RECEIPTS)]).events
    ledger = IngestionLedger()
    accepted = ledger.ingest(main)
    assert len(accepted) == len(main)
    again = ledger.ingest(resend)
    assert again == []
    assert ledger.stats()["duplicates_ignored"] == 1

    # 换了回执信封/事件号但业务内容完全相同的补签，仍按业务指纹去重
    original = next(event for event in main if event.event_id == "RCV-JIA-BUSIGN-R3-20261211")
    repackaged_raw = dict(original.raw)
    repackaged_raw["event_id"] = "NEW-ENVELOPE-ID-999"
    from claims_archive.receipts import event_from_mapping

    repackaged_event = event_from_mapping(repackaged_raw)
    second_ledger = IngestionLedger()
    second_ledger.ingest(main)
    assert second_ledger.ingest([repackaged_event]) == []
    assert second_ledger.stats()["duplicates_ignored"] == 1


def test_build_with_and_without_resend_file_has_same_ledgers(manifest) -> None:
    with_resend = ArchiveBuilder(
        seal_xls=str(SEAL_XLS), receipts=[str(RECEIPT_DIR)], current_xls=str(CURRENT_XLS),
        sealed_at=SEALED_AT, supplement_as_of=FINAL_AS_OF, batch_as_of=BATCH_AS_OF,
        sheet_roles=manifest["sheet_roles"],
    ).build()
    without_resend = ArchiveBuilder(
        seal_xls=str(SEAL_XLS), receipts=[str(MAIN_RECEIPTS)], current_xls=str(CURRENT_XLS),
        sealed_at=SEALED_AT, supplement_as_of=FINAL_AS_OF, batch_as_of=BATCH_AS_OF,
        sheet_roles=manifest["sheet_roles"],
    ).build()
    assert with_resend.ingestion["duplicates_ignored"] == 1
    assert without_resend.ingestion["duplicates_ignored"] == 0
    # 重发副本只影响收件台账统计与来源清单，不改变任何账册内容
    assert [row.to_dict() for row in with_resend.sealed.rows] == [
        row.to_dict() for row in without_resend.sealed.rows
    ]
    assert [row.to_dict() for row in with_resend.supplement.rows] == [
        row.to_dict() for row in without_resend.supplement.rows
    ]
    assert with_resend.sealed.total_amount == without_resend.sealed.total_amount
    assert with_resend.supplement.total_amount == without_resend.supplement.total_amount
    assert with_resend.bridge == without_resend.bridge
    assert with_resend.impact == without_resend.impact


# ------------------------------------------------------------- 渲染与 CLI

def test_render_all_outputs_are_reopenable(tmp_path: Path, result) -> None:
    rendered = render_all(result, str(tmp_path), {"seal_xls": str(SEAL_XLS)})
    names = set(rendered["written"])
    assert {"封存账.csv", "补发账.csv", "两期余额对账.csv", "影响清单.csv",
            "账册切换_封存与补发.xlsx", "账册切换核对台.html", "BUILD_MANIFEST.json"} <= names
    with open(tmp_path / "封存账.csv", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert any(row["locator"] == "甲页!第2行" and row["amount"] == "12000.0" for row in rows)
    with zipfile.ZipFile(tmp_path / "账册切换_封存与补发.xlsx") as archive:
        assert "xl/workbook.xml" in archive.namelist()
        sheet_xml = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "甲页!第2行" in sheet_xml
    html_text = (tmp_path / "账册切换核对台.html").read_text(encoding="utf-8")
    match = re.search(r'<script id="ledger-data" type="application/json">(.*?)</script>', html_text, re.S)
    assert match is not None
    embedded = json.loads(match.group(1).replace("<\\/", "</"))
    assert embedded["sealed"]["total_amount"] == 21800.0
    assert "封存账" in html_text and "补发账" in html_text
    try:
        import xlwt  # noqa: F401
    except ImportError:
        return
    xls_ledger = xlrd.open_workbook(str(tmp_path / "封存账.xls"))
    sheet = xls_ledger.sheet_by_index(0)
    assert sheet.cell_value(0, 4) == "原页!行定位"
    locators = [sheet.cell_value(rowx, 4) for rowx in range(1, sheet.nrows)]
    assert "甲页!第2行" in locators and "乙页!第2行" in locators


def test_cli_build_end_to_end(tmp_path: Path, manifest) -> None:
    outdir = tmp_path / "ledgers"
    exit_code = cli_main([
        "build",
        "--seal-xls", str(SEAL_XLS),
        "--current-xls", str(CURRENT_XLS),
        "--receipts", str(MAIN_RECEIPTS),
        "--manifest", str(MANIFEST),
        "--outdir", str(outdir),
    ])
    assert exit_code == 0
    manifest_data = json.loads((outdir / "BUILD_MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest_data["totals"]["sealed"] == 21800.0
    assert manifest_data["totals"]["supplement_current"] == 18400.0
    assert (outdir / "封存账.xlsx").exists()
    assert (outdir / "账册切换核对台.html").exists()


def test_unknown_page_ambiguous_same_doc_is_rejected_not_merged() -> None:
    """同名同号且不指定页/行时，引擎必须告警而不是任选一页合并。"""
    events = load_receipt_events([str(MAIN_RECEIPTS)]).events
    ambiguous = [
        event for event in events
        if event.kind == EventKind.SUPPLEMENT and event.doc_no == "CLM-2026-1127-0086"
        and event.event_id == "RCV-JIA-BACKDATED-R2-20261212"
    ]
    assert len(ambiguous) == 1
    event = ambiguous[0]
    event.page_id = ""
    event.sheet_name = ""
    event.row_number = None
    builder = ArchiveBuilder(
        seal_xls=str(SEAL_XLS), receipts=[event], sealed_at=SEALED_AT,
        supplement_as_of=FINAL_AS_OF,
    )
    builder.build()
    assert any("多页同名同号" in warning for warning in builder.warnings)


def test_row_only_same_row_across_pages_is_ambiguous() -> None:
    events = load_receipt_events([str(MAIN_RECEIPTS)]).events
    event = next(e for e in events if e.event_id == "RCV-JIA-BACKDATED-R2-20261212")
    event.page_id = ""
    event.sheet_name = ""
    # 保留行号 2：甲、乙两页第 2 行同号，不能凭行号任选一页
    builder = ArchiveBuilder(
        seal_xls=str(SEAL_XLS), receipts=[event], sealed_at=SEALED_AT,
        supplement_as_of=FINAL_AS_OF, batch_as_of=BATCH_AS_OF,
    )
    builder.build()
    assert any("只给出单据号" in warning and "拒绝跨页合并" in warning for warning in builder.warnings)


def test_xls_receipt_with_chinese_headers_matches_jsonl(tmp_path: Path) -> None:
    xlwt = pytest.importorskip("xlwt")
    source = load_receipt_events([str(MAIN_RECEIPTS)])
    headers = ["事件编号", "回执编号", "类型", "收到时间", "生效时间", "页", "行号",
               "单据名称", "单据编号", "账号", "金额", "金额方式", "签批人", "备注", "impact"]
    kind_cn = {"approve": "签批", "supplement": "补签", "withdraw": "撤回",
                "layout_adjust": "布局调整", "receipt_confirm": "收件确认", "note": "备注"}
    workbook = xlwt.Workbook(encoding="utf-8")
    worksheet = workbook.add_sheet("回执")
    for colx, header in enumerate(headers):
        worksheet.write(0, colx, header)
    for row_index, event in enumerate(source.events, start=1):
        values = [
            event.event_id, event.receipt_no, kind_cn.get(event.kind.value, event.kind.value),
            event.received_at.isoformat(sep=" "), event.effective_at.isoformat(sep=" "),
            event.page_id, event.row_number or "", event.doc_name, event.doc_no, event.account,
            event.amount if event.amount is not None else "", event.amount_mode, event.signer,
            event.reason, "true" if event.raw.get("impact") else "",
        ]
        for colx, value in enumerate(values):
            if isinstance(value, (int, float)):
                worksheet.write(row_index, colx, float(value))
            else:
                worksheet.write(row_index, colx, str(value))
    receipt_xls = tmp_path / "回执事件.xls"
    workbook.save(str(receipt_xls))

    builder = ArchiveBuilder(
        seal_xls=str(SEAL_XLS), receipts=[str(receipt_xls)], current_xls=str(CURRENT_XLS),
        sealed_at=SEALED_AT, supplement_as_of=FINAL_AS_OF, batch_as_of=BATCH_AS_OF,
        sheet_roles={"甲页": "甲", "乙页": "乙"},
    )
    result = builder.build()
    assert result.sealed.total_amount == pytest.approx(21800.0)
    assert result.recomputed_seal_total == pytest.approx(25200.0)
    assert result.supplement_batch.total_amount == pytest.approx(33800.0)
    assert result.supplement.total_amount == pytest.approx(18400.0)
    yi = next(item for item in result.invariants if item.page_id == "yi")
    assert yi.confirmed_receipt_count == 1 and yi.account == "62220211090099"
    assert len(result.impact) == 2
