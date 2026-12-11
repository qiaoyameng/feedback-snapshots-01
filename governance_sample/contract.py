"""治理契约：版本化台账、双格式成品、回查读者、附单与审计卷复验。

设计要点
--------
1. 每张原件（SourceDocument）有可查原值、数值、单位、角色、签发合同、
   重量合计标志、批号与印字日期；含义未定时角色为 PENDING 并带待核原因。
2. 合同声明（Declaration）只能追加、按版生效；台账（Ledger）按版冻结，
   历史版永远保留当时的角色与单位结论。
3. 两个成品格式同源同版：
   - 结构化字典保留单位、含义标志、合同、批号等全部字段；
   - 旧数组固定两格 [原件号, 槽内值]，计量件给数值、其余给原字符串，
     不携带单位与含义，任何读者都不得从数组反推出这些信息。
4. 回查（recheck）区分“成品里能打开的字段”和“有交接材料支撑的证据”；
   只有固定数组、无原交接材料的旧档一律判为不可作计量凭证。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional


# ---------------------------------------------------------------------------
# 基础枚举与值对象
# ---------------------------------------------------------------------------


class Role(str, Enum):
    """原件含义角色。PENDING 表示含义待核，不得参与计量凭证。"""

    MEASUREMENT = "measurement"          # 已确认的计量原件
    BATCH_NUMBER = "batch_number"        # 已确认的批号（保留前导零的字符串）
    PENDING = "pending"                  # 含义待核


class UnitEvidence(str, Enum):
    CONFIRMED = "confirmed"              # 有生效声明支撑单位
    PENDING = "pending"                  # 原件在案但单位/含义待核
    ABSENT = "absent"                    # 无任何原交接材料，不可作证


class AttachmentVerdict(str, Enum):
    NO_ATTACHMENT = "no_attachment"
    ATTACHED_WRONG_DOC = "attached_wrong_doc"
    ATTACHED_MATCHED = "attached_matched"


class DossierStatus(str, Enum):
    OVER_CAPACITY = "over_capacity"
    COMPLETE = "complete"
    BATCH_MISMATCH = "batch_mismatch"


class EvidenceNotAvailable(RuntimeError):
    """旧数组读者被询问其格式中不存在的证据（单位、含义标志等）。"""


@dataclass(frozen=True)
class DocRef:
    """指向某版台账中某张原件的可核验引用。"""

    doc_id: str
    edition: str
    contract_id: str
    batch_id: Optional[str]
    imprint_date: str


@dataclass(frozen=True)
class Declaration:
    """签发合同下对一张原件的生效声明，只能追加。"""

    doc_id: str
    role: Role
    unit: Optional[str]
    numeric: Optional[float]
    note: str
    effective: bool = True
    batch_id: Optional[str] = None


@dataclass(frozen=True)
class IssuanceContract:
    """签发合同：同一供应方可以存在多份相互独立的合同。"""

    contract_id: str
    supplier: str
    declarations: tuple[Declaration, ...] = ()

    def declaration_for(self, doc_id: str) -> Optional[Declaration]:
        for declaration in self.declarations:
            if declaration.doc_id == doc_id and declaration.effective:
                return declaration
        return None

    def with_declaration(self, declaration: Declaration) -> "IssuanceContract":
        return replace(self, declarations=(*self.declarations, declaration))


@dataclass(frozen=True)
class SourceDocument:
    """一张供应扩展槽原件的完整交接记录。"""

    doc_id: str
    supplier: str
    raw_value: str                       # 原件上的原字符串（含前导零）
    numeric: Optional[float]             # 可解析数值；批号类为 None
    unit: Optional[str]                  # 已确认单位；待核时为 None
    role: Role
    weight_included: bool                # 是否进入重量合计
    contract_id: str
    batch_id: Optional[str]
    imprint_date: str
    pending_reason: Optional[str] = None

    def ref(self, edition: str) -> DocRef:
        return DocRef(
            doc_id=self.doc_id,
            edition=edition,
            contract_id=self.contract_id,
            batch_id=self.batch_id,
            imprint_date=self.imprint_date,
        )


# ---------------------------------------------------------------------------
# 版本化台账
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ledger:
    """某一版冻结的台账：原件清单 + 合同集。"""

    edition: str
    documents: tuple[SourceDocument, ...]
    contracts: tuple[IssuanceContract, ...]

    def document(self, doc_id: str) -> SourceDocument:
        for document in self.documents:
            if document.doc_id == doc_id:
                return document
        raise KeyError(doc_id)

    def contract(self, contract_id: str) -> IssuanceContract:
        for contract in self.contracts:
            if contract.contract_id == contract_id:
                return contract
        raise KeyError(contract_id)

    def effective_declaration(self, doc_id: str) -> Optional[Declaration]:
        document = self.document(doc_id)
        return self.contract(document.contract_id).declaration_for(doc_id)

    def weight_total(self) -> dict[str, float]:
        """按单位汇总重量；只有 weight_included 的计量件进入合计。"""
        totals: dict[str, float] = {}
        for document in self.documents:
            if not document.weight_included or document.role is not Role.MEASUREMENT:
                continue
            if document.unit is None or document.numeric is None:
                continue
            totals[document.unit] = totals.get(document.unit, 0.0) + document.numeric
        return totals

    def metric_voucher_count(self) -> int:
        return sum(
            1
            for document in self.documents
            if document.role is Role.MEASUREMENT
            and document.unit is not None
            and document.weight_included
        )


class SourceReader:
    """源原件读取器，带读取计数，用于证明补签时实际重读了哪些原件。"""

    def __init__(self, documents: dict[str, SourceDocument]) -> None:
        self._documents = dict(documents)
        self.read_history: list[str] = []

    def read(self, doc_id: str) -> SourceDocument:
        self.read_history.append(doc_id)
        return self._documents[doc_id]

    def read_count(self, doc_id: Optional[str] = None) -> int:
        if doc_id is None:
            return len(self.read_history)
        return self.read_history.count(doc_id)


class EditionStore:
    """版本台账仓库：版版冻结，声明只追加，不回改历史。"""

    def __init__(self) -> None:
        self._editions: dict[str, Ledger] = {}

    def publish(self, ledger: Ledger) -> None:
        if ledger.edition in self._editions:
            raise ValueError(f"edition already frozen: {ledger.edition}")
        self._editions[ledger.edition] = ledger

    def ledger_at(self, edition: str) -> Ledger:
        return self._editions[edition]

    @property
    def editions(self) -> tuple[str, ...]:
        return tuple(self._editions)

    def append_declaration(
        self,
        source_reader: SourceReader,
        new_edition: str,
        contract_id: str,
        declaration: Declaration,
    ) -> Ledger:
        """在新版上追加一条生效声明。

        只有被补签的原件需要从源原件重读；其余原件沿用上一版已发材料，
        历史版的重量与来料身份保持可回查。
        """
        previous = self._editions[next(reversed(self._editions))]
        reread = source_reader.read(declaration.doc_id)

        contracts = tuple(
            contract.with_declaration(declaration)
            if contract.contract_id == contract_id
            else contract
            for contract in previous.contracts
        )
        documents = tuple(
            self._apply_declaration(reread, declaration)
            if document.doc_id == declaration.doc_id
            else document
            for document in previous.documents
        )
        ledger = Ledger(new_edition, documents, contracts)
        self.publish(ledger)
        return ledger

    @staticmethod
    def _apply_declaration(
        document: SourceDocument, declaration: Declaration
    ) -> SourceDocument:
        return replace(
            document,
            role=declaration.role,
            unit=declaration.unit,
            numeric=declaration.numeric if declaration.numeric is not None else document.numeric,
            batch_id=(
                declaration.batch_id
                if declaration.batch_id is not None
                else document.batch_id
            ),
            pending_reason=None if declaration.effective else document.pending_reason,
        )


# ---------------------------------------------------------------------------
# 双格式成品
# ---------------------------------------------------------------------------


def to_structured_dict(ledger: Ledger) -> dict:
    """结构化字典成品：保留全部治理字段。"""
    return {
        "format": "structured-slot-dict/v1",
        "edition": ledger.edition,
        "documents": {
            document.doc_id: {
                "doc_id": document.doc_id,
                "supplier": document.supplier,
                "raw_value": document.raw_value,
                "numeric": document.numeric,
                "unit": document.unit,
                "role": document.role.value,
                "weight_included": document.weight_included,
                "contract_id": document.contract_id,
                "batch_id": document.batch_id,
                "imprint_date": document.imprint_date,
                "pending_reason": document.pending_reason,
            }
            for document in ledger.documents
        },
    }


def to_legacy_array(ledger: Ledger) -> list[list]:
    """旧数组成品：固定两格 [原件号, 槽内值]。

    计量原件放数值，其余放原字符串；单位与含义标志刻意不出现在格式中。
    """
    array: list[list] = []
    for document in ledger.documents:
        if document.role is Role.MEASUREMENT and document.numeric is not None:
            array.append([document.doc_id, document.numeric])
        else:
            array.append([document.doc_id, document.raw_value])
    return array


def legacy_payload_bytes(ledger: Ledger) -> bytes:
    """旧数组的规范字节流；同形记录在各版、各工单间完全一致。"""
    return json.dumps(
        to_legacy_array(ledger), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# 回查结果与两个读者
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecheckResult:
    """单张原件的回查结论：哪些字段可重读、证据来自哪里、能否作计量凭证。"""

    doc_id: str
    edition: str
    openable: bool
    legacy_slot: Optional[object]
    raw_value: Optional[str]
    numeric: Optional[float]
    unit: Optional[str]
    unit_evidence: UnitEvidence
    role: Role
    role_confirmed: bool
    weight_included: Optional[bool]
    contract_id: Optional[str]
    batch_id: Optional[str]
    usable_for_metric_voucher: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class StructuredView:
    """结构化字典读者：成品字段与交接材料可以逐项对上。"""

    payload: dict

    @classmethod
    def open(cls, payload: dict) -> "StructuredView":
        if payload.get("format") != "structured-slot-dict/v1":
            raise ValueError("not a structured slot dict payload")
        return cls(payload)

    def slot(self, doc_id: str) -> dict:
        return self.payload["documents"][doc_id]

    def recheck(self, doc_id: str, store: EditionStore) -> RecheckResult:
        slot = self.slot(doc_id)
        ledger = store.ledger_at(self.payload["edition"])
        document = ledger.document(doc_id)
        declaration = ledger.effective_declaration(doc_id)

        reasons: list[str] = []
        if declaration is None:
            unit_evidence = UnitEvidence.PENDING
            role_confirmed = False
            reasons.append(document.pending_reason or "含义待核，无生效声明")
        else:
            unit_evidence = (
                UnitEvidence.CONFIRMED
                if declaration.unit is not None
                else UnitEvidence.PENDING
            )
            role_confirmed = True

        usable = (
            declaration is not None
            and document.role is Role.MEASUREMENT
            and document.unit is not None
            and document.weight_included
        )
        if not usable and declaration is not None:
            reasons.append("角色为批号，不作计量凭证")
        return RecheckResult(
            doc_id=doc_id,
            edition=ledger.edition,
            openable=True,
            legacy_slot=None,
            raw_value=document.raw_value,
            numeric=document.numeric,
            unit=document.unit,
            unit_evidence=unit_evidence,
            role=document.role,
            role_confirmed=role_confirmed,
            weight_included=document.weight_included,
            contract_id=document.contract_id,
            batch_id=document.batch_id,
            usable_for_metric_voucher=usable,
            reasons=tuple(reasons),
        )


@dataclass(frozen=True)
class LegacyView:
    """旧数组读者：只能看到 [原件号, 槽内值] 两格。"""

    rows: tuple[tuple[str, object], ...]
    edition: Optional[str] = None

    @classmethod
    def open(cls, payload: list[list], edition: Optional[str] = None) -> "LegacyView":
        rows = tuple((row[0], row[1]) for row in payload)
        return cls(rows, edition)

    def slot(self, doc_id: str) -> list:
        for ident, value in self.rows:
            if ident == doc_id:
                return [ident, value]
        raise KeyError(doc_id)

    def unit(self, doc_id: str) -> str:
        self.slot(doc_id)
        raise EvidenceNotAvailable(
            "旧数组只有 [原件号, 槽内值] 两格，不携带单位与含义标志"
        )

    def recheck(self, doc_id: str, store: Optional[EditionStore] = None) -> RecheckResult:
        ident, value = self.slot(doc_id)
        if store is None or self.edition is None:
            return RecheckResult(
                doc_id=ident,
                edition=self.edition or "unknown",
                openable=True,
                legacy_slot=value,
                raw_value=str(value),
                numeric=None,
                unit=None,
                unit_evidence=UnitEvidence.ABSENT,
                role=Role.PENDING,
                role_confirmed=False,
                weight_included=None,
                contract_id=None,
                batch_id=None,
                usable_for_metric_voucher=False,
                reasons=("只有固定数组、无任何原交接材料，不得冒充已证单位或已确认批号",),
            )

        ledger = store.ledger_at(self.edition)
        document = ledger.document(doc_id)
        declaration = ledger.effective_declaration(doc_id)
        reasons = [
            "单位与含义不来自旧数组，而来自同版交接材料回查",
        ]
        if declaration is None:
            reasons.append(document.pending_reason or "含义待核，无生效声明")
            unit_evidence = UnitEvidence.PENDING
            role_confirmed = False
        else:
            unit_evidence = (
                UnitEvidence.CONFIRMED if declaration.unit is not None else UnitEvidence.PENDING
            )
            role_confirmed = True
        if document.role is Role.BATCH_NUMBER:
            reasons.append("角色为批号，不作计量凭证")
        return RecheckResult(
            doc_id=ident,
            edition=ledger.edition,
            openable=True,
            legacy_slot=value,
            raw_value=document.raw_value,
            numeric=document.numeric,
            unit=document.unit,
            unit_evidence=unit_evidence,
            role=document.role,
            role_confirmed=role_confirmed,
            weight_included=document.weight_included,
            contract_id=document.contract_id,
            batch_id=document.batch_id,
            usable_for_metric_voucher=(
                declaration is not None
                and document.role is Role.MEASUREMENT
                and document.unit is not None
                and document.weight_included
            ),
            reasons=tuple(reasons),
        )


class BareLegacyArchive:
    """只有固定数组字节、没有任何原交接材料的旧档。"""

    def __init__(self, payload_bytes: bytes) -> None:
        self.payload_bytes = payload_bytes
        self._view = LegacyView.open(json.loads(payload_bytes.decode("utf-8")))

    def recheck(self, doc_id: str) -> RecheckResult:
        return self._view.recheck(doc_id, store=None)


# ---------------------------------------------------------------------------
# 出口允许附单
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Attachment:
    """出口允许同行附单：声称对应某张原件，并自带可核对字段。"""

    attachment_id: str
    claimed_doc_id: str
    batch_id: str
    imprint_date: str
    numeric: Optional[float]
    unit: Optional[str]
    raw_value: str


@dataclass(frozen=True)
class AttachmentReview:
    verdict: AttachmentVerdict
    attachment_id: Optional[str]
    doc_id: str
    readable_conclusion: str
    legacy_shape_available: bool
    archive_role: Optional[Role]
    archive_unit: Optional[str]
    reasons: tuple[str, ...] = ()


def evaluate_attachment(
    ledger: Ledger,
    attachment: Optional[Attachment],
) -> AttachmentReview:
    """三种实际出件：无附单、附单归错原件、附单正确。"""
    if attachment is None:
        return AttachmentReview(
            verdict=AttachmentVerdict.NO_ATTACHMENT,
            attachment_id=None,
            doc_id="-",
            readable_conclusion="无附单：旧形状仍可打开，但无附单角色与单位可归档",
            legacy_shape_available=True,
            archive_role=None,
            archive_unit=None,
            reasons=("未随附任何可独立核验的附单",),
        )

    try:
        document = ledger.document(attachment.claimed_doc_id)
    except KeyError:
        document = None
    if document is None or document.batch_id != attachment.batch_id:
        return AttachmentReview(
            verdict=AttachmentVerdict.ATTACHED_WRONG_DOC,
            attachment_id=attachment.attachment_id,
            doc_id=attachment.claimed_doc_id,
            readable_conclusion=(
                f"附单 {attachment.attachment_id} 归错原件：批号对不上，"
                "兼容读者只能按旧形状看到槽位，归档不得登记其角色与单位"
            ),
            legacy_shape_available=True,
            archive_role=None,
            archive_unit=None,
            reasons=(
                f"附单批号 {attachment.batch_id} 与原件批号 "
                f"{None if document is None else document.batch_id} 不一致",
            ),
        )

    matched = (
        document.imprint_date == attachment.imprint_date
        and document.raw_value == attachment.raw_value
        and document.numeric == attachment.numeric
        and document.unit == attachment.unit
    )
    if not matched:
        return AttachmentReview(
            verdict=AttachmentVerdict.ATTACHED_WRONG_DOC,
            attachment_id=attachment.attachment_id,
            doc_id=attachment.claimed_doc_id,
            readable_conclusion=(
                f"附单 {attachment.attachment_id} 归错原件：印字日期/原值/单位对不上"
            ),
            legacy_shape_available=True,
            archive_role=None,
            archive_unit=None,
            reasons=("附单字段与原件交接记录无法一一对应",),
        )

    return AttachmentReview(
        verdict=AttachmentVerdict.ATTACHED_MATCHED,
        attachment_id=attachment.attachment_id,
        doc_id=document.doc_id,
        readable_conclusion=(
            f"附单 {attachment.attachment_id} 与原件 {document.doc_id} 对应成立："
            "兼容读者按旧形状打开，归档登记当时角色与单位"
        ),
        legacy_shape_available=True,
        archive_role=document.role,
        archive_unit=document.unit,
    )


# ---------------------------------------------------------------------------
# 审计方旧格式复验卷（限页）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CertificatePage:
    """复验卷中的一页凭证；一页可共同确认多张原件。

    doc_batches 为该页逐原件声明的签发批次；合签页可覆盖多个批次。
    """

    page_id: str
    doc_ids: tuple[str, ...]
    kind: str                            # stamped_measurement / cosigned / lookalike
    doc_batches: Optional[dict[str, str]] = None


@dataclass(frozen=True)
class LedgerEntry:
    """卷内逐页核验登记。"""

    page_id: str
    doc_ids: tuple[str, ...]
    accepted: bool
    note: str


@dataclass(frozen=True)
class DossierReceipt:
    work_order: str
    status: DossierStatus
    capacity: int
    pages_offered: int
    pages_attached: int
    confirmable_docs: tuple[str, ...]
    entries: tuple[LedgerEntry, ...]
    legacy_bytes: bytes
    readable_conclusion: str
    reasons: tuple[str, ...] = ()


def _page_correspondence(
    ledger: Ledger, page: CertificatePage
) -> tuple[bool, str]:
    """核验一页凭证与本版原件的对应关系（含逐原件签发批次）。"""
    for doc_id in page.doc_ids:
        try:
            document = ledger.document(doc_id)
        except KeyError:
            return False, f"原件 {doc_id} 不在本版台账"
        declaration = ledger.effective_declaration(doc_id)
        if declaration is None:
            return False, f"原件 {doc_id} 含义仍待核，无生效声明可佐证"
        if page.doc_batches is not None:
            claimed_batch = page.doc_batches.get(doc_id)
            if claimed_batch != document.batch_id:
                return False, (
                    f"批次对应失败：凭证就 {doc_id} 声明批次 {claimed_batch}，"
                    f"原件实际批次 {document.batch_id}"
                )
    return True, "凭证与本版原件对应成立"


def build_dossier(
    ledger: Ledger,
    work_order: str,
    pages: tuple[CertificatePage, ...],
    capacity: int = 2,
) -> DossierReceipt:
    """从实际成品重开一份限页复验卷并给出回执。"""
    entries: list[LedgerEntry] = []
    mismatch_notes: list[str] = []
    for page in pages:
        accepted, note = _page_correspondence(ledger, page)
        entries.append(LedgerEntry(page.page_id, page.doc_ids, accepted, note))
        if not accepted:
            mismatch_notes.append(note)

    pages_offered = len(pages)
    if mismatch_notes:
        return DossierReceipt(
            work_order,
            DossierStatus.BATCH_MISMATCH,
            capacity,
            pages_offered,
            pages_offered,
            (),
            tuple(entries),
            legacy_payload_bytes(ledger),
            "批次对应失败：该卷不得作为复验凭证，附单字段虽形似但来自另一签发批次",
            tuple(mismatch_notes),
        )

    if pages_offered > capacity:
        attached = pages[:capacity]
        confirmable: list[str] = []
        for page in attached:
            for doc_id in page.doc_ids:
                if doc_id not in confirmable:
                    confirmable.append(doc_id)
        return DossierReceipt(
            work_order,
            DossierStatus.OVER_CAPACITY,
            capacity,
            pages_offered,
            capacity,
            tuple(confirmable),
            tuple(entries),
            legacy_payload_bytes(ledger),
            (
                f"超出附件容量：需 {pages_offered} 页，限 {capacity} 页，"
                "不能给出三项皆已证的卷"
            ),
            (
                f"容量内仅可附前 {capacity} 页，可确认 {', '.join(confirmable)}；"
                "其余凭证页无法入卷",
            ),
        )

    confirmable = []
    for page in pages:
        for doc_id in page.doc_ids:
            if doc_id not in confirmable:
                confirmable.append(doc_id)
    return DossierReceipt(
        work_order,
        DossierStatus.COMPLETE,
        capacity,
        pages_offered,
        pages_offered,
        tuple(confirmable),
        tuple(entries),
        legacy_payload_bytes(ledger),
        "凭证齐备：合签页与单页在容量内共同确认全部原件",
    )
