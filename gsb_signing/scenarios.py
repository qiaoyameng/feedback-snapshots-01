"""任务书情景数据：初版发行、两份晚更正、收班撤回待核、主册追加、十万档基准。

所有数字都由 :mod:`gsb_signing.domain` 的同一套规则算出，情景层只负责
提供带稳定身份与版本链的记录。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from .domain import (
    CorrectionRecord,
    PaperRecord,
    QualVersion,
    ScopePolicyRow,
    SignVersion,
    ConflictClaim,
    QUAL_ACTIVE,
    QUAL_WITHDRAWN,
    QUAL_RANGE_SUPERSEDED,
    QUAL_DRAFT,
    SIGN_SIGNED,
    ROW_COPY_DUPLICATE,
)

MONTHS_Q1 = ["2026-01", "2026-02", "2026-03"]
MONTHS_Q1_APR = MONTHS_Q1 + ["2026-04"]

REL_R1 = "REL-2026-R1"
REL_R2_MOVE = "REL-2026-R2-MOVE"
REL_R2_SCOPE = "REL-2026-R2-SCOPE"
REL_R3_PENDING = "REL-2026-R3-PENDING"
REL_MASTER = "REL-2026-MASTER-APPEND"

IDEM_MOVE = "IDEM-CORR-GZ-2026-001"
IDEM_SCOPE = "IDEM-CORR-GZ-2026-002"
IDEM_EXIT_FEB = "IDEM-APPR-TC-2026-002"
IDEM_SHIFT_WD = "IDEM-WD-SHIFT-2026-003"
IDEM_APPEND_APR = "IDEM-APPEND-2026-04"


@dataclass
class CaseBundle:
    case_id: str
    title: str
    release_id: str
    release_label: str
    months: list[str]
    quals: list[QualVersion] = field(default_factory=list)
    signs: list[SignVersion] = field(default_factory=list)
    corrections: list[CorrectionRecord] = field(default_factory=list)
    papers: list[PaperRecord] = field(default_factory=list)
    scope_policies: list[ScopePolicyRow] = field(default_factory=list)
    conflicts: list[ConflictClaim] = field(default_factory=list)
    previous: dict[str, Any] | None = None
    artifact_name: str = ""
    cache_name: str = ""
    summary_banner: str = ""


def base_scope_policies() -> list[ScopePolicyRow]:
    return [
        ScopePolicyRow("SCOPE-HQ", "总部", 1, "批准字〔2026〕范围第001号", "有效", "跨部门签收最高优先范围"),
        ScopePolicyRow("SCOPE-EAST", "华东区域", 2, "批准字〔2026〕范围第001号", "有效", "区域级批准范围"),
        ScopePolicyRow("SCOPE-WEST", "华西区域", 3, "批准字〔2026〕范围第001号", "有效", "区域级批准范围"),
        ScopePolicyRow("SCOPE-DEPT-E1", "华东渠道一部", 4, "批准字〔2026〕范围第002号", "有效", "部门级签收范围"),
        ScopePolicyRow("SCOPE-DEPT-W2", "华西直销二部", 5, "批准字〔2026〕范围第002号", "有效", "部门级跨部门签收范围"),
    ]


_Q1_CROSS_CHAIN = (
    ("SCOPE-EAST", 2),
    ("SCOPE-WEST", 3),
    ("SCOPE-DEPT-E1", 4),
    ("SCOPE-DEPT-W2", 5),
)
_WEST_CHAIN = (("SCOPE-WEST", 3), ("SCOPE-DEPT-W2", 5))
_EAST_CHAIN = (("SCOPE-EAST", 2), ("SCOPE-DEPT-E1", 4))


def _r1_quals() -> list[QualVersion]:
    return [
        QualVersion(
            qual_id="QUAL-JAN-001", version=1, month="2026-01",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_ACTIVE,
            range_revision="RANGE-V1", approved_scopes=_Q1_CROSS_CHAIN,
            valid_from="2026-01-01", valid_to="2026-03-31",
            evidence="批准字〔2026〕第011号；签发证据 EVID-ISS-0001",
            release_id=REL_R1,
            note="一月已签资格；批准华东主签并允许华西跨部门签收",
        ),
        QualVersion(
            qual_id="QUAL-JAN-002", version=1, month="2026-01",
            scope_code="SCOPE-WEST", group="直销二组", status=QUAL_ACTIVE,
            range_revision="RANGE-V1", approved_scopes=_WEST_CHAIN,
            valid_from="2026-01-01", valid_to="2026-03-31",
            evidence="批准字〔2026〕第012号；签发证据 EVID-ISS-0002",
            release_id=REL_R1,
            note="一月有资格但无人签约",
        ),
        QualVersion(
            qual_id="QUAL-FEB-001", version=1, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_ACTIVE,
            range_revision="RANGE-V1", approved_scopes=_EAST_CHAIN,
            valid_from="2026-02-01", valid_to="2026-02-28",
            evidence="批准字〔2026〕第013号；签发证据 EVID-ISS-0003",
            release_id=REL_R1,
            note="二月原资格，初版时无人签约",
        ),
    ]


def _r1_signs() -> list[SignVersion]:
    return [
        SignVersion(
            sign_id="SIGN-0001", version=1, qual_id="QUAL-JAN-001", qual_version=1,
            sign_date="2026-01-18", attrib_month="2026-01",
            scope_code="SCOPE-DEPT-E1", region="华东区域", dept="渠道一部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-0001", release_id=REL_R1,
            note="华东主签；纸件 PAPER-SIGN-0001 载明原归属一月",
        ),
        SignVersion(
            sign_id="SIGN-0002", version=1, qual_id="QUAL-JAN-001", qual_version=1,
            sign_date="2026-01-22", attrib_month="2026-01",
            scope_code="SCOPE-DEPT-W2", region="华西区域", dept="直销二部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-0002", release_id=REL_R1,
            note="同一资格的跨部门签收；按批准优先级仅占一个名额",
        ),
    ]


def _r1_corrections() -> list[CorrectionRecord]:
    return [
        CorrectionRecord(
            event_id="EVT-R1-INITIAL", kind="initial_issuance", idem_key="IDEM-R1-INITIAL",
            target_ids=("QUAL-JAN-001", "QUAL-JAN-002", "QUAL-FEB-001", "SIGN-0001", "SIGN-0002"),
            version_change="初版发行：一月 1/2，二月 0/1，三月无可用资格",
            approval_state="issued", occurred_at="2026-02-06", release_id=REL_R1,
            result="初版正式发行", enters_official_page=True,
            detail="签约工作簿第一次发行；纸件 PAPER-SUM-R1 同步签发",
        ),
    ]


def _r1_papers(*, superseded: bool = False) -> list[PaperRecord]:
    summary_state = "被新版替代·原件留存可查" if superseded else "现行有效"
    return [
        PaperRecord(
            paper_id="PAPER-SUM-R1", paper_type="summary", release_id=REL_R1,
            issued_at="2026-02-06",
            target_ids=("2026-01", "2026-02", "2026-03"),
            snapshot={"2026-01": "1/2", "2026-02": "0/1", "2026-03": "—（无可用资格）"},
            values_text="一月达成 1/2（SIGN-0001、SIGN-0002 同属 QUAL-JAN-001，去重后 1 个签约名额）；"
                        "二月达成 0/1（QUAL-FEB-001 无人签约）；三月完全没有可用资格，独立状态无从统计",
            scope_months="2026-01、2026-02、2026-03",
            valid_dates="业务数据期 2026-01-01 至 2026-03-31；纸件签发日 2026-02-06",
            range_revision="RANGE-V1", state=summary_state,
            lookup_hint="签发台账按纸件编号回查；原值与有效范围永久留存，不随更正改写",
        ),
        PaperRecord(
            paper_id="PAPER-SIGN-0001", paper_type="signing", release_id=REL_R1,
            issued_at="2026-01-18", target_ids=("SIGN-0001", "QUAL-JAN-001@v1"),
            snapshot={"SIGN-0001@v1": "归属 2026-01 / QUAL-JAN-001@v1 / 华东渠道一部"},
            values_text="签约纸件原值：SIGN-0001 于 2026-01-18 签订，有效范围为 2026 年 1 月业务月、华东批准范围",
            scope_months="2026-01",
            valid_dates="签订日 2026-01-18；该版本有效范围随 R1 发行锁定",
            range_revision="RANGE-V1",
            state="原件留存可查（对应 v1 原值）",
            lookup_hint="更正迁移后仍可凭 SIGN-0001 稳定身份与纸件编号回查 v1 原值",
        ),
        PaperRecord(
            paper_id="PAPER-SIGN-0002", paper_type="signing", release_id=REL_R1,
            issued_at="2026-01-22", target_ids=("SIGN-0002", "QUAL-JAN-001@v1"),
            snapshot={"SIGN-0002@v1": "跨部门签收 / 归属 2026-01 / 华西直销二部"},
            values_text="跨部门签收纸件原值：华西直销二部对 QUAL-JAN-001 的签收，按优先级不另占名额",
            scope_months="2026-01",
            valid_dates="签收日 2026-01-22；有效范围随 R1 发行锁定",
            range_revision="RANGE-V1",
            state="原件留存可查（对应 v1 原值）",
            lookup_hint="跨部门签收与优先级消解记录见「范围优先级」「有效参与行」",
        ),
    ]


def build_case_r1() -> CaseBundle:
    return CaseBundle(
        case_id="CASE-R1-INITIAL",
        title="初版发行：一月 1/2、二月 0/1、三月无从统计",
        release_id=REL_R1,
        release_label="R1 初版发行",
        months=list(MONTHS_Q1),
        quals=_r1_quals(),
        signs=_r1_signs(),
        corrections=_r1_corrections(),
        papers=_r1_papers(superseded=False),
        scope_policies=base_scope_policies(),
        artifact_name="GSB62969_case1_initial_R1.xlsx",
        cache_name="cache_R1-initial.json",
        summary_banner="初版正式发行：首次打开与离线缓存均指向同一组当前有效参与行",
    )


def _r2_move_additions() -> tuple[list[QualVersion], list[SignVersion], list[CorrectionRecord], list[PaperRecord]]:
    quals = [
        QualVersion(
            qual_id="QUAL-JAN-001", version=2, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_ACTIVE,
            range_revision="RANGE-V1", approved_scopes=_Q1_CROSS_CHAIN,
            valid_from="2026-03-12", valid_to=None,
            evidence="批准字〔2026〕第011号；更正单 GZ-2026-001",
            release_id=REL_R2_MOVE, correction_id="CORR-MOVE-001", idem_key=IDEM_MOVE,
            note="晚更正 A（迁走签约）：经批准将该资格业务月由一月更正到二月；v1 留存可追",
        ),
        QualVersion(
            qual_id="QUAL-FEB-001", version=2, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_WITHDRAWN,
            range_revision="RANGE-V1", approved_scopes=_EAST_CHAIN,
            valid_from="2026-03-15", valid_to="2026-03-15",
            evidence="批准字〔2026〕第013号；退出批准 TC-2026-002",
            release_id=REL_R2_MOVE, correction_id="APPR-EXIT-FEB-001", idem_key=IDEM_EXIT_FEB,
            note="二月原资格另经批准退出；自 R2 起不占分母，v1 与 R1 纸件保留原值",
        ),
    ]
    signs = [
        SignVersion(
            sign_id="SIGN-0001", version=2, qual_id="QUAL-JAN-001", qual_version=2,
            sign_date="2026-01-18", attrib_month="2026-02",
            scope_code="SCOPE-DEPT-E1", region="华东区域", dept="渠道一部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-0001",
            release_id=REL_R2_MOVE, correction_id="CORR-MOVE-001", idem_key=IDEM_MOVE,
            note="更正 A：签约有效版本迁移归属二月；原始签订日不变，v1 可追原记录",
        ),
        SignVersion(
            sign_id="SIGN-0002", version=2, qual_id="QUAL-JAN-001", qual_version=2,
            sign_date="2026-01-22", attrib_month="2026-02",
            scope_code="SCOPE-DEPT-W2", region="华西区域", dept="直销二部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-0002",
            release_id=REL_R2_MOVE, correction_id="CORR-MOVE-001", idem_key=IDEM_MOVE,
            note="随资格更正一并归入二月；跨部门签收仍只占一个名额",
        ),
        SignVersion(
            sign_id="SIGN-0001", version=1, qual_id="QUAL-JAN-001", qual_version=1,
            sign_date="2026-01-18", attrib_month="2026-01",
            scope_code="SCOPE-DEPT-E1", region="华东区域", dept="渠道一部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-0001",
            release_id=REL_R1, row_kind=ROW_COPY_DUPLICATE, copy_of="SIGN-0001@v1",
            note="复制粘贴产生的重复副本行（与原 v1 同身份同版本）；规范汇总剔除，防止两月重复计",
        ),
        SignVersion(
            sign_id="SIGN-VOID-001", version=1, qual_id="QUAL-JAN-002", qual_version=1,
            sign_date="2026-03-10", attrib_month="2026-01",
            scope_code="SCOPE-DEPT-W2", region="华西区域", dept="直销二部",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-VOID-001",
            release_id=REL_R2_MOVE, correction_id="VOID-JAN-002-001",
            idem_key="IDEM-VOID-ZF-2026-004",
            note="一月资格 QUAL-JAN-002 的迟来签约（R2 时间线内补录）；原始 v1 记录与纸件保留",
        ),
        SignVersion(
            sign_id="SIGN-VOID-001", version=2, qual_id="QUAL-JAN-002", qual_version=1,
            sign_date="2026-03-10", attrib_month="2026-01",
            scope_code="SCOPE-DEPT-W2", region="华西区域", dept="直销二部",
            status="voided", paper_doc="PAPER-SIGN-VOID-001",
            release_id=REL_R2_MOVE, correction_id="VOID-JAN-002-001",
            idem_key="IDEM-VOID-ZF-2026-004",
            note="经作废批准 ZF-2026-004 作废；当前有效版状态为已作废，不占分子；v1 原记录可追",
        ),
    ]
    corrections = [
        CorrectionRecord(
            event_id="CORR-MOVE-001", kind="move_signing", idem_key=IDEM_MOVE,
            target_ids=("QUAL-JAN-001", "SIGN-0001", "SIGN-0002"),
            version_change="QUAL-JAN-001 v1→v2（业务月 2026-01→2026-02）；SIGN-0001/0002 各追加 v2 有效版",
            approval_state="issued", occurred_at="2026-03-12", release_id=REL_R2_MOVE,
            result="追加新版本，稳定身份与件数不变", enters_official_page=True,
            detail="两份晚更正之一：迁走签约。更正后一月 0/1、二月 1/1",
        ),
        CorrectionRecord(
            event_id="CORR-MOVE-001-RESEND", kind="resend", idem_key=IDEM_MOVE,
            target_ids=("CORR-MOVE-001",),
            version_change="同一更正单重发一次",
            approval_state="issued", occurred_at="2026-03-12", release_id=REL_R2_MOVE,
            resend_count=1, result="幂等忽略：不增件、不追加版本、不重复计数", enters_official_page=False,
            detail="更正重发不会增件；幂等键保证重发与复制副本都不能产生第二个参与行",
        ),
        CorrectionRecord(
            event_id="APPR-EXIT-FEB-001", kind="approve_exit", idem_key=IDEM_EXIT_FEB,
            target_ids=("QUAL-FEB-001",),
            version_change="QUAL-FEB-001 v1→v2（状态：已批准退出）",
            approval_state="issued", occurred_at="2026-03-15", release_id=REL_R2_MOVE,
            result="二月原资格退出分母，历史版本与纸件保留", enters_official_page=True,
            detail="二月原资格另经批准退出（TC-2026-002）",
        ),
        CorrectionRecord(
            event_id="COPY-DUP-INCIDENT", kind="copy_duplicate_removed", idem_key="IDEM-COPY-SIGN-0001-V1",
            target_ids=("SIGN-0001",),
            version_change="复制出的 SIGN-0001@v1 副本行标记 row_kind=copy_duplicate",
            approval_state="issued", occurred_at="2026-03-16", release_id=REL_R2_MOVE,
            result="副本保留在明细供排查，但不进入有效参与行", enters_official_page=False,
            detail="修复“复制后两个业务月都计它”：汇总只认稳定身份的当前有效版本",
        ),
        CorrectionRecord(
            event_id="VOID-JAN-002-001", kind="void_signing", idem_key="IDEM-VOID-ZF-2026-004",
            target_ids=("SIGN-VOID-001", "QUAL-JAN-002"),
            version_change="SIGN-VOID-001 v1（原签）保留，追加 v2 状态=已作废（作废批准 ZF-2026-004，2026-03-17）",
            approval_state="issued", occurred_at="2026-03-17", release_id=REL_R2_MOVE,
            result="作废不删除原记录与纸件；该签约当前有效版不占分子，一月仍 0/1", enters_official_page=True,
            detail="作废可追原记录：凭稳定身份 SIGN-VOID-001 与纸件 PAPER-SIGN-VOID-001 回查 v1 原值与有效范围",
        ),
    ]
    papers = [
        PaperRecord(
            paper_id="PAPER-SUM-R2M", paper_type="summary", release_id=REL_R2_MOVE,
            issued_at="2026-03-18",
            target_ids=("2026-01", "2026-02", "2026-03"),
            snapshot={"2026-01": "0/1", "2026-02": "1/1", "2026-03": "—（无可用资格）"},
            values_text="更正 A 发行汇总：一月仅剩 QUAL-JAN-002（其补录签约 SIGN-VOID-001 已批准作废），0/1；"
                        "二月 QUAL-JAN-001 迁入且已签，QUAL-FEB-001 已批准退出，1/1；三月仍无可用资格",
            scope_months="2026-01、2026-02、2026-03",
            valid_dates="R2-MOVE 自 2026-03-18 发行生效；R1 纸件原值与有效范围继续可回查",
            range_revision="RANGE-V1", state="现行有效",
            lookup_hint="与 cache_R2-move.json 及「对账」页三方一致",
        ),
        PaperRecord(
            paper_id="PAPER-SIGN-VOID-001", paper_type="signing", release_id=REL_R2_MOVE,
            issued_at="2026-03-10", target_ids=("SIGN-VOID-001@v1", "QUAL-JAN-002@v1"),
            snapshot={"SIGN-VOID-001@v1": "原签 2026-03-10 / 归属 2026-01 / QUAL-JAN-002 / 华西直销二部；2026-03-17 经 ZF-2026-004 作废"},
            values_text="作废签约纸件原值：原签订内容、金额与一月业务月有效范围保留；作废后以 v2 状态为准，原记录可追",
            scope_months="2026-01",
            valid_dates="原签 2026-03-10；作废批准 2026-03-17（ZF-2026-004）",
            range_revision="RANGE-V1", state="已作废·原件留存可查",
            lookup_hint="「签约明细」同时保留 v1（已签）与 v2（已作废），「版本与更正」记载作废单",
        ),
    ]
    return quals, signs, corrections, papers


def build_case_r2_move() -> CaseBundle:
    r1 = build_case_r1()
    quals_add, signs_add, corr_add, papers_add = _r2_move_additions()
    r1.papers = _r1_papers(superseded=True)
    bundle = CaseBundle(
        case_id="CASE-R2-MOVE",
        title="晚更正 A（迁走签约）：新版一月 0/1、二月 1/1",
        release_id=REL_R2_MOVE,
        release_label="R2-MOVE 更正迁移版（正式发行）",
        months=list(MONTHS_Q1),
        quals=r1.quals + quals_add,
        signs=r1.signs + signs_add,
        corrections=r1.corrections + corr_add,
        papers=r1.papers + papers_add,
        scope_policies=base_scope_policies(),
        artifact_name="GSB62969_case2_correction_move_R2A.xlsx",
        cache_name="cache_R2-move.json",
        summary_banner="更正重发幂等不增件；复制副本已剔除；缓存与汇总指向同一版有效参与行",
    )
    return bundle


def _r2_scope_additions() -> tuple[list[QualVersion], list[SignVersion], list[CorrectionRecord], list[PaperRecord]]:
    quals = [
        QualVersion(
            qual_id="QUAL-JAN-001", version=2, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_DRAFT,
            range_revision="RANGE-V2-DRAFT", approved_scopes=_Q1_CROSS_CHAIN,
            valid_from="2026-03-10", release_id=REL_R2_SCOPE,
            correction_id="CORR-SCOPE-002-DRAFT", idem_key="IDEM-CORR-SCOPE-002-DRAFT",
            note="草稿中间态：只改范围归属、未处理旧二月范围；若误发会得到二月 1/2 的错误中间值",
        ),
        QualVersion(
            qual_id="QUAL-JAN-001", version=3, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_ACTIVE,
            range_revision="RANGE-V2", approved_scopes=_Q1_CROSS_CHAIN,
            valid_from="2026-03-12",
            evidence="批准字〔2026〕第011号；范围更正单 GZ-2026-002；新版分母范围 RANGE-V2",
            release_id=REL_R2_SCOPE, correction_id="CORR-SCOPE-002", idem_key=IDEM_SCOPE,
            note="晚更正 B（更改本次签约对新版分母适用的资格范围）：签约记录不迁移，"
                 "仅资格适用范围修订到 RANGE-V2 并归入二月分母",
        ),
        QualVersion(
            qual_id="QUAL-FEB-001", version=2, month="2026-02",
            scope_code="SCOPE-EAST", group="渠道一组", status=QUAL_RANGE_SUPERSEDED,
            range_revision="RANGE-V1", approved_scopes=_EAST_CHAIN,
            valid_from="2026-02-01", valid_to="2026-03-12",
            evidence="批准字〔2026〕第013号；范围更正单 GZ-2026-002",
            release_id=REL_R2_SCOPE, correction_id="CORR-SCOPE-002", idem_key=IDEM_SCOPE,
            note="新版二月分母范围 RANGE-V2 未延续 RANGE-V1 下的原二月资格；按范围修订退出新版分母",
        ),
    ]
    corrections = [
        CorrectionRecord(
            event_id="CORR-SCOPE-002-DRAFT", kind="amend_scope_range",
            idem_key="IDEM-CORR-SCOPE-002-DRAFT",
            target_ids=("QUAL-JAN-001",),
            version_change="拟把 QUAL-JAN-001 适用范围改到二月（草稿 v2，未批准）",
            approval_state="draft", occurred_at="2026-03-10", release_id=REL_R2_SCOPE,
            result="草稿中间态，不生成正式版本、不进入正式页", enters_official_page=False,
            detail="中间状态若写入正式页会得到 一月0/1、二月1/2 的错误结果；正式页只收录批准后的 RANGE-V2",
        ),
        CorrectionRecord(
            event_id="CORR-SCOPE-002", kind="amend_scope_range", idem_key=IDEM_SCOPE,
            target_ids=("QUAL-JAN-001", "QUAL-FEB-001", "SIGN-0001", "SIGN-0002"),
            version_change="QUAL-JAN-001 v1→v3（RANGE-V2，适用范围归二月）；QUAL-FEB-001 v1→v2（旧范围被替代）；"
                           "SIGN-0001/0002 保持 v1 不重发",
            approval_state="issued", occurred_at="2026-03-12", release_id=REL_R2_SCOPE,
            result="仅更改签约对新版分母适用的资格范围，单独使月率正确", enters_official_page=True,
            detail="两份晚更正之一：范围更正路径。签约原始月（一月）与纸件不变，计入月由有效资格范围决定",
        ),
        CorrectionRecord(
            event_id="CORR-SCOPE-002-RESEND", kind="resend", idem_key=IDEM_SCOPE,
            target_ids=("CORR-SCOPE-002",),
            version_change="同一范围更正单重发一次",
            approval_state="issued", occurred_at="2026-03-12", release_id=REL_R2_SCOPE,
            resend_count=1, result="幂等忽略：不增件", enters_official_page=False,
            detail="更正重发不会增件",
        ),
    ]
    papers = [
        PaperRecord(
            paper_id="PAPER-SUM-R2S", paper_type="summary", release_id=REL_R2_SCOPE,
            issued_at="2026-03-18",
            target_ids=("2026-01", "2026-02", "2026-03"),
            snapshot={"2026-01": "0/1", "2026-02": "1/1", "2026-03": "—（无可用资格）"},
            values_text="范围更正 B 发行汇总：签约未迁月，QUAL-JAN-001 凭 RANGE-V2 适用范围计入二月（已签 1/1）；"
                        "QUAL-FEB-001 属旧范围 RANGE-V1 未被新版延续；一月余 QUAL-JAN-002 为 0/1",
            scope_months="2026-01、2026-02、2026-03",
            valid_dates="R2-SCOPE 自 2026-03-18 发行；RANGE-V2 自 2026-03-12 批准生效",
            range_revision="RANGE-V2", state="现行有效",
            lookup_hint="本案例与 R2-MOVE 是两条独立更正路径，各自都得到 0/1 与 1/1",
        ),
    ]
    return quals, [], corrections, papers


def build_case_r2_scope() -> CaseBundle:
    r1 = build_case_r1()
    quals_add, signs_add, corr_add, papers_add = _r2_scope_additions()
    r1.papers = _r1_papers(superseded=True)
    return CaseBundle(
        case_id="CASE-R2-SCOPE",
        title="晚更正 B（更改新版分母适用资格范围）：新版一月 0/1、二月 1/1",
        release_id=REL_R2_SCOPE,
        release_label="R2-SCOPE 范围更正版（正式发行）",
        months=list(MONTHS_Q1),
        quals=r1.quals + quals_add,
        signs=r1.signs + signs_add,
        corrections=r1.corrections + corr_add,
        papers=r1.papers + papers_add,
        scope_policies=base_scope_policies(),
        artifact_name="GSB62969_case3_correction_scope_R2B.xlsx",
        cache_name="cache_R2-scope.json",
        summary_banner="草稿中间态仅存审计页；正式页只呈现批准后的 RANGE-V2 结果",
    )


def build_case_r3_pending(previous_stats: dict[str, Any] | None = None) -> CaseBundle:
    r2 = build_case_r2_move()
    shift_quals = [
        QualVersion(
            qual_id="QUAL-R3-SHIFT", version=1, month="2026-02",
            scope_code="SCOPE-EAST", group="跨区收班", status=QUAL_ACTIVE,
            range_revision="RANGE-R3", approved_scopes=(("SCOPE-EAST", 2), ("SCOPE-WEST", 3)),
            valid_from="2026-02-20", valid_to=None,
            evidence="收班签收证据 EVID-R3-SHIFT-E/W",
            release_id=REL_R3_PENDING, correction_id="WD-SHIFT-003", idem_key=IDEM_SHIFT_WD,
            priority_state="pending_review",
            note="同一资格有华东、华西两份跨区域签收；收班真实撤回华东专属归属优先级后，"
                 "两区域同时挂接同一名额，新优先级待批",
        ),
    ]
    shift_signs = [
        SignVersion(
            sign_id="SIGN-R3-EAST", version=1, qual_id="QUAL-R3-SHIFT", qual_version=1,
            sign_date="2026-02-20", attrib_month="2026-02",
            scope_code="SCOPE-EAST", region="华东区域", dept="收班一组",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-R3-E", release_id=REL_R3_PENDING,
            correction_id="WD-SHIFT-003", idem_key=IDEM_SHIFT_WD,
            note="华东区域签收；原凭专属优先级 PRIO-EXCL-EAST 单独占名额",
        ),
        SignVersion(
            sign_id="SIGN-R3-WEST", version=1, qual_id="QUAL-R3-SHIFT", qual_version=1,
            sign_date="2026-02-21", attrib_month="2026-02",
            scope_code="SCOPE-WEST", region="华西区域", dept="收班二组",
            status=SIGN_SIGNED, paper_doc="PAPER-SIGN-R3-W", release_id=REL_R3_PENDING,
            correction_id="WD-SHIFT-003", idem_key=IDEM_SHIFT_WD,
            note="华西区域跨部门签收；撤回后与华东挂接同一名额",
        ),
    ]
    shift_corr = [
        CorrectionRecord(
            event_id="WD-SHIFT-003", kind="shift_withdrawal", idem_key=IDEM_SHIFT_WD,
            target_ids=("QUAL-R3-SHIFT", "PRIO-EXCL-EAST"),
            version_change="真实撤回收班时的华东专属归属优先级批准 PRIO-EXCL-EAST（2026-03-18 23:50）",
            approval_state="issued", occurred_at="2026-03-18", release_id=REL_R3_PENDING,
            result="两区域挂同一名额且优先级无法唯一消解 → 最终版标待核、保前版",
            enters_official_page=True,
            detail="收班的一份真实撤回使两个区域挂同一名额；系统不擅自择一发行",
        ),
    ]
    shift_papers = [
        PaperRecord(
            paper_id="PAPER-NOTICE-R3", paper_type="notice", release_id=REL_R3_PENDING,
            issued_at="2026-03-19", target_ids=("QUAL-R3-SHIFT",),
            snapshot={"2026-02": "待核（双区域同名额挂接）"},
            values_text="待核通知：WD-SHIFT-003 撤回后二月新增名额 QUAL-R3-SHIFT 被华东/华西同时挂接，"
                        "R3 不发行确定月率；前版 R2-MOVE（一月 0/1、二月 1/1）完整留存",
            scope_months="2026-02",
            valid_dates="撤回发生 2026-03-18 收班；待核期间以前版为对账依据",
            range_revision="RANGE-R3", state="待核通知",
            lookup_hint="见「争议与待核」「前版留存_R2M」及 cache_R3-pending.json 的 previous_release",
        ),
    ]
    conflict = ConflictClaim(
        conflict_id="CF-R3-001", month="2026-02", qual_id="QUAL-R3-SHIFT",
        region_a="华东区域", sign_a="SIGN-R3-EAST",
        region_b="华西区域", sign_b="SIGN-R3-WEST",
        trigger_event="WD-SHIFT-003 收班真实撤回（华东专属归属优先级）",
        resolution="无法按现行批准优先级唯一消解：两份签收均有效，专属优先已撤回、新优先级未批",
        release_status="pending_review",
        action="最终版标「待核」；前版 REL-R2-MOVE 工作簿与缓存原样保留；核实后另发 R4",
    )
    policies = base_scope_policies() + [
        ScopePolicyRow(
            "PRIO-EXCL-EAST", "QUAL-R3-SHIFT 华东专属优先（已撤回）", 0,
            "收班专属批准 PRIO-EXCL-EAST", "已随 WD-SHIFT-003 真实撤回",
            "撤回后双区域按一般范围链主张同一名额，优先级修订待核",
        ),
    ]
    return CaseBundle(
        case_id="CASE-R3-PENDING",
        title="收班撤回争议：最终版标待核并保留前版 R2-MOVE",
        release_id=REL_R3_PENDING,
        release_label="R3-PENDING 收班撤回待核版（不得作为确定月率发行）",
        months=list(MONTHS_Q1),
        quals=r2.quals + shift_quals,
        signs=r2.signs + shift_signs,
        corrections=r2.corrections + shift_corr,
        papers=r2.papers + shift_papers,
        scope_policies=policies,
        conflicts=[conflict],
        previous={
            "release_id": REL_R2_MOVE,
            "cache_file": "cache_R2-move.json",
            "workbook_file": "../R2-move/GSB62969_case2_correction_move_R2A.xlsx",
            "snapshot_copy": "previous/GSB62969_R2_move_snapshot.xlsx",
            "stats": previous_stats or {},
        },
        artifact_name="GSB62969_case4_withdraw_pending_R3.xlsx",
        cache_name="cache_R3-pending.json",
        summary_banner="本版状态：待核。二月存在双区域同名额争议；确定月率以前版 R2-MOVE 为准并已完整留存",
    )


def april_append_batch() -> dict[str, Any]:
    """追加明细批次的原始载荷（同时落盘为 append_batch_2026-04.json）。"""
    return {
        "batch_id": "APPEND-2026-04",
        "idem_key": IDEM_APPEND_APR,
        "applied_at": "2026-04-30",
        "month": "2026-04",
        "qualifications": [
            {
                "qual_id": "QUAL-APR-001", "version": 1, "month": "2026-04",
                "scope_code": "SCOPE-EAST", "group": "渠道一组", "status": "active",
                "range_revision": "RANGE-V2",
                "approved_scopes": [["SCOPE-EAST", 2], ["SCOPE-WEST", 3],
                                    ["SCOPE-DEPT-E1", 4], ["SCOPE-DEPT-W2", 5]],
                "valid_from": "2026-04-01", "evidence": "批准字〔2026〕第041号；签发证据 EVID-APR-001",
            },
            {
                "qual_id": "QUAL-APR-002", "version": 1, "month": "2026-04",
                "scope_code": "SCOPE-WEST", "group": "直销二组", "status": "active",
                "range_revision": "RANGE-V2",
                "approved_scopes": [["SCOPE-WEST", 3], ["SCOPE-DEPT-W2", 5]],
                "valid_from": "2026-04-01", "evidence": "批准字〔2026〕第042号；签发证据 EVID-APR-002",
            },
        ],
        "signings": [
            {
                "sign_id": "SIGN-APR-001", "version": 1, "qual_id": "QUAL-APR-001",
                "qual_version": 1, "sign_date": "2026-04-08", "attrib_month": "2026-04",
                "scope_code": "SCOPE-DEPT-E1", "region": "华东区域", "dept": "渠道一部",
                "status": "signed", "paper_doc": "PAPER-SIGN-APR-1",
            },
            {
                "sign_id": "SIGN-APR-002", "version": 1, "qual_id": "QUAL-APR-001",
                "qual_version": 1, "sign_date": "2026-04-09", "attrib_month": "2026-04",
                "scope_code": "SCOPE-DEPT-W2", "region": "华西区域", "dept": "直销二部",
                "status": "signed", "paper_doc": "PAPER-SIGN-APR-2",
                "note": "四月新追加的跨部门签收，按优先级与华东主签共用一个名额",
            },
        ],
    }


def apply_april_append(bundle: CaseBundle, batch: dict[str, Any]) -> CaseBundle:
    """把追加批次作为新明细应用到主册（只增不改历史）。"""
    for raw_qual in batch["qualifications"]:
        bundle.quals.append(
            QualVersion(
                qual_id=raw_qual["qual_id"], version=raw_qual["version"],
                month=raw_qual["month"], scope_code=raw_qual["scope_code"],
                group=raw_qual["group"], status=QUAL_ACTIVE,
                range_revision=raw_qual["range_revision"],
                approved_scopes=tuple((code, rank) for code, rank in raw_qual["approved_scopes"]),
                valid_from=raw_qual["valid_from"], evidence=raw_qual["evidence"],
                release_id=REL_MASTER, correction_id=batch["batch_id"],
                idem_key=batch["idem_key"],
                note="追加明细批次 APPEND-2026-04",
            )
        )
    for raw_sign in batch["signings"]:
        bundle.signs.append(
            SignVersion(
                sign_id=raw_sign["sign_id"], version=raw_sign["version"],
                qual_id=raw_sign["qual_id"], qual_version=raw_sign["qual_version"],
                sign_date=raw_sign["sign_date"], attrib_month=raw_sign["attrib_month"],
                scope_code=raw_sign["scope_code"], region=raw_sign["region"],
                dept=raw_sign["dept"], status=SIGN_SIGNED, paper_doc=raw_sign["paper_doc"],
                release_id=REL_MASTER, correction_id=batch["batch_id"], idem_key=batch["idem_key"],
                note=raw_sign.get("note", "追加明细批次 APPEND-2026-04"),
            )
        )
    bundle.corrections.append(
        CorrectionRecord(
            event_id=batch["batch_id"], kind="append_batch", idem_key=batch["idem_key"],
            target_ids=("QUAL-APR-001", "QUAL-APR-002", "SIGN-APR-001", "SIGN-APR-002"),
            version_change="追加 2026-04 明细：2 个资格、2 份跨部门签收（同一资格去重为 1 个签约名额）",
            approval_state="issued", occurred_at=batch["applied_at"], release_id=REL_MASTER,
            result="追加新明细，历史版本与各发行缓存不变", enters_official_page=True,
            detail="证明工作簿可持续追加明细；追加后汇总按实际参与行重算并写回缓存值",
        )
    )
    bundle.papers.append(
        PaperRecord(
            paper_id="PAPER-SUM-MASTER-APR", paper_type="summary", release_id=REL_MASTER,
            issued_at="2026-04-30", target_ids=("2026-01", "2026-02", "2026-03", "2026-04"),
            snapshot={"2026-01": "0/1", "2026-02": "1/1", "2026-03": "—（无可用资格）", "2026-04": "1/2"},
            values_text="追加四月明细后的主册实际汇总：四月两个资格，QUAL-APR-001 跨部门双签按优先级计 1 个签约名额，"
                        "QUAL-APR-002 未签，故四月 1/2",
            scope_months="2026-01 至 2026-04",
            valid_dates="追加批次 2026-04-30 应用；此前各发行缓存仍按各自发行取得",
            range_revision="RANGE-V2", state="现行有效（追加后主册）",
            lookup_hint="主册缓存 cache_master_latest.json 与工作簿「对账」页一致；R1/R2 缓存独立留存",
        )
    )
    bundle.months = MONTHS_Q1_APR
    bundle.release_id = REL_MASTER
    bundle.release_label = "MASTER 可追加主册（含 2026-04 追加批次）"
    bundle.artifact_name = "GSB62969_master_appendable.xlsx"
    bundle.cache_name = "cache_master_latest.json"
    bundle.title = "可继续追加明细的签约主册（R2 更正线 + 2026-04 追加）"
    bundle.summary_banner = "真实可追加工作簿：明细为版本化台账，汇总公式+缓存值与离线缓存同源同版"
    return bundle


def build_master() -> CaseBundle:
    bundle = build_case_r2_move()
    bundle.case_id = "CASE-MASTER-APPEND"
    return apply_april_append(bundle, april_append_batch())


def all_case_builders() -> list[tuple[str, Any]]:
    """返回 (目录名, builder) 列表，供一键构建使用。"""
    return [
        ("R1-initial", build_case_r1),
        ("R2-move", build_case_r2_move),
        ("R2-scope", build_case_r2_scope),
        ("R3-pending", lambda: build_case_r3_pending()),
    ]
