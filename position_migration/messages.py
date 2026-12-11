"""Message envelopes, declaration extraction and generation projections.

An envelope keeps the *original* inbound message untouched (``raw`` / the
reconstructed ``original`` dict).  Extraction produces the position
declarations actually carried by the body and by the headers; the gateway
uses those declarations to arbitrate legacy attribution, header-only modern
messages and mixed conflicts.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from .model import (
    APPROVAL_KEYS,
    BIN_KEYS,
    POSITION_KEYS,
    SEGMENTS_KEYS,
    VERSION_KEYS,
    WAREHOUSE_KEYS,
    ExtendedAllocation,
    Position,
    _first_present,
    parse_version,
)

MESSAGE_ID_KEYS = (
    "message_id",
    "messageId",
    "message-id",
    "msg_id",
    "msgId",
    "id",
    "original_message_id",
    "原件编号",
    "原件号",
)
ISSUE_NO_KEYS = (
    "issue_no",
    "issue_number",
    "issue",
    "signing_no",
    "signing_number",
    "signing_issue_no",
    "signed_no",
    "dispatch_no",
    "dispatch_number",
    "delivery_no",
    "receipt_no",
    "serial_no",
    "issue_id",
    "签发收件号",
    "签发号",
    "签发编号",
    "收件号",
)
FORMAT_KEYS = (
    "format",
    "message_format",
    "format_version",
    "schema",
    "schema_version",
    "generation",
    "producer_generation",
    "contract",
    "contract_version",
    "envelope_format",
)
BODY_KEYS = ("body", "payload", "data", "content", "message_body")
HEADER_KEYS = ("headers", "header", "message_headers", "properties", "application_headers", "metadata")

LEGACY_FORMAT_TOKENS = {
    "legacy", "old", "v1", "1", "body", "body_contract",
    "legacy_body", "old_format", "旧", "旧版", "老",
}
MODERN_FORMAT_TOKENS = {
    "modern",
    "new",
    "v2",
    "2",
    "header",
    "header_contract",
    "modern_header",
    "new_format",
    "new_header",
    "新",
    "新版",
    "新客户",
}

SOURCE_BODY = "body"
SOURCE_HEADERS = "headers"
SOURCE_EXPLICIT = "explicit"


@dataclass(frozen=True)
class Declaration:
    """One actual position/allocation declaration found in an envelope."""

    source: str
    allocation: Any
    raw: Any = None

    def to_dict(self) -> dict:
        allocation = self.allocation.to_dict() if hasattr(self.allocation, "to_dict") else self.allocation
        return {"source": self.source, "declaration": allocation, "raw": _json_safe(self.raw)}


@dataclass
class Envelope:
    """A normalized view of one inbound message, preserving the original."""

    message_id: str
    issue_no: str
    body: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    format_hint: Optional[str] = None
    raw: Optional[dict] = None
    seq: int = 0

    @classmethod
    def from_any(cls, message: Any = None, **fields: Any) -> "Envelope":
        """Build an envelope from an ``Envelope``, a mapping, JSON text or kwargs."""
        if isinstance(message, Envelope):
            return message
        if isinstance(message, str):
            message = json.loads(message)
        if message is None:
            data: dict = dict(fields)
        elif isinstance(message, Mapping):
            data = dict(message)
            data.update({key: value for key, value in fields.items() if value is not None})
        elif hasattr(message, "body") or hasattr(message, "headers"):
            data = _object_to_data(message)
            data.update({key: value for key, value in fields.items() if value is not None})
        else:
            raise TypeError(f"cannot build envelope from {type(message)!r}")
        if fields and message is not None and not (hasattr(message, "body") or hasattr(message, "headers")):
            for key, value in fields.items():
                if value is not None:
                    data[key] = value

        body = _mapping_field(data, BODY_KEYS)
        headers = _mapping_field(data, HEADER_KEYS)
        if body is None:
            body = dict(data)
        if headers is None:
            headers = {}

        message_id = _first_present(data, MESSAGE_ID_KEYS)
        issue_no = _first_present(data, ISSUE_NO_KEYS)
        if issue_no is None and headers:
            issue_no = _first_present(headers, ISSUE_NO_KEYS)
        if message_id is None and headers:
            message_id = _first_present(headers, MESSAGE_ID_KEYS)
        if message_id is None:
            message_id = issue_no
        if issue_no is None:
            raise ValueError("envelope requires a signing issue number (issue_no / signing_no / ...)")
        if message_id is None:
            message_id = str(issue_no)

        format_hint = _first_present(data, FORMAT_KEYS)
        if format_hint is None and headers:
            format_hint = _first_present(headers, FORMAT_KEYS)

        return cls(
            message_id=str(message_id),
            issue_no=str(issue_no),
            body=body,
            headers=headers,
            format_hint=str(format_hint) if format_hint is not None else None,
            raw=copy.deepcopy(dict(data)),
        )

    def original(self) -> dict:
        """Return a JSON-safe deep copy of the original envelope."""
        if self.raw is not None:
            return copy.deepcopy(self.raw)
        return {
            "message_id": self.message_id,
            "issue_no": self.issue_no,
            "body": copy.deepcopy(self.body),
            "headers": copy.deepcopy(self.headers),
            **({"format": self.format_hint} if self.format_hint else {}),
        }

    def format_generation(self) -> Optional[str]:
        """Classify the explicit format hint as ``legacy`` or ``modern``."""
        if not self.format_hint:
            return None
        token = str(self.format_hint).strip().lower()
        if token in LEGACY_FORMAT_TOKENS:
            return "legacy"
        if token in MODERN_FORMAT_TOKENS:
            return "modern"
        if "legacy" in token or "old" in token or "body" in token:
            return "legacy"
        if "modern" in token or "new" in token or "header" in token:
            return "modern"
        return None

    def to_dict(self) -> dict:
        return {
            "message_id": self.message_id,
            "issue_no": self.issue_no,
            "body": _json_safe(self.body),
            "headers": _json_safe(self.headers),
            "format_hint": self.format_hint,
            "raw": _json_safe(self.raw),
            "seq": self.seq,
        }


def build_envelope(
    issue_no: str,
    *,
    message_id: Optional[str] = None,
    body: Optional[Mapping[str, Any]] = None,
    headers: Optional[Mapping[str, Any]] = None,
    format: Optional[str] = None,
    **extra: Any,
) -> Envelope:
    """Construct an :class:`Envelope` from explicit body/header contracts."""
    data: dict[str, Any] = {"issue_no": issue_no}
    if message_id is not None:
        data["message_id"] = message_id
    if body is not None:
        data["body"] = dict(body)
    if headers is not None:
        data["headers"] = dict(headers)
    if format is not None:
        data["format"] = format
    data.update(extra)
    return Envelope.from_any(data)


def legacy_envelope(
    issue_no: str,
    warehouse: Any,
    bin_no: Any,
    *,
    message_id: Optional[str] = None,
    extra_body: Optional[Mapping[str, Any]] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Envelope:
    """A legal old-generation message carrying the position in its body."""
    body: dict[str, Any] = {"warehouse": warehouse, "bin": parse_bin_value(bin_no)}
    if extra_body:
        body.update(dict(extra_body))
    data: dict[str, Any] = {
        "message_id": message_id or f"LEG-{issue_no}",
        "issue_no": issue_no,
        "format": "legacy_body",
        "body": body,
    }
    if extra:
        data.update(dict(extra))
    return Envelope.from_any(data)


def modern_header_envelope(
    issue_no: str,
    warehouse: Any,
    bin_no: Any,
    *,
    message_id: Optional[str] = None,
    extra_headers: Optional[Mapping[str, Any]] = None,
    body: Optional[Mapping[str, Any]] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Envelope:
    """A legal new-generation message carrying the position in its headers."""
    headers: dict[str, Any] = {"warehouse": warehouse, "bin": parse_bin_value(bin_no)}
    if extra_headers:
        headers.update(dict(extra_headers))
    data: dict[str, Any] = {
        "message_id": message_id or f"NEW-{issue_no}",
        "issue_no": issue_no,
        "format": "modern_header",
        "headers": headers,
        "body": dict(body) if body is not None else {},
    }
    if extra:
        data.update(dict(extra))
    return Envelope.from_any(data)


def mixed_conflict_envelope(
    issue_no: str,
    *,
    body_position: tuple[Any, Any] = ("A", 3),
    header_position: tuple[Any, Any] = ("B", 4),
    message_id: Optional[str] = None,
) -> Envelope:
    """A new-envelope item whose body and signed header disagree."""
    body_wh, body_bin = body_position
    header_wh, header_bin = header_position
    return Envelope.from_any(
        {
            "message_id": message_id or f"MIX-{issue_no}",
            "issue_no": issue_no,
            "format": "modern_header",
            "body": {"warehouse": body_wh, "bin": parse_bin_value(body_bin), "generation": "legacy_body_contract"},
            "headers": {"warehouse": header_wh, "bin": parse_bin_value(header_bin), "signed": True},
        }
    )


def extended_envelope(
    issue_no: str,
    *,
    approval_no: str = "E-12",
    version: Any = 2,
    segments: Sequence[tuple[Any, Any, Any]] = (("B", 4, 6), ("D", 2, 3)),
    carrier: str = "headers",
    message_id: Optional[str] = None,
    include_in_both: bool = False,
) -> Envelope:
    """A formal new-version extended allocation (default: E-12 revision 2)."""
    segment_payload = [
        {"warehouse": wh, "bin_start": start, "bin_end": end}
        for wh, start, end in segments
    ]
    allocation_payload = {
        "approval_no": approval_no,
        "version": parse_version(version),
        "segments": segment_payload,
    }
    headers: dict[str, Any] = {}
    body: dict[str, Any] = {}
    if carrier in ("headers", "both"):
        headers.update(
            {
                "approval_no": approval_no,
                "approval_version": parse_version(version),
                "version": parse_version(version),
                "position_segments": segment_payload,
                "segments": segment_payload,
            }
        )
    if carrier in ("body", "both"):
        body.update({"allocation": allocation_payload, **allocation_payload})
    if carrier == "both":
        body.update(allocation_payload)
        headers.update(allocation_payload)
    return Envelope.from_any(
        {
            "message_id": message_id or f"EXT-{issue_no}",
            "issue_no": issue_no,
            "format": "modern_header",
            "headers": headers,
            "body": body,
        }
    )


def parse_bin_value(value: Any) -> Any:
    from .model import parse_bin

    return parse_bin(value)


def extract_declarations(envelope: Envelope) -> list[Declaration]:
    """Extract every coherent allocation declaration from body and headers."""
    declarations: list[Declaration] = []
    body_claims = _claims_from_mapping(envelope.body, SOURCE_BODY)
    header_claims = _claims_from_mapping(envelope.headers, SOURCE_HEADERS)
    declarations.extend(body_claims)
    declarations.extend(header_claims)

    seen: set[tuple[str, str]] = set()
    unique: list[Declaration] = []
    for declaration in declarations:
        allocation_payload = (
            declaration.allocation.to_dict()
            if hasattr(declaration.allocation, "to_dict")
            else declaration.allocation
        )
        allocation_key = json.dumps(allocation_payload, sort_keys=True, ensure_ascii=False, default=str)
        key = (declaration.source, allocation_key)
        if key not in seen:
            seen.add(key)
            unique.append(declaration)
    return unique


def _claims_from_mapping(mapping: Mapping[str, Any], source: str) -> list[Declaration]:
    claims: list[Declaration] = []
    if not isinstance(mapping, Mapping):
        return claims

    extended = _try_extended(mapping)
    if extended is not None:
        claims.append(Declaration(source=source, allocation=extended, raw=copy.deepcopy(dict(mapping))))

    position = _try_position(mapping)
    if position is not None:
        claims.append(Declaration(source=source, allocation=position, raw=copy.deepcopy(dict(mapping))))

    nested = mapping.get("allocation")
    if isinstance(nested, Mapping):
        nested_extended = _try_extended(nested)
        if nested_extended is not None and not any(
            isinstance(item.allocation, ExtendedAllocation)
            and item.allocation.equivalent(nested_extended)
            for item in claims
        ):
            claims.append(Declaration(source=source, allocation=nested_extended, raw=copy.deepcopy(nested)))
        nested_position = _try_position(nested)
        if nested_position is not None and not any(
            isinstance(item.allocation, Position) and item.allocation.equivalent(nested_position)
            for item in claims
        ):
            claims.append(Declaration(source=source, allocation=nested_position, raw=copy.deepcopy(nested)))

    return claims


def _try_position(mapping: Mapping[str, Any]) -> Optional[Position]:
    warehouse = _first_present(mapping, WAREHOUSE_KEYS)
    bin_value = _first_present(mapping, BIN_KEYS)
    if warehouse is not None and bin_value is not None:
        try:
            return Position(warehouse=warehouse, bin=bin_value)
        except (ValueError, TypeError):
            return None
    for key in POSITION_KEYS:
        value = mapping.get(key)
        if value is not None and not isinstance(value, Mapping):
            try:
                return Position.parse(value)
            except (ValueError, TypeError):
                continue
    return None


def _try_extended(mapping: Mapping[str, Any]) -> Optional[ExtendedAllocation]:
    has_segments = _first_present(mapping, SEGMENTS_KEYS) is not None
    has_approval = _first_present(mapping, APPROVAL_KEYS) is not None
    if not (has_segments or (has_approval and _first_present(mapping, VERSION_KEYS) is not None)):
        return None
    try:
        return ExtendedAllocation.parse(mapping)
    except (ValueError, TypeError):
        return None


def project_modern_message(envelope: Envelope, allocation: Any) -> dict:
    """Build the wire message for the new/header subscription."""
    headers = copy.deepcopy(envelope.headers)
    body = copy.deepcopy(envelope.body)
    correlation = {
        "message_id": envelope.message_id,
        "issue_no": envelope.issue_no,
    }
    if isinstance(allocation, Position):
        headers["warehouse"] = allocation.warehouse
        headers["bin"] = allocation.bin
        headers.setdefault("contract", "modern_header")
        return {
            **correlation,
            "format": "modern_header",
            "headers": headers,
            "body": body,
        }
    if isinstance(allocation, ExtendedAllocation):
        payload = allocation.to_dict()
        headers["approval_no"] = allocation.approval_no
        headers["version"] = allocation.version
        headers["approval_version"] = allocation.version
        headers["position_segments"] = [segment.to_dict() for segment in allocation.segments]
        headers["segments"] = [segment.to_dict() for segment in allocation.segments]
        headers["contract"] = "modern_header_extended"
        body.setdefault("allocation", payload)
        body["approval_no"] = allocation.approval_no
        body["version"] = allocation.version
        body["segments"] = [segment.to_dict() for segment in allocation.segments]
        return {
            **correlation,
            "format": "modern_header_extended",
            "headers": headers,
            "body": body,
        }
    raise TypeError(f"unsupported allocation projection: {allocation!r}")


def project_legacy_compat_message(envelope: Envelope, position: Position) -> dict:
    """Project a modern header-only ordinary position into the old body contract.

    The compatible message keeps the original body contract with literal
    ``warehouse`` and ``bin`` fields equal to the canonical header position.
    The original envelope itself is never mutated.
    """
    body = copy.deepcopy(envelope.body)
    body["warehouse"] = position.warehouse
    body["bin"] = position.bin
    headers = copy.deepcopy(envelope.headers)
    return {
        "message_id": envelope.message_id,
        "issue_no": envelope.issue_no,
        "format": "legacy_body_compat",
        "contract": "legacy_body",
        "body": body,
        "headers": headers,
    }


def build_undeliverable_receipt(envelope: Envelope, allocation: ExtendedAllocation) -> dict:
    """The receipt the legacy exit can deliver for an extended formal item.

    The old contract cannot express the multi-segment allocation, so the old
    subscription receives an undeliverable receipt plus the original item
    number; the full allocation remains queryable in the ledger.
    """
    return {
        "message_id": f"UNDELIV-{envelope.message_id}",
        "receipt_type": "undeliverable",
        "kind": "undeliverable_receipt",
        "issue_no": envelope.issue_no,
        "original_message_id": envelope.message_id,
        "approval_no": allocation.approval_no,
        "version": allocation.version,
        "reason": "extended_position_not_representable_in_legacy_body_contract",
        "reason_text": "扩展仓位含多仓多段范围，旧版正文契约无法表示，仅可交付不可交付回执与原件编号",
        "segments": [segment.to_dict() for segment in allocation.segments],
        "deliverable_to_legacy": False,
    }


def _mapping_field(data: Mapping[str, Any], keys: Sequence[str]) -> Optional[dict]:
    for key in keys:
        value = data.get(key)
        if isinstance(value, Mapping):
            return dict(value)
    return None


def _object_to_data(obj: Any) -> dict:
    """Coerce a message-like object (e.g. a kombu ``Message``) into a data dict."""
    data: dict[str, Any] = {}
    properties = getattr(obj, "properties", None)
    if isinstance(properties, Mapping):
        data.update(dict(properties))
    headers = getattr(obj, "headers", None)
    if isinstance(headers, Mapping):
        data["headers"] = dict(headers)
    for attr in ("message_id", "issue_no", "signing_no", "format"):
        value = getattr(obj, attr, None)
        if value is not None:
            data[attr] = value
    body = getattr(obj, "body", None)
    if body is not None:
        decoded = body
        if isinstance(body, bytes):
            text = body.decode("utf-8", errors="replace")
            try:
                decoded = json.loads(text)
            except (ValueError, TypeError):
                decoded = text
        elif isinstance(body, str):
            try:
                decoded = json.loads(body)
            except (ValueError, TypeError):
                decoded = body
        if isinstance(decoded, Mapping):
            data["body"] = dict(decoded)
        else:
            data["body"] = {"payload": decoded}
    return data


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
