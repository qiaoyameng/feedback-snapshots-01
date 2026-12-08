"""
Issued time-supplement credentials.

When a historical event originally lacked an explicit business time, a later
``TimeSupplement`` can attach a signed business moment.  The credential is an
HMAC-SHA256 signature over a canonical JSON representation of the supplement
fields, issued by a registered issuer/key pair.  Verification is strict:
unknown issuers, unknown key ids, tampered fields and bad signatures all raise
:class:`SupplementVerificationError` and never change the event's pending
state.

The design uses only the Python standard library so the migration ledger has
no extra runtime dependency beyond the CloudEvents SDK.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping

from cloudevents.migration.errors import SupplementVerificationError
from cloudevents.migration.time_evidence import utc_now_iso


def canonical_json(payload: Mapping[str, Any]) -> bytes:
    """Stable canonical JSON used as the signing input."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


@dataclass(frozen=True)
class IssuerKey:
    """An issuer credential used to sign and verify time supplements."""

    issuer: str
    key_id: str
    secret: bytes

    @classmethod
    def from_secret_text(cls, issuer: str, key_id: str, secret: str) -> "IssuerKey":
        return cls(issuer=issuer, key_id=key_id, secret=secret.encode("utf-8"))

    def sign(self, payload: Mapping[str, Any] | bytes | str) -> str:
        if isinstance(payload, Mapping):
            message = canonical_json(payload)
        elif isinstance(payload, str):
            message = payload.encode("utf-8")
        else:
            message = bytes(payload)
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()

    def verify(self, payload: Mapping[str, Any] | bytes | str, signature: str) -> bool:
        expected = self.sign(payload)
        return bool(signature) and hmac.compare_digest(expected, signature or "")


@dataclass
class TimeSupplement:
    """
    A late, credentialed claim about an event's business time.

    The signature covers every field except ``signature`` (and the optional
    compact ``credential`` token).  ``time`` is an RFC 3339 token that may
    carry the business offset; ``business_date`` may be asserted by the issuer
    directly (the booking date after evidence).
    """

    event_source: str
    event_id: str
    time: str
    issuer: str
    key_id: str
    signature: str = ""
    business_date: str | None = None
    issued_at: str | None = None
    credential: str | None = None
    note: str | None = None

    def signing_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("signature", None)
        payload.pop("credential", None)
        return {key: value for key, value in payload.items() if value is not None}

    def sign_with(
        self, key: IssuerKey, *, issued_at: str | None = None
    ) -> "TimeSupplement":
        if key.issuer != self.issuer or key.key_id != self.key_id:
            raise SupplementVerificationError(
                "Signing key does not match supplement issuer/key_id"
            )
        if issued_at is not None:
            self.issued_at = issued_at
        elif self.issued_at is None:
            self.issued_at = utc_now_iso()
        self.signature = key.sign(self.signing_payload())
        self.credential = self.compact_credential()
        return self

    def compact_credential(self) -> str:
        return f"hmac-sha256:{self.issuer}/{self.key_id}:{self.signature}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_wire(self) -> bytes:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TimeSupplement":
        known = {field_name for field_name in cls.__dataclass_fields__}
        return cls(**{key: value for key, value in data.items() if key in known})

    @classmethod
    def from_wire(cls, data: str | bytes) -> "TimeSupplement":
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        return cls.from_dict(json.loads(data))


class IssuerRegistry:
    """Trusted issuer/key registry for supplement verification."""

    def __init__(self, keys: Iterable[IssuerKey] = ()) -> None:
        self._keys: dict[tuple[str, str], IssuerKey] = {}
        for key in keys:
            self.register(key)

    def register(self, key: IssuerKey) -> None:
        self._keys[(key.issuer, key.key_id)] = key

    def get(self, issuer: str, key_id: str) -> IssuerKey | None:
        return self._keys.get((issuer, key_id))

    def verify(self, supplement: TimeSupplement) -> IssuerKey:
        key = self.get(supplement.issuer, supplement.key_id)
        if key is None:
            raise SupplementVerificationError(
                f"Untrusted supplement credential: issuer={supplement.issuer!r} "
                f"key_id={supplement.key_id!r}"
            )
        if not supplement.signature:
            raise SupplementVerificationError("Supplement is missing a signature")
        if not key.verify(supplement.signing_payload(), supplement.signature):
            raise SupplementVerificationError(
                "Supplement signature verification failed (tampered or wrong key)"
            )
        return key


def issue_supplement(
    key: IssuerKey,
    event_source: str,
    event_id: str,
    time: str,
    *,
    business_date: str | None = None,
    note: str | None = None,
    issued_at: str | None = None,
) -> TimeSupplement:
    """Construct and sign a :class:`TimeSupplement` with an issuer key."""
    supplement = TimeSupplement(
        event_source=event_source,
        event_id=event_id,
        time=time,
        issuer=key.issuer,
        key_id=key.key_id,
        business_date=business_date,
        note=note,
    )
    return supplement.sign_with(key, issued_at=issued_at)
