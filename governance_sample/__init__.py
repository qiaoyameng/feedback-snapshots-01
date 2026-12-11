"""供应扩展槽双格式治理样件。

模块划分：
- contract：治理契约的数据模型、版本台账、双格式读者、附单与审计卷复验。
- build_sample：按题面构造两版成品、三种附单情形、三份审计工单与十万条压测。
"""

from governance_sample.contract import (
    Attachment,
    AttachmentReview,
    AttachmentVerdict,
    BareLegacyArchive,
    CertificatePage,
    Declaration,
    DocRef,
    DossierReceipt,
    DossierStatus,
    EditionStore,
    EvidenceNotAvailable,
    IssuanceContract,
    Ledger,
    LedgerEntry,
    LegacyView,
    RecheckResult,
    Role,
    SourceDocument,
    SourceReader,
    StructuredView,
    UnitEvidence,
    build_dossier,
    evaluate_attachment,
    legacy_payload_bytes,
    to_legacy_array,
    to_structured_dict,
)

__all__ = [
    "Attachment",
    "AttachmentReview",
    "AttachmentVerdict",
    "BareLegacyArchive",
    "CertificatePage",
    "Declaration",
    "DocRef",
    "DossierReceipt",
    "DossierStatus",
    "EditionStore",
    "EvidenceNotAvailable",
    "IssuanceContract",
    "Ledger",
    "LedgerEntry",
    "LegacyView",
    "RecheckResult",
    "Role",
    "SourceDocument",
    "SourceReader",
    "StructuredView",
    "UnitEvidence",
    "build_dossier",
    "evaluate_attachment",
    "legacy_payload_bytes",
    "to_legacy_array",
    "to_structured_dict",
]
