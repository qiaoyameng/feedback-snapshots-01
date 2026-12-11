"""按治理场景构造一套可运行的双格式复验样件。

场景固定事实
------------
- A 的值 3、Z 的值 0，均为 kg 计量原件，进入重量合计。
- 供应方 P 的 B、C 原字符串都是 "03"，但来自两份独立签发合同；
  首版均待核，不进重量合计。
- 首版合计 3 kg、有效计量原件 2 张。
- 第二版只为 B 的合同补生效声明确认批号（保留前导零），C 仍待核；
  合计与有效计量数不变。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from governance_sample.contract import (
    Attachment,
    CertificatePage,
    DossierReceipt,
    EditionStore,
    IssuanceContract,
    Ledger,
    Role,
    SourceDocument,
    SourceReader,
    build_dossier,
    legacy_payload_bytes,
    to_legacy_array,
    to_structured_dict,
)

EDITION_1 = "2026-12-01-edition-1"
EDITION_2 = "2026-12-12-edition-2"
IMPRINT_DATE = "2026-12-01"
CONTRACT_AZ = "CT-AZ-001"
CONTRACT_PB = "CT-PB-002"
CONTRACT_PC = "CT-PB-003"
BATCH_AZ = "BATCH-AZ-1"
BATCH_B = "LOT-03-B"
BATCH_OTHER = "BATCH-OTHER-9"


def build_source_documents() -> dict[str, SourceDocument]:
    return {
        "A": SourceDocument(
            doc_id="A",
            supplier="signing-party-S",
            raw_value="3",
            numeric=3.0,
            unit="kg",
            role=Role.MEASUREMENT,
            weight_included=True,
            contract_id=CONTRACT_AZ,
            batch_id=BATCH_AZ,
            imprint_date=IMPRINT_DATE,
        ),
        "Z": SourceDocument(
            doc_id="Z",
            supplier="signing-party-S",
            raw_value="0",
            numeric=0.0,
            unit="kg",
            role=Role.MEASUREMENT,
            weight_included=True,
            contract_id=CONTRACT_AZ,
            batch_id=BATCH_AZ,
            imprint_date=IMPRINT_DATE,
        ),
        "B": SourceDocument(
            doc_id="B",
            supplier="P",
            raw_value="03",
            numeric=None,
            unit=None,
            role=Role.PENDING,
            weight_included=False,
            contract_id=CONTRACT_PB,
            batch_id=None,
            imprint_date=IMPRINT_DATE,
            pending_reason='原字符串 "03" 含义待核，未见生效声明',
        ),
        "C": SourceDocument(
            doc_id="C",
            supplier="P",
            raw_value="03",
            numeric=None,
            unit=None,
            role=Role.PENDING,
            weight_included=False,
            contract_id=CONTRACT_PC,
            batch_id=None,
            imprint_date=IMPRINT_DATE,
            pending_reason='原字符串 "03" 含义待核，未见生效声明',
        ),
    }


def build_first_edition(
    sources: dict[str, SourceDocument],
) -> tuple[EditionStore, SourceReader]:
    from governance_sample.contract import Declaration

    reader = SourceReader(sources)
    contracts = (
        IssuanceContract(
            CONTRACT_AZ,
            "signing-party-S",
            (
                Declaration("A", Role.MEASUREMENT, "kg", 3.0, "签单确认 A=3 kg"),
                Declaration("Z", Role.MEASUREMENT, "kg", 0.0, "签单确认 Z=0 kg"),
            ),
        ),
        IssuanceContract(CONTRACT_PB, "P"),
        IssuanceContract(CONTRACT_PC, "P"),
    )
    ledger = Ledger(
        EDITION_1,
        tuple(sources[key] for key in ("A", "Z", "B", "C")),
        contracts,
    )
    store = EditionStore()
    store.publish(ledger)
    return store, reader


def build_second_edition(
    store: EditionStore, reader: SourceReader
) -> Ledger:
    from governance_sample.contract import Declaration

    declaration = Declaration(
        doc_id="B",
        role=Role.BATCH_NUMBER,
        unit=None,
        numeric=None,
        note='"03" 为保留前导零的批号，合同补签生效',
        batch_id=BATCH_B,
    )
    return store.append_declaration(reader, EDITION_2, CONTRACT_PB, declaration)


def build_attachments() -> tuple[Optional[Attachment], Attachment, Attachment]:
    matched = Attachment(
        attachment_id="ATT-A-1",
        claimed_doc_id="A",
        batch_id=BATCH_AZ,
        imprint_date=IMPRINT_DATE,
        numeric=3.0,
        unit="kg",
        raw_value="3",
    )
    wrong = Attachment(
        attachment_id="ATT-A-WRONG",
        claimed_doc_id="A",
        batch_id=BATCH_OTHER,
        imprint_date=IMPRINT_DATE,
        numeric=3.0,
        unit="kg",
        raw_value="3",
    )
    return None, wrong, matched


def build_work_orders() -> dict[str, tuple[CertificatePage, ...]]:
    return {
        "WO-1": (
            CertificatePage(
                "page-1", ("A",), "stamped_measurement", {"A": BATCH_AZ}
            ),
            CertificatePage(
                "page-2", ("Z",), "stamped_measurement", {"Z": BATCH_AZ}
            ),
            CertificatePage(
                "page-3", ("B",), "batch_certificate", {"B": BATCH_B}
            ),
        ),
        "WO-2": (
            CertificatePage(
                "page-1",
                ("Z", "B"),
                "cosigned",
                {"Z": BATCH_AZ, "B": BATCH_B},
            ),
            CertificatePage(
                "page-2", ("A",), "stamped_measurement", {"A": BATCH_AZ}
            ),
        ),
        "WO-3": (
            CertificatePage(
                "page-lookalike",
                ("A",),
                "lookalike_attachment",
                {"A": BATCH_OTHER},
            ),
        ),
    }


@dataclass(frozen=True)
class SampleBundle:
    store: EditionStore
    reader: SourceReader
    sources: dict[str, SourceDocument]
    edition1: Ledger
    edition2: Ledger
    attachments: tuple[Optional[Attachment], Attachment, Attachment]
    work_orders: dict[str, tuple[CertificatePage, ...]]
    dossiers: dict[str, DossierReceipt]
    bulk_reader: SourceReader
    bulk_edition1: Ledger
    bulk_edition2: Ledger
    bulk_store: EditionStore


def build_bundle() -> SampleBundle:
    sources = build_source_documents()
    store, reader = build_first_edition(sources)
    edition1 = store.ledger_at(EDITION_1)
    edition2 = build_second_edition(store, reader)

    attachments = build_attachments()
    work_orders = build_work_orders()
    dossiers = {
        work_order: build_dossier(edition2, work_order, pages, capacity=2)
        for work_order, pages in work_orders.items()
    }

    bulk_store, bulk_reader, bulk_edition1, bulk_edition2 = build_bulk_bundle()

    return SampleBundle(
        store=store,
        reader=reader,
        sources=sources,
        edition1=edition1,
        edition2=edition2,
        attachments=attachments,
        work_orders=work_orders,
        dossiers=dossiers,
        bulk_reader=bulk_reader,
        bulk_edition1=bulk_edition1,
        bulk_edition2=bulk_edition2,
        bulk_store=bulk_store,
    )


def build_bulk_bundle() -> tuple[EditionStore, SourceReader, Ledger, Ledger]:
    """十万条同形记录：全部为 "03" 待核件，只有一张是获准补签的 B。

    A、Z 作为已发计量原件同卷归档，用以回查历史版重量与来料身份。
    """
    from governance_sample.contract import Declaration

    total = 100_000
    base = build_source_documents()
    sources_a = base["A"]
    sources_z = base["Z"]
    documents: dict[str, SourceDocument] = {"A": sources_a, "Z": sources_z}
    ordered: list[SourceDocument] = [sources_a, sources_z]
    for index in range(total):
        doc_id = "B" if index == 0 else f"S{index:06d}"
        document = SourceDocument(
            doc_id=doc_id,
            supplier="P",
            raw_value="03",
            numeric=None,
            unit=None,
            role=Role.PENDING,
            weight_included=False,
            contract_id=CONTRACT_PB,
            batch_id=None,
            imprint_date=IMPRINT_DATE,
            pending_reason='同形记录：原字符串 "03" 含义待核',
        )
        documents[doc_id] = document
        ordered.append(document)

    reader = SourceReader(documents)
    contracts = (
        IssuanceContract(
            CONTRACT_AZ,
            "signing-party-S",
            (
                Declaration("A", Role.MEASUREMENT, "kg", 3.0, "签单确认 A=3 kg"),
                Declaration("Z", Role.MEASUREMENT, "kg", 0.0, "签单确认 Z=0 kg"),
            ),
        ),
        IssuanceContract(CONTRACT_PB, "P"),
    )
    edition1 = Ledger("bulk-edition-1", tuple(ordered), contracts)
    store = EditionStore()
    store.publish(edition1)

    declaration = Declaration(
        doc_id="B",
        role=Role.BATCH_NUMBER,
        unit=None,
        numeric=None,
        note="十万条同形记录中仅 B 获准补签批号",
        batch_id=BATCH_B,
    )
    edition2 = store.append_declaration(
        reader, "bulk-edition-2", CONTRACT_PB, declaration
    )
    return store, reader, edition1, edition2


def main() -> None:
    bundle = build_bundle()

    print("== 首版成品 ==")
    print("结构化字典:", to_structured_dict(bundle.edition1)["documents"].keys())
    print("旧数组:", to_legacy_array(bundle.edition1))
    print("旧数组字节:", legacy_payload_bytes(bundle.edition1).decode("utf-8"))
    print("重量合计:", bundle.edition1.weight_total(),
          "有效计量数:", bundle.edition1.metric_voucher_count())

    print("\n== 第二版成品 ==")
    print("旧数组:", to_legacy_array(bundle.edition2))
    print("B 角色:", bundle.edition2.document("B").role.value,
          "批号:", bundle.edition2.document("B").batch_id)
    print("C 角色:", bundle.edition2.document("C").role.value)
    print("重量合计:", bundle.edition2.weight_total(),
          "有效计量数:", bundle.edition2.metric_voucher_count())
    print("首版 B 仍为:", bundle.edition1.document("B").role.value)

    print("\n== 附单三种出件 ==")
    from governance_sample.contract import evaluate_attachment

    for attachment in bundle.attachments:
        review = evaluate_attachment(bundle.edition2, attachment)
        print("-", review.readable_conclusion)

    print("\n== 审计复验卷（容量 2）==")
    for work_order, receipt in bundle.dossiers.items():
        print(
            f"- {work_order}: {receipt.status.value} | 实际附件页数 "
            f"{receipt.pages_attached}/{receipt.capacity} | 可确认 "
            f"{receipt.confirmable_docs or '无'}"
        )
        print("  ", receipt.readable_conclusion)
    bytes_set = {receipt.legacy_bytes for receipt in bundle.dossiers.values()}
    print("三份工单旧数组字节完全相同:", len(bytes_set) == 1)

    print("\n== 十万条同形记录补签 ==")
    print(
        "补签期间源原件读取次数:",
        bundle.bulk_reader.read_count(),
        "其中 B:",
        bundle.bulk_reader.read_count("B"),
        "其他件:",
        bundle.bulk_reader.read_count() - bundle.bulk_reader.read_count("B"),
    )
    print(
        "历史版合计:",
        bundle.bulk_edition1.weight_total(),
        "现行版合计:",
        bundle.bulk_edition2.weight_total(),
    )
    historical_b = bundle.bulk_edition1.document("B")
    print(
        "历史版 B 来料身份回查: 角色",
        historical_b.role.value,
        "| 原值",
        historical_b.raw_value,
        "| 供应方",
        historical_b.supplier,
        "| 待核原因",
        historical_b.pending_reason,
    )
    print(
        "历史版 A/Z 仍可回查:",
        [
            (
                doc.doc_id,
                doc.numeric,
                doc.unit,
            )
            for doc in (
                bundle.bulk_edition1.document("A"),
                bundle.bulk_edition1.document("Z"),
            )
        ],
    )


if __name__ == "__main__":
    main()
