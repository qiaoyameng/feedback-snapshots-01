"""Canonical JSON, digests, and local HMAC signatures."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


SIGNATURE_KEY = "signature"


def canonical_bytes(value: Any) -> bytes:
    """Serialize JSON-compatible data in a stable canonical form."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_digest(value: Any) -> str:
    """Return a prefixed SHA-256 digest of canonical JSON or raw bytes."""
    raw = value if isinstance(value, bytes) else canonical_bytes(value)
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def unsigned_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy without its top-level signature member."""
    return {key: value for key, value in document.items() if key != SIGNATURE_KEY}


def sign_value(secret: bytes, value: Any) -> str:
    return hmac.new(secret, value if isinstance(value, bytes) else canonical_bytes(value), hashlib.sha256).hexdigest()


def _signature_payload(document: Mapping[str, Any]) -> dict[str, Any]:
    signature = document.get(SIGNATURE_KEY)
    if not isinstance(signature, Mapping):
        raise ValueError("document has no signature object")
    metadata = {key: value for key, value in signature.items() if key != "value"}
    return unsigned_document(document) | {SIGNATURE_KEY: metadata}


def sign_document(
    secret: bytes,
    document: Mapping[str, Any],
    key_id: str,
    signed_at: str,
) -> dict[str, Any]:
    """Attach a detached HMAC-SHA256 signature covering signature metadata."""
    signed = dict(document)
    signed[SIGNATURE_KEY] = {
        "alg": "hmac-sha256",
        "keyId": key_id,
        "signedAt": signed_at,
    }
    signed[SIGNATURE_KEY]["value"] = sign_value(secret, _signature_payload(signed))
    return signed


def verify_document(document: Mapping[str, Any], secret: bytes) -> bool:
    signature = document.get(SIGNATURE_KEY)
    if not isinstance(signature, Mapping):
        return False
    if signature.get("alg") != "hmac-sha256":
        return False
    if not isinstance(signature.get("signedAt"), str):
        return False
    expected = sign_value(secret, _signature_payload(document))
    return hmac.compare_digest(str(signature.get("value", "")), expected)


def load_key(keys_dir: Path, key_id: str) -> bytes:
    """Load a local signing key and verify its declared key id."""
    key_doc = json.loads((keys_dir / f"{key_id}.json").read_text(encoding="utf-8"))
    if key_doc.get("keyId") != key_id:
        raise ValueError(f"key id mismatch for {key_id}")
    if key_doc.get("alg") != "hmac-sha256":
        raise ValueError(f"unsupported key algorithm for {key_id}")
    secret = key_doc.get("secret")
    if not isinstance(secret, str) or not secret:
        raise ValueError(f"missing local secret for {key_id}")
    return secret.encode("utf-8")


def parse_time(value: str) -> datetime:
    """Parse an RFC 3339 timestamp and require an explicit UTC offset."""
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp lacks an offset: {value}")
    return parsed.astimezone(timezone.utc)


def format_time(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("refusing to format a naive timestamp")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
