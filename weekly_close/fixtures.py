"""Build the canonical supplier-weekly scenario as real legacy ``.xls`` files.

The scenario encodes every clause of the task brief with concrete data:

* three suppliers (``ALPHA``, ``BETA``, ``GAMMA``);
* ALPHA's signed weekly v1 covers Monday (A/B/D) and Tuesday (C/E) with two
  page-segment boundaries and a tail total carrying a transaction-like string;
* ALPHA's signed complete Monday-only v2 makes A disappear, changes B's value
  and adds N, while Tuesday's C remains governed by the original Tuesday scope;
* BETA's region-R3 supplement is only a blank first page without complete
  coverage proof and must be rejected without reversing BETA's R3 accounts;
* GAMMA's signed detail update merges a correction for G-01 without replacing
  the whole day;
* re-upload of the ALPHA v2 bytes is a duplicate and changes nothing.

Every signed full/detail workbook carries a SHA-256 digest over its canonical
record lines so the reader can independently verify the signature content.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .biffwriter import XlsWorkbookWriter
from .model import CANONICAL_FIELD_ORDER, canonical_record_digest

FULL_HEADER = ["记录号", "服务日", "区域", "品名", "数量", "金额", "备注"]
FULL_FIELDS = ["record_id", "service_day", "region", "item", "quantity", "amount", "remark"]

DETAIL_HEADER = ["记录号", "服务日", "区域", "品名", "数量", "金额", "操作", "备注"]
DETAIL_FIELDS = ["record_id", "service_day", "region", "item", "quantity", "amount", "op", "remark"]

MON = "2026-12-07"
TUE = "2026-12-08"


@dataclass
class BlockSpec:
    marker: str | None
    records: list[dict[str, Any]]
    header: Sequence[str] = tuple(FULL_HEADER)
    fields: Sequence[str] = tuple(FULL_FIELDS)


@dataclass
class ReportSpec:
    sheet_name: str
    title: str
    meta: list[tuple[str, str]]
    blocks: list[BlockSpec]
    tail: list[Any] | None = None
    tail_header_width: int = 7
    signer: str | None = "周签"


def render_record_row(record: dict[str, Any], header: Sequence[str],
                      fields: Sequence[str]) -> list[Any]:
    row: list[Any] = []
    for field_name in fields:
        value = record.get(field_name, "")
        if value is None:
            value = ""
        row.append(value)
    # Keep the row width aligned with the displayed header even if fields differ.
    while len(row) < len(header):
        row.append("")
    return row[: len(header)]


def build_report_workbook(spec: ReportSpec) -> bytes:
    all_records = [record for block in spec.blocks for record in block.records]
    digest = canonical_record_digest(
        [{field: record.get(field, "") for field in CANONICAL_FIELD_ORDER} for record in all_records]
    )

    meta = list(spec.meta)
    if spec.signer and not any(key == "签署人" for key, _ in meta):
        meta.append(("签署人", spec.signer))
    meta.append(("签署摘要", digest))

    grid: list[list[Any]] = [[spec.title]]
    for key, value in meta:
        grid.append([f"{key}：{value}"])

    for block in spec.blocks:
        if block.marker:
            grid.append([block.marker])
        grid.append(list(block.header))
        for record in block.records:
            grid.append(render_record_row(record, block.header, block.fields))

    if spec.tail is not None:
        tail = list(spec.tail)
        while len(tail) < spec.tail_header_width:
            tail.append("")
        grid.append(tail[: spec.tail_header_width])

    writer = XlsWorkbookWriter()
    writer.add_sheet(spec.sheet_name, grid)
    return writer.to_bytes()


def write_report(path: str | Path, spec: ReportSpec) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_report_workbook(spec))
    return path


def alpha_weekly_v1() -> ReportSpec:
    mon_records = [
        {"record_id": "ALPHA-A-001", "service_day": MON, "region": "R1",
         "item": "甲料", "quantity": 5, "amount": 500, "remark": ""},
        {"record_id": "ALPHA-B-002", "service_day": MON, "region": "R1",
         "item": "乙料", "quantity": 10, "amount": 1000, "remark": ""},
        {"record_id": "ALPHA-D-004", "service_day": MON, "region": "R1",
         "item": "丁料", "quantity": 3, "amount": 300, "remark": ""},
    ]
    tue_records = [
        {"record_id": "ALPHA-C-003", "service_day": TUE, "region": "R2",
         "item": "丙料", "quantity": 7, "amount": 700, "remark": ""},
        {"record_id": "ALPHA-E-005", "service_day": TUE, "region": "R2",
         "item": "戊料", "quantity": 2, "amount": 200, "remark": ""},
    ]
    return ReportSpec(
        sheet_name="ALPHA周报W1",
        title="ALPHA 供应方周报（全量）",
        meta=[
            ("供应方", "ALPHA"),
            ("报告类型", "全量周报"),
            ("版次", "v1"),
            ("批次", "BATCH-ALPHA-W1-20261208"),
            ("覆盖服务日", f"{MON}至{TUE}"),
            ("总页数", "2"),
        ],
        blocks=[
            BlockSpec(
                marker="【页段 P1/共2页】覆盖服务日：2026-12-07；页段边界：起始行 11，结束行 14",
                records=mon_records,
            ),
            BlockSpec(
                marker="【页段 P2/共2页】覆盖服务日：2026-12-08；页段边界：起始行 16，结束行 18",
                records=tue_records,
            ),
        ],
        tail=["尾部总计", "", "", "", 27, 2700, "TXN-20261208-TAIL-0007"],
        signer="周签",
    )


def alpha_monday_v2() -> ReportSpec:
    mon_records = [
        {"record_id": "ALPHA-B-002", "service_day": MON, "region": "R1",
         "item": "乙料", "quantity": 12, "amount": 1200, "remark": ""},
        {"record_id": "ALPHA-D-004", "service_day": MON, "region": "R1",
         "item": "丁料", "quantity": 3, "amount": 300, "remark": ""},
        {"record_id": "ALPHA-N-009", "service_day": MON, "region": "R1",
         "item": "新料", "quantity": 2, "amount": 200, "remark": "周一新版新增"},
    ]
    return ReportSpec(
        sheet_name="ALPHA周一新版v2",
        title="ALPHA 周一服务日补报（签明完整新版）",
        meta=[
            ("供应方", "ALPHA"),
            ("报告类型", "全量"),
            ("版次", "v2"),
            ("批次", "BATCH-ALPHA-MON-V2-20261210"),
            ("覆盖服务日", MON),
            ("总页数", "1"),
        ],
        blocks=[
            BlockSpec(
                marker="【页段 P1/共1页】覆盖服务日：2026-12-07；页段边界：起始行 10，结束行 13",
                records=mon_records,
            ),
        ],
        tail=["尾部总计", "", "", "", 17, 1700, "TXN-20261207-V2-TAIL-0002"],
        signer="周签",
    )


def beta_weekly_v1() -> ReportSpec:
    mon_records = [
        {"record_id": "BETA-M-01", "service_day": MON, "region": "R1",
         "item": "螺栓", "quantity": 100, "amount": 1000, "remark": ""},
        {"record_id": "BETA-M-02", "service_day": MON, "region": "R1",
         "item": "螺母", "quantity": 200, "amount": 400, "remark": ""},
    ]
    tue_r3_records = [
        {"record_id": "BETA-R3-01", "service_day": TUE, "region": "R3",
         "item": "垫片", "quantity": 50, "amount": 250, "remark": ""},
        {"record_id": "BETA-R3-02", "service_day": TUE, "region": "R3",
         "item": "弹簧", "quantity": 30, "amount": 300, "remark": ""},
    ]
    return ReportSpec(
        sheet_name="BETA周报W1",
        title="BETA 供应方周报（全量）",
        meta=[
            ("供应方", "BETA"),
            ("报告类型", "全量周报"),
            ("版次", "v1"),
            ("批次", "BATCH-BETA-W1-20261208"),
            ("覆盖服务日", f"{MON}至{TUE}"),
            ("总页数", "2"),
        ],
        blocks=[
            BlockSpec(
                marker="【页段 P1/共2页】覆盖服务日：2026-12-07；页段边界：起始行 10，结束行 12",
                records=mon_records,
            ),
            BlockSpec(
                marker="【页段 P2/共2页】覆盖服务日：2026-12-08；页段边界：起始行 14，结束行 16",
                records=tue_r3_records,
            ),
        ],
        tail=["尾部总计", "", "", "", 380, 1950, "TXN-20261208-BETA-TAIL-0003"],
        signer="李签",
    )


def beta_r3_blank_supplement() -> bytes:
    """The region-R3 supplementary workbook: only a blank first page, no proof."""
    grid = [
        ["BETA 区域R3 补送周报（第一页空白）"],
        ["供应方：BETA"],
        ["区域：R3"],
        ["报告类型：全量补送"],
        ["版次：v2"],
        ["批次：BATCH-BETA-R3-BLANK-20261210"],
        ["覆盖服务日：2026-12-08"],
        ["总页数：2"],
        ["【第1页/共2页】"],
        [],
    ]
    writer = XlsWorkbookWriter()
    writer.add_sheet("R3补送空白页", grid)
    return writer.to_bytes()


def gamma_weekly_v1() -> ReportSpec:
    mon_records = [
        {"record_id": "GAMMA-M-01", "service_day": MON, "region": "R1",
         "item": "铜件", "quantity": 4, "amount": 400, "remark": ""},
    ]
    tue_records = [
        {"record_id": "GAMMA-G-01", "service_day": TUE, "region": "R1",
         "item": "铝件", "quantity": 8, "amount": 800, "remark": "原价"},
        {"record_id": "GAMMA-G-02", "service_day": TUE, "region": "R1",
         "item": "钢件", "quantity": 1, "amount": 50, "remark": ""},
    ]
    return ReportSpec(
        sheet_name="GAMMA周报W1",
        title="GAMMA 供应方周报（全量）",
        meta=[
            ("供应方", "GAMMA"),
            ("报告类型", "全量周报"),
            ("版次", "v1"),
            ("批次", "BATCH-GAMMA-W1-20261208"),
            ("覆盖服务日", f"{MON}至{TUE}"),
            ("总页数", "2"),
        ],
        blocks=[
            BlockSpec(
                marker="【页段 P1/共2页】覆盖服务日：2026-12-07；页段边界：起始行 10，结束行 10",
                records=mon_records,
            ),
            BlockSpec(
                marker="【页段 P2/共2页】覆盖服务日：2026-12-08；页段边界：起始行 12，结束行 14",
                records=tue_records,
            ),
        ],
        tail=["尾部总计", "", "", "", 13, 1250, "TXN-20261208-GAMMA-TAIL-0004"],
        signer="赵签",
    )


def gamma_tue_detail_v2() -> ReportSpec:
    detail_records = [
        {"record_id": "GAMMA-G-01", "service_day": TUE, "region": "R1",
         "item": "铝件", "quantity": 9, "amount": 900, "op": "更正", "remark": "单价调整"},
    ]
    return ReportSpec(
        sheet_name="GAMMA周二明细v2",
        title="GAMMA 周二更新明细（签明）",
        meta=[
            ("供应方", "GAMMA"),
            ("报告类型", "更新明细"),
            ("版次", "v2"),
            ("父版次", "v1"),
            ("批次", "BATCH-GAMMA-TUE-D01-20261210"),
            ("覆盖服务日", TUE),
        ],
        blocks=[
            BlockSpec(
                marker=None,
                records=detail_records,
                header=DETAIL_HEADER,
                fields=DETAIL_FIELDS,
            ),
        ],
        tail=None,
        signer="赵签",
    )


@dataclass
class CanonicalScenario:
    workdir: Path
    inbox: Path
    alpha_w1: Path
    alpha_mon_v2: Path
    beta_w1: Path
    beta_r3_blank: Path
    gamma_w1: Path
    gamma_detail: Path

    def all_files(self) -> list[Path]:
        return [self.alpha_w1, self.alpha_mon_v2, self.beta_w1,
                self.beta_r3_blank, self.gamma_w1, self.gamma_detail]


def build_canonical_workspace(workdir: str | Path) -> CanonicalScenario:
    workdir = Path(workdir)
    inbox = workdir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    alpha_w1 = write_report(inbox / "ALPHA_weekly_20261207_v1.xls", alpha_weekly_v1())
    alpha_mon_v2 = write_report(inbox / "ALPHA_mon_20261207_v2_signed.xls", alpha_monday_v2())
    beta_w1 = write_report(inbox / "BETA_weekly_20261207_v1.xls", beta_weekly_v1())
    beta_r3_blank = inbox / "BETA_R3_supplement_blank_first_page.xls"
    beta_r3_blank.write_bytes(beta_r3_blank_supplement())
    gamma_w1 = write_report(inbox / "GAMMA_weekly_20261207_v1.xls", gamma_weekly_v1())
    gamma_detail = write_report(inbox / "GAMMA_tue_detail_20261208_v2.xls", gamma_tue_detail_v2())

    return CanonicalScenario(
        workdir=workdir, inbox=inbox, alpha_w1=alpha_w1, alpha_mon_v2=alpha_mon_v2,
        beta_w1=beta_w1, beta_r3_blank=beta_r3_blank, gamma_w1=gamma_w1,
        gamma_detail=gamma_detail,
    )
