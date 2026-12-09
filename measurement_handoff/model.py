"""Core data model for the measurement handoff regression.

The scenario under audit: device measurements are archived as BSON and then
handed to two archival tools.  One tool exports *plain JSON* (all readings are
normalised to JSON numbers, i.e. IEEE-754 binary64), the other exports
*Canonical Extended JSON* (type preserving wrappers).  The regression replays
both handoffs stage by stage and records, for every occurrence, the original
BSON numeric type, the provable value range at each stage, and the ingestion
decision.

All identifiers and tokens are plain JSON-serialisable values so that ledger
rows can be streamed as JSONL and compared byte-for-byte (after canonical
normalisation) across sharding and re-ordering runs.
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Any


class OriginalKind(str, enum.Enum):
    """The numeric/evidence kind proven from the original BSON archive."""

    BSON_INT32 = "bson_int32"
    BSON_INT64 = "bson_int64"
    BSON_DOUBLE = "bson_double"
    BSON_DECIMAL128 = "bson_decimal128"
    BSON_NULL = "bson_null"
    NOT_REPORTED = "not_reported"
    DISPLAY_RECEIPT = "display_receipt"


class EvidenceStatus(str, enum.Enum):
    """How much evidence survives for an occurrence."""

    NUMERIC_BSON = "numeric_bson"
    EXPLICIT_NULL = "explicit_null"
    NOT_REPORTED = "not_reported"
    DISPLAY_RECEIPT_ONLY = "display_receipt_only"


class PathId(str, enum.Enum):
    """The two archival handoff paths under regression."""

    PLAIN_JSON = "plain_json"
    CANONICAL_EJSON = "canonical_ejson"


class Decision(str, enum.Enum):
    """Ingestion eligibility outcome."""

    ACCEPTED = "accepted"
    REJECTED_OUT_OF_RANGE = "rejected_out_of_range"
    HOLD_EXPLICIT_NULL = "hold_explicit_null"
    HOLD_NOT_REPORTED = "hold_not_reported"
    HOLD_UNVERIFIED_RECEIPT = "hold_unverified_receipt"


class LossKind(str, enum.Enum):
    """What was lost at a stage relative to the original BSON evidence."""

    NONE = "none"
    PRECISION = "precision"
    TYPE = "type"
    PRECISION_AND_TYPE = "precision_and_type"


# Stable stage codes.  The Chinese labels are used in the rendered report.
STAGE_SOURCE_WIRE = "source_bson_wire"
STAGE_SOURCE_DECODE = "source_bson_decode"
STAGE_PLAIN_COERCE = "plain_json_coerce"
STAGE_PLAIN_TEXT = "plain_json_text"
STAGE_PLAIN_PARSE = "plain_json_parse"
STAGE_PLAIN_REENCODE = "plain_reencode_bson"
STAGE_CANON_DUMP = "canonical_ejson_dump"
STAGE_CANON_LOAD = "canonical_ejson_load"
STAGE_CANON_REENCODE = "canonical_reencode_bson"
STAGE_POLICY = "policy_evaluation"

STAGE_LABELS_ZH: dict[str, str] = {
    STAGE_SOURCE_WIRE: "原始 BSON 线类型",
    STAGE_SOURCE_DECODE: "原始 BSON 解码",
    STAGE_PLAIN_COERCE: "普通 JSON 数值归一化(转 float64)",
    STAGE_PLAIN_TEXT: "普通 JSON 交接文本",
    STAGE_PLAIN_PARSE: "普通 JSON 读回解析",
    STAGE_PLAIN_REENCODE: "普通路径再入库 BSON 编码",
    STAGE_CANON_DUMP: "Canonical EJSON 导出",
    STAGE_CANON_LOAD: "Canonical EJSON 读回",
    STAGE_CANON_REENCODE: "Canonical 路径再入库 BSON 编码",
    STAGE_POLICY: "区间与入库资格判定",
}


@dataclasses.dataclass(frozen=True)
class SourceSpec:
    """Logical description of one measurement occurrence.

    ``token`` is the exact textual representation of the original numeric
    value: a decimal integer for int32/int64, a Decimal128 literal for
    Decimal128, and the shortest ``repr`` round-trip string for doubles.
    """

    occurrence_id: str
    device_id: str
    field: str
    kind: OriginalKind
    token: str | None = None
    receipt_text: str | None = None
    note: str = ""


@dataclasses.dataclass
class StageObservation:
    """One checkpoint on a handoff path."""

    stage: str
    label_zh: str
    carrier: str
    token: str | None
    decimal: str | None
    lineage_kind: str | None
    loss: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def ledger_dict(self) -> dict[str, Any]:
        """Compact checkpoint record persisted in the streaming ledger."""
        return {
            "stage": self.stage,
            "carrier": self.carrier,
            "token": self.token,
            "decimal": self.decimal,
            "lineage_kind": self.lineage_kind,
            "loss": self.loss,
        }


@dataclasses.dataclass
class PathResult:
    """Full stage trace and ingestion verdict for one path."""

    path: str
    stages: list[StageObservation]
    first_loss_stage: str | None
    first_loss_label_zh: str | None
    loss_kind: str
    final_wire_kind: str | None
    final_token: str | None
    final_decimal: str | None
    negative_zero: bool
    provable_low: str | None
    provable_high: str | None
    range_basis: str
    decision: str
    decision_reason: str
    eligibility_changed: bool
    endpoint_numeric_key: str | None
    endpoint_typed_key: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "stages": [stage.to_dict() for stage in self.stages],
            "first_loss_stage": self.first_loss_stage,
            "first_loss_label_zh": self.first_loss_label_zh,
            "loss_kind": self.loss_kind,
            "final_wire_kind": self.final_wire_kind,
            "final_token": self.final_token,
            "final_decimal": self.final_decimal,
            "negative_zero": self.negative_zero,
            "provable_low": self.provable_low,
            "provable_high": self.provable_high,
            "range_basis": self.range_basis,
            "decision": self.decision,
            "decision_reason": self.decision_reason,
            "eligibility_changed": self.eligibility_changed,
            "endpoint_numeric_key": self.endpoint_numeric_key,
            "endpoint_typed_key": self.endpoint_typed_key,
        }

    def ledger_dict(self) -> dict[str, Any]:
        result = self.to_dict()
        result["stages"] = [stage.ledger_dict() for stage in self.stages]
        return result


@dataclasses.dataclass
class LedgerRow:
    """One row of the actual ingestion detail ledger (one per occurrence)."""

    occurrence_id: str
    device_id: str
    field: str
    source_volume: str | None
    intended_kind: str
    original_kind: str
    evidence_status: str
    original_token: str | None
    original_decimal: str | None
    negative_zero: bool
    receipt_text: str | None
    receipt_claimed_token: str | None
    evidence_verified: bool
    note: str
    original_decision: str
    original_decision_reason: str
    plain: PathResult
    canonical: PathResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence_id": self.occurrence_id,
            "device_id": self.device_id,
            "field": self.field,
            "source_volume": self.source_volume,
            "intended_kind": self.intended_kind,
            "original_kind": self.original_kind,
            "evidence_status": self.evidence_status,
            "original_token": self.original_token,
            "original_decimal": self.original_decimal,
            "negative_zero": self.negative_zero,
            "receipt_text": self.receipt_text,
            "receipt_claimed_token": self.receipt_claimed_token,
            "evidence_verified": self.evidence_verified,
            "note": self.note,
            "original_decision": self.original_decision,
            "original_decision_reason": self.original_decision_reason,
            "plain": self.plain.ledger_dict(),
            "canonical": self.canonical.ledger_dict(),
        }

    def full_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        data["plain"] = self.plain.to_dict()
        data["canonical"] = self.canonical.to_dict()
        return data

    def result_projection(self) -> dict[str, Any]:
        """Return the order/sharding-invariant result payload.

        Physical packaging (``source_volume``) is excluded: splitting the
        archive into different volumes must not change the audit result for an
        occurrence.
        """
        data = self.to_dict()
        data.pop("source_volume")
        return data


@dataclasses.dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)
