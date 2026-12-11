"""结算同版双读者出口：结构化机器记录 + 旧工具兼容文本。

业务背景（GSB1109-PERSONAL-63136）：

* 机器端接收结构化记录（由 cattrs 负责序列化/回读）。
* 兼容端接收 UTF-8 文本，旧工具把每个物理行读作一条
  ``原件号|整数金额|备注``；竖线是固定分隔符，备注没有续行或转义语义。
* 因此备注中一旦出现实际换行或竖线，该条就不能通过兼容合同导出，
  但同一条机器记录仍然合法。

本包只依赖标准库、attrs 与 cattrs，不依赖任何外部服务。
"""

from __future__ import annotations

from .contracts import (
    MACHINE_RULE_VERSION,
    TEXT_CONTRACT_V1,
    TEXT_CONTRACT_V2,
    TEXT_CONTRACTS,
    ContractError,
    FieldNotExportable,
    TextContract,
    get_text_contract,
)
from .legacy import LegacyImportError, LegacyRecord, parse_legacy_line, read_legacy_text
from .model import (
    MachineRecord,
    SignatureSheet,
    SourceItem,
    decode_machine_bundle,
    decode_machine_record,
    encode_machine_bundle,
    encode_machine_record,
    make_machine_converter,
)
from .store import ArtifactStore, BlobDownload, Artifact, ConversionFailure
from .service import (
    STATE_PENDING,
    STATE_PENDING_VERIFICATION,
    STATE_PUBLISHED,
    STATE_LABELS,
    Board,
    BoardRelease,
    ChannelDecision,
    ItemDecision,
    ItemReadback,
    ClaimReceipt,
    ClaimedDownload,
    ReleaseNotReady,
    RecoveryEntry,
    RecoveryReport,
    ReleaseVerification,
    Run,
    SettlementService,
    SettlementError,
    InvalidSourceItem,
    cache_key,
)
from .scenario import ScenarioResult, run_scenario

__all__ = [
    "MACHINE_RULE_VERSION",
    "TEXT_CONTRACT_V1",
    "TEXT_CONTRACT_V2",
    "TEXT_CONTRACTS",
    "ContractError",
    "FieldNotExportable",
    "TextContract",
    "get_text_contract",
    "LegacyImportError",
    "LegacyRecord",
    "parse_legacy_line",
    "read_legacy_text",
    "MachineRecord",
    "SignatureSheet",
    "SourceItem",
    "decode_machine_bundle",
    "decode_machine_record",
    "encode_machine_bundle",
    "encode_machine_record",
    "make_machine_converter",
    "ArtifactStore",
    "BlobDownload",
    "Artifact",
    "ConversionFailure",
    "STATE_PENDING",
    "STATE_PENDING_VERIFICATION",
    "STATE_PUBLISHED",
    "STATE_LABELS",
    "Board",
    "BoardRelease",
    "ChannelDecision",
    "ItemDecision",
    "ItemReadback",
    "ClaimReceipt",
    "ClaimedDownload",
    "ReleaseNotReady",
    "RecoveryEntry",
    "RecoveryReport",
    "ReleaseVerification",
    "Run",
    "SettlementService",
    "SettlementError",
    "InvalidSourceItem",
    "cache_key",
    "ScenarioResult",
    "run_scenario",
]
