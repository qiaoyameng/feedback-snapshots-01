"""Stage-by-stage handoff replay and first-loss detection.

Two archival tools are replayed against the same original BSON volume:

* :class:`PlainJSONTool` models the legacy "plain JSON" archive tool.  Plain
  JSON has no int32/int64/Decimal128 distinction, and this tool's measurement
  schema normalises every reading to a JSON number carried as binary64
  (``float``).  That is exactly the stage at which the boundary Decimal128
  pair and the 2**53+1 int64 lose precision/type.
* :class:`CanonicalEJSONTool` uses PyMongo's real Canonical Extended JSON
  options (``bson.json_util.CANONICAL_JSON_OPTIONS``), which wraps
  ``$numberInt`` / ``$numberLong`` / ``$numberDouble`` /
  ``$numberDecimal`` and preserves the exact value and type lineage.

Every checkpoint records the carrier, the exact carried token/decimal and the
loss relative to the proven source.  The first checkpoint whose verdict is
not ``none`` is the item's first precision/type-loss stage.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import bson
from bson import json_util as ju
from bson.decimal128 import Decimal128
from bson.int64 import Int64

from .bson_wire import (
    WIRE_STRING,
    WIRE_TYPE_TO_KIND,
    find_top_level_type,
)
from .model import (
    STAGE_CANON_DUMP,
    STAGE_CANON_LOAD,
    STAGE_CANON_REENCODE,
    STAGE_LABELS_ZH,
    STAGE_PLAIN_COERCE,
    STAGE_PLAIN_PARSE,
    STAGE_PLAIN_REENCODE,
    STAGE_PLAIN_TEXT,
    STAGE_POLICY,
    STAGE_SOURCE_DECODE,
    STAGE_SOURCE_WIRE,
    Decision,
    EvidenceStatus,
    LedgerRow,
    LossKind,
    OriginalKind,
    PathId,
    PathResult,
    SourceSpec,
    StageObservation,
)
from .policy import (
    DEFAULT_POLICY,
    RangePolicy,
    decimal_text,
    float_rounding_envelope,
    is_negative_zero_decimal,
    is_negative_zero_float,
    numeric_key,
    parse_display_token,
)

READING_FIELD = "reading"
RECEIPT_FIELD = "receipt_display"
_MISSING = object()

_WRAPPER_KIND = {
    "$numberInt": OriginalKind.BSON_INT32.value,
    "$numberLong": OriginalKind.BSON_INT64.value,
    "$numberDouble": OriginalKind.BSON_DOUBLE.value,
    "$numberDecimal": OriginalKind.BSON_DECIMAL128.value,
}


@dataclass
class Signature:
    """The exact evidence carried at a stage."""

    kind: str | None
    token: str | None
    decimal: Decimal | None
    negative_zero: bool
    float_value: float | None = None


class PlainJSONTool:
    """The lossy plain-JSON archival tool (all readings -> binary64 numbers)."""

    path_id = PathId.PLAIN_JSON.value

    @staticmethod
    def normalize_reading(value: Any) -> Any:
        if isinstance(value, Decimal128):
            return float(value.to_decimal())
        if isinstance(value, Int64):
            return float(int(value))
        if isinstance(value, int):
            return float(value)
        if isinstance(value, float):
            return value
        if value is None:
            return None
        # Receipts and other strings pass through unchanged.
        return value

    def normalize_document(self, doc: dict[str, Any]) -> dict[str, Any]:
        row = dict(doc)
        if READING_FIELD in row:
            row[READING_FIELD] = self.normalize_reading(row[READING_FIELD])
        return row

    def export_document(self, doc: dict[str, Any]) -> str:
        row = self.normalize_document(doc)
        return json.dumps(row, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def parse(text: str) -> dict[str, Any]:
        return json.loads(text)


class CanonicalEJSONTool:
    """The type-preserving Canonical Extended JSON archival tool."""

    path_id = PathId.CANONICAL_EJSON.value
    options = ju.CANONICAL_JSON_OPTIONS

    def export_document(self, doc: dict[str, Any]) -> str:
        return ju.dumps(doc, json_options=self.options)

    @staticmethod
    def parse(text: str) -> dict[str, Any]:
        return ju.loads(text)

    def fragment(self, field: str, value: Any) -> str:
        """Return the EJSON expression for one field value (without the key)."""
        singleton = {field: value}
        text = ju.dumps(singleton, json_options=self.options)
        prefix = "{" + json.dumps(field) + ": "
        if not text.startswith(prefix):  # pragma: no cover - defensive
            return text
        return text[len(prefix) : -1]


@dataclass
class SourceFacts:
    spec: SourceSpec
    raw: bytes
    doc: dict[str, Any]
    field_name: str
    wire_type: int | None
    observed_kind: OriginalKind
    status: EvidenceStatus
    orig_token: str | None
    orig_decimal: Decimal | None
    orig_negative_zero: bool
    claimed_receipt: Decimal | None
    original_decision: Decision
    original_reason: str


def kind_for_wire(type_byte: int | None) -> OriginalKind | None:
    if type_byte is None:
        return None
    if type_byte in WIRE_TYPE_TO_KIND:
        return WIRE_TYPE_TO_KIND[type_byte]
    if type_byte == WIRE_STRING:
        return OriginalKind.DISPLAY_RECEIPT
    return None


def signature_from_python(value: Any) -> Signature:
    if value is _MISSING:
        return Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
    if value is None:
        return Signature(OriginalKind.BSON_NULL.value, "null", None, False)
    if isinstance(value, Int64):
        decimal = Decimal(int(value))
        return Signature(OriginalKind.BSON_INT64.value, str(int(value)), decimal, False)
    if isinstance(value, Decimal128):
        decimal = value.to_decimal()
        return Signature(
            OriginalKind.BSON_DECIMAL128.value,
            str(value),
            decimal,
            is_negative_zero_decimal(decimal),
        )
    if isinstance(value, float):
        return Signature(
            OriginalKind.BSON_DOUBLE.value,
            repr(value),
            Decimal.from_float(value),
            is_negative_zero_float(value),
            float_value=value,
        )
    if isinstance(value, int):
        # Plain ints decoded from BSON int32 (or produced by $numberInt).
        return Signature(OriginalKind.BSON_INT32.value, str(value), Decimal(value), False)
    if isinstance(value, str):
        return Signature(OriginalKind.DISPLAY_RECEIPT.value, value, None, False)
    return Signature(type(value).__name__, repr(value), None, False)


def signature_from_bson(raw: bytes, field_name: str) -> Signature:
    wire_type = find_top_level_type(raw, field_name)
    kind = kind_for_wire(wire_type)
    if kind is OriginalKind.NOT_REPORTED or wire_type is None:
        return Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
    doc = bson.decode(raw)
    if field_name not in doc:
        return Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
    return signature_from_python(doc[field_name])


def build_source_facts(
    spec: SourceSpec, raw: bytes, policy: RangePolicy = DEFAULT_POLICY
) -> SourceFacts:
    doc = bson.decode(raw)

    if RECEIPT_FIELD in doc or spec.kind is OriginalKind.DISPLAY_RECEIPT:
        field_name = RECEIPT_FIELD
        wire_type = find_top_level_type(raw, field_name)
        receipt_text = spec.receipt_text or doc.get(RECEIPT_FIELD, "")
        claimed = parse_display_token(receipt_text) if receipt_text else None
        return SourceFacts(
            spec=spec,
            raw=raw,
            doc=doc,
            field_name=field_name,
            wire_type=wire_type,
            observed_kind=OriginalKind.DISPLAY_RECEIPT,
            status=EvidenceStatus.DISPLAY_RECEIPT_ONLY,
            orig_token=receipt_text,
            orig_decimal=None,
            orig_negative_zero=False,
            claimed_receipt=claimed,
            original_decision=Decision.HOLD_UNVERIFIED_RECEIPT,
            original_reason="历史件仅有显示回条，未经原始 BSON 确证，保留原证据并挂起",
        )

    field_name = READING_FIELD
    wire_type = find_top_level_type(raw, field_name)
    if wire_type is None:
        return SourceFacts(
            spec=spec,
            raw=raw,
            doc=doc,
            field_name=field_name,
            wire_type=None,
            observed_kind=OriginalKind.NOT_REPORTED,
            status=EvidenceStatus.NOT_REPORTED,
            orig_token=None,
            orig_decimal=None,
            orig_negative_zero=False,
            claimed_receipt=None,
            original_decision=Decision.HOLD_NOT_REPORTED,
            original_reason="源档案未上报 reading 字段",
        )

    kind = kind_for_wire(wire_type)
    if kind is OriginalKind.BSON_NULL:
        return SourceFacts(
            spec=spec,
            raw=raw,
            doc=doc,
            field_name=field_name,
            wire_type=wire_type,
            observed_kind=OriginalKind.BSON_NULL,
            status=EvidenceStatus.EXPLICIT_NULL,
            orig_token="null",
            orig_decimal=None,
            orig_negative_zero=False,
            claimed_receipt=None,
            original_decision=Decision.HOLD_EXPLICIT_NULL,
            original_reason="源档案明确上报 null（显式空值）",
        )

    signature = signature_from_python(doc[field_name])
    assert signature.decimal is not None  # numeric BSON kind
    decision, reason = policy.evaluate(signature.decimal)
    return SourceFacts(
        spec=spec,
        raw=raw,
        doc=doc,
        field_name=field_name,
        wire_type=wire_type,
        observed_kind=kind or spec.kind,
        status=EvidenceStatus.NUMERIC_BSON,
        orig_token=signature.token,
        orig_decimal=signature.decimal,
        orig_negative_zero=signature.negative_zero,
        claimed_receipt=None,
        original_decision=decision,
        original_reason=reason,
    )


def _loss_vs_source(facts: SourceFacts, sig: Signature) -> str:
    """Compare a stage's carried evidence with the proven source evidence."""
    if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
        # The receipt string is evidence, not a numeric lineage; string
        # transport preserves it exactly.
        return (
            LossKind.NONE.value
            if sig.kind == OriginalKind.DISPLAY_RECEIPT.value
            else LossKind.TYPE.value
        )
    if facts.status in (EvidenceStatus.NOT_REPORTED, EvidenceStatus.EXPLICIT_NULL):
        return LossKind.NONE.value if sig.kind == facts.observed_kind.value else LossKind.TYPE.value

    type_lost = sig.kind != facts.observed_kind.value
    value_lost = (
        sig.decimal is None
        or facts.orig_decimal is None
        or sig.decimal != facts.orig_decimal
        or sig.negative_zero != facts.orig_negative_zero
    )
    if type_lost and value_lost:
        return LossKind.PRECISION_AND_TYPE.value
    if value_lost:
        return LossKind.PRECISION.value
    if type_lost:
        return LossKind.TYPE.value
    return LossKind.NONE.value


def _obs(stage: str, carrier: str, sig: Signature, loss: str, detail: str = "") -> StageObservation:
    return StageObservation(
        stage=stage,
        label_zh=STAGE_LABELS_ZH[stage],
        carrier=carrier,
        token=sig.token,
        decimal=decimal_text(sig.decimal) if sig.decimal is not None else None,
        lineage_kind=sig.kind,
        loss=loss,
        detail=detail,
    )


def _first_loss(stages: list[StageObservation]) -> tuple[str | None, str | None, str]:
    for stage in stages:
        if stage.loss != LossKind.NONE.value and stage.stage != STAGE_POLICY:
            return stage.stage, stage.label_zh, stage.loss
    return None, None, LossKind.NONE.value


def _provable_range(
    facts: SourceFacts, path_id: PathId, final_sig: Signature, loss_kind: str
) -> tuple[str | None, str | None, str]:
    if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
        if facts.claimed_receipt is not None:
            text = decimal_text(facts.claimed_receipt)
            return text, text, "display_receipt_claim_unverified"
        return None, None, "display_receipt_unparseable"
    if facts.status in (EvidenceStatus.NOT_REPORTED, EvidenceStatus.EXPLICIT_NULL):
        return None, None, "no_numeric_evidence"

    assert final_sig.decimal is not None
    if path_id is PathId.CANONICAL_EJSON and loss_kind == LossKind.NONE.value:
        text = decimal_text(final_sig.decimal)
        return text, text, "canonical_ejson_exact_type_preserved"
    if facts.observed_kind is OriginalKind.BSON_DOUBLE and loss_kind == LossKind.NONE.value:
        text = decimal_text(final_sig.decimal)
        return text, text, "binary64_roundtrip_exact"
    if final_sig.float_value is not None:
        low, high = float_rounding_envelope(final_sig.float_value)
        return decimal_text(low), decimal_text(high), "float64_nearest_rounding_envelope"
    text = decimal_text(final_sig.decimal)
    return text, text, "exact_carrier"


def _endpoint_keys(facts: SourceFacts, sig: Signature) -> tuple[str | None, str | None]:
    if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
        numeric_key_value = (
            f"display_claim:{numeric_key(facts.claimed_receipt)}"
            if facts.claimed_receipt is not None
            else "display_claim:unparsed"
        )
    elif facts.status is EvidenceStatus.NOT_REPORTED:
        numeric_key_value = "not_reported"
    elif facts.status is EvidenceStatus.EXPLICIT_NULL:
        numeric_key_value = "bson_null"
    elif sig.decimal is not None:
        numeric_key_value = numeric_key(sig.decimal)
    else:
        numeric_key_value = None
    typed_key = f"{sig.kind or 'unknown'}:{sig.token if sig.token is not None else ''}"
    return numeric_key_value, typed_key


def _decision_for(facts: SourceFacts, sig: Signature, policy: RangePolicy) -> tuple[Decision, str]:
    if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
        return Decision.HOLD_UNVERIFIED_RECEIPT, facts.original_reason
    if facts.status is EvidenceStatus.NOT_REPORTED:
        return Decision.HOLD_NOT_REPORTED, facts.original_reason
    if facts.status is EvidenceStatus.EXPLICIT_NULL:
        return Decision.HOLD_EXPLICIT_NULL, facts.original_reason
    assert sig.decimal is not None
    return policy.evaluate(sig.decimal)


def _finalize_path(
    path_id: PathId,
    stages: list[StageObservation],
    facts: SourceFacts,
    final_sig: Signature,
    policy: RangePolicy,
) -> PathResult:
    first_stage, first_label, loss_kind = _first_loss(stages)
    decision, reason = _decision_for(facts, final_sig, policy)
    stages.append(
        StageObservation(
            stage=STAGE_POLICY,
            label_zh=STAGE_LABELS_ZH[STAGE_POLICY],
            carrier="range_policy",
            token=decision.value,
            decimal=decimal_text(final_sig.decimal) if final_sig.decimal is not None else None,
            lineage_kind=final_sig.kind,
            loss=LossKind.NONE.value,
            detail=reason,
        )
    )
    low, high, basis = _provable_range(facts, path_id, final_sig, loss_kind)
    numeric_key_value, typed_key = _endpoint_keys(facts, final_sig)
    return PathResult(
        path=path_id.value,
        stages=stages,
        first_loss_stage=first_stage,
        first_loss_label_zh=first_label,
        loss_kind=loss_kind,
        final_wire_kind=final_sig.kind,
        final_token=final_sig.token,
        final_decimal=decimal_text(final_sig.decimal) if final_sig.decimal is not None else None,
        negative_zero=final_sig.negative_zero,
        provable_low=low,
        provable_high=high,
        range_basis=basis,
        decision=decision.value,
        decision_reason=reason,
        eligibility_changed=decision != facts.original_decision,
        endpoint_numeric_key=numeric_key_value,
        endpoint_typed_key=typed_key,
    )


def _source_stages(facts: SourceFacts) -> list[StageObservation]:
    wire_sig = Signature(
        kind=facts.observed_kind.value,
        token=facts.orig_token,
        decimal=facts.orig_decimal,
        negative_zero=facts.orig_negative_zero,
    )
    wire_carrier = (
        f"bson_wire_type=0x{facts.wire_type:02x}"
        if facts.wire_type is not None
        else "bson_wire=<absent>"
    )
    decode_value = facts.doc.get(facts.field_name, _MISSING)
    decode_sig = signature_from_python(decode_value)
    decode_carrier = (
        f"python:{type(decode_value).__name__}" if decode_value is not _MISSING else "field absent"
    )
    return [
        _obs(
            STAGE_SOURCE_WIRE,
            wire_carrier,
            wire_sig,
            LossKind.NONE.value,
            detail="从归档 BSON 字节读取的顶层类型字节",
        ),
        _obs(
            STAGE_SOURCE_DECODE,
            decode_carrier,
            decode_sig,
            LossKind.NONE.value,
            detail="bson.decode 后的 Python 承载类型",
        ),
    ]


def trace_plain_json(facts: SourceFacts, policy: RangePolicy = DEFAULT_POLICY) -> PathResult:
    tool = PlainJSONTool()
    stages = _source_stages(facts)

    # Stage 1: naive numeric normalisation (the first lossy operation).
    if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
        coerced_value: Any = facts.doc.get(RECEIPT_FIELD, "")
        coerced_sig = signature_from_python(coerced_value)
        carrier = "python:str (receipt text passthrough)"
    elif facts.status is EvidenceStatus.NOT_REPORTED:
        coerced_value = _MISSING
        coerced_sig = Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
        carrier = "field absent"
    elif facts.status is EvidenceStatus.EXPLICIT_NULL:
        coerced_value = None
        coerced_sig = Signature(OriginalKind.BSON_NULL.value, "null", None, False)
        carrier = "python:NoneType"
    else:
        coerced_value = PlainJSONTool.normalize_reading(facts.doc[READING_FIELD])
        coerced_sig = signature_from_python(coerced_value)
        carrier = "python:float (all readings normalised to binary64)"
    stages.append(
        _obs(
            STAGE_PLAIN_COERCE,
            carrier,
            coerced_sig,
            _loss_vs_source(facts, coerced_sig),
            detail="普通 JSON 工具的测量值归一化策略",
        )
    )

    # Stage 2: actual plain JSON text artifact.
    row = tool.normalize_document(facts.doc)
    text = tool.export_document(facts.doc)
    if facts.field_name in row:
        fragment = json.dumps(row[facts.field_name], ensure_ascii=False)
        text_sig = signature_from_python(json.loads(fragment))
        text_carrier = (
            "plain_json:number"
            if facts.status is EvidenceStatus.NUMERIC_BSON
            else (
                "plain_json:null"
                if facts.status is EvidenceStatus.EXPLICIT_NULL
                else "plain_json:string"
            )
        )
    else:
        fragment = "<absent>"
        text_sig = Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
        text_carrier = "plain_json:<key absent>"
    stages.append(
        StageObservation(
            stage=STAGE_PLAIN_TEXT,
            label_zh=STAGE_LABELS_ZH[STAGE_PLAIN_TEXT],
            carrier=text_carrier,
            token=fragment,
            decimal=decimal_text(text_sig.decimal) if text_sig.decimal is not None else None,
            lineage_kind=coerced_sig.kind,
            loss=_loss_vs_source(facts, text_sig),
            detail=f"artifact line: {text[:160]}",
        )
    )

    # Stage 3: read the plain JSON back with a standard JSON parser.
    parsed = tool.parse(text)
    parsed_value = parsed.get(facts.field_name, _MISSING)
    parsed_sig = signature_from_python(parsed_value)
    stages.append(
        _obs(
            STAGE_PLAIN_PARSE,
            f"json.loads -> {type(parsed_value).__name__}",
            parsed_sig,
            _loss_vs_source(facts, parsed_sig),
        )
    )

    # Stage 4: re-encode the read-back document as BSON for ingestion.
    re_raw = bson.encode(parsed)
    re_sig = signature_from_bson(re_raw, facts.field_name)
    re_wt = find_top_level_type(re_raw, facts.field_name)
    stages.append(
        _obs(
            STAGE_PLAIN_REENCODE,
            f"bson.encode wire=0x{re_wt:02x}" if re_wt is not None else "bson.encode <absent>",
            re_sig,
            _loss_vs_source(facts, re_sig),
            detail="再入库 BSON 的实际线类型",
        )
    )

    return _finalize_path(PathId.PLAIN_JSON, stages, facts, re_sig, policy)


def _artifact_fragment(text: str, field: str, tool: CanonicalEJSONTool) -> str:
    """Extract the JSON expression of ``field`` from a one-line artifact.

    Source documents place the measured field last and contain no other
    nested values, so the field's expression is the suffix after its key
    marker.  Falls back to a singleton dump if the marker layout differs.
    """
    marker = json.dumps(field) + ": "
    index = text.rfind(marker)
    if index < 0:  # pragma: no cover - defensive for unusual document shapes
        return tool.fragment(field, None)
    start = index + len(marker)
    remainder = text[start:]
    return remainder.removesuffix("}")


def trace_canonical_ejson(facts: SourceFacts, policy: RangePolicy = DEFAULT_POLICY) -> PathResult:
    tool = CanonicalEJSONTool()
    stages = _source_stages(facts)

    # Stage 1: Canonical Extended JSON dump; the wrapper declares the type.
    text = tool.export_document(facts.doc)
    value_for_fragment = facts.doc.get(facts.field_name, _MISSING)
    source_value_sig = (
        signature_from_python(value_for_fragment)
        if value_for_fragment is not _MISSING
        else Signature(OriginalKind.NOT_REPORTED.value, None, None, False)
    )
    if value_for_fragment is _MISSING:
        fragment = "<absent>"
        dump_lineage = OriginalKind.NOT_REPORTED.value
        carrier = "canonical_ejson:<key absent>"
    elif facts.status is EvidenceStatus.EXPLICIT_NULL:
        fragment = "null"
        dump_lineage = OriginalKind.BSON_NULL.value
        carrier = "canonical_ejson:null"
    else:
        fragment = _artifact_fragment(text, facts.field_name, tool)
        wrapper = next((key for key in _WRAPPER_KIND if key in fragment), None)
        if facts.status is EvidenceStatus.DISPLAY_RECEIPT_ONLY:
            dump_lineage = OriginalKind.DISPLAY_RECEIPT.value
            carrier = "canonical_ejson:string"
        else:
            dump_lineage = (
                _WRAPPER_KIND[wrapper] if wrapper is not None else (source_value_sig.kind or "")
            )
            carrier = f"canonical_ejson:{wrapper or 'bare'}"
    dump_stage_sig = Signature(
        kind=dump_lineage,
        token=fragment if fragment != "<absent>" else source_value_sig.token,
        decimal=source_value_sig.decimal,
        negative_zero=source_value_sig.negative_zero,
        float_value=source_value_sig.float_value,
    )
    stages.append(
        _obs(
            STAGE_CANON_DUMP,
            carrier,
            dump_stage_sig,
            _loss_vs_source(facts, dump_stage_sig),
            detail=f"artifact line: {text[:160]}",
        )
    )

    # Stage 2: parse the Canonical EJSON back.
    parsed = tool.parse(text)
    parsed_value = parsed.get(facts.field_name, _MISSING)
    parsed_sig = signature_from_python(parsed_value)
    stages.append(
        _obs(
            STAGE_CANON_LOAD,
            f"json_util.loads -> {type(parsed_value).__name__}",
            parsed_sig,
            _loss_vs_source(facts, parsed_sig),
        )
    )

    # Stage 3: re-encode as BSON for ingestion and read the authoritative wire type.
    re_raw = bson.encode(parsed)
    re_sig = signature_from_bson(re_raw, facts.field_name)
    re_wt = find_top_level_type(re_raw, facts.field_name)
    stages.append(
        _obs(
            STAGE_CANON_REENCODE,
            f"bson.encode wire=0x{re_wt:02x}" if re_wt is not None else "bson.encode <absent>",
            re_sig,
            _loss_vs_source(facts, re_sig),
            detail="再入库 BSON 的实际线类型",
        )
    )

    return _finalize_path(PathId.CANONICAL_EJSON, stages, facts, re_sig, policy)


def spec_from_raw(raw: bytes) -> SourceSpec:
    """Reconstruct a :class:`SourceSpec` from an archived BSON document."""
    doc = bson.decode(raw)
    occurrence_id = str(doc.get("_id", ""))
    device_id = str(doc.get("device_id", ""))
    field = str(doc.get("field", "temperature_c"))

    if RECEIPT_FIELD in doc:
        receipt = doc.get(RECEIPT_FIELD)
        return SourceSpec(
            occurrence_id=occurrence_id,
            device_id=device_id,
            field=field,
            kind=OriginalKind.DISPLAY_RECEIPT,
            receipt_text=str(receipt) if receipt is not None else "",
        )

    wire_type = find_top_level_type(raw, READING_FIELD)
    kind = kind_for_wire(wire_type) or OriginalKind.NOT_REPORTED
    token: str | None = None
    if READING_FIELD in doc:
        if kind is OriginalKind.BSON_NULL:
            token = "null"
        elif kind in (
            OriginalKind.BSON_INT32,
            OriginalKind.BSON_INT64,
            OriginalKind.BSON_DOUBLE,
            OriginalKind.BSON_DECIMAL128,
        ):
            token = signature_from_python(doc[READING_FIELD]).token
    return SourceSpec(
        occurrence_id=occurrence_id,
        device_id=device_id,
        field=field,
        kind=kind,
        token=token,
    )


def process_raw_document(
    raw: bytes,
    spec: SourceSpec | None = None,
    *,
    source_volume: str | None = None,
    policy: RangePolicy = DEFAULT_POLICY,
) -> LedgerRow:
    """Run the full dual-path regression for one source BSON document."""
    if spec is None:
        spec = spec_from_raw(raw)
    facts = build_source_facts(spec, raw, policy)
    plain = trace_plain_json(facts, policy)
    canonical = trace_canonical_ejson(facts, policy)
    return LedgerRow(
        occurrence_id=spec.occurrence_id,
        device_id=spec.device_id,
        field=spec.field,
        source_volume=source_volume,
        intended_kind=spec.kind.value,
        original_kind=facts.observed_kind.value,
        evidence_status=facts.status.value,
        original_token=facts.orig_token,
        original_decimal=decimal_text(facts.orig_decimal)
        if facts.orig_decimal is not None
        else None,
        negative_zero=facts.orig_negative_zero,
        receipt_text=spec.receipt_text,
        receipt_claimed_token=decimal_text(facts.claimed_receipt)
        if facts.claimed_receipt is not None
        else None,
        evidence_verified=spec.kind is not OriginalKind.DISPLAY_RECEIPT,
        note=spec.note,
        original_decision=facts.original_decision.value,
        original_decision_reason=facts.original_reason,
        plain=plain,
        canonical=canonical,
    )
