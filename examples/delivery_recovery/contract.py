"""Pure delivery-recovery decisions.

Nothing in this module reads the network or the filesystem.  The rules are:

* a stream's identity comes from its provisioned manifest, never from the
  bytes it carries;
* a receipt is keyed by ``(stream_id, epoch, seq)`` and its signature is
  bound to the stream, so equal documents in independent streams never share
  a receipt;
* a committed position is the consumer's own durable ``(epoch, offset)``,
  never ``Unpacker.tell()`` or a byte prefix;
* an incomplete tail is "awaiting more bytes" unless a valid seal at the same
  count proves the stream ended before those bytes;
* a seal is valid only when its count, last id and rolling chain match the
  data the consumer committed.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass

from .events import ZERO_CHAIN

RECEIPT_DOMAIN = b"receipt-key:"
CREDENTIAL_DOMAIN = b"takeover-credential:"
CONTROL_DOMAIN = b"relay-control:"


@dataclass(frozen=True)
class RecordView:
    """What the relay durably committed for one epoch."""

    stream_id: str
    epoch: int
    count: int
    size: int
    last_id: str
    chain: str
    sealed: bool
    seal_start: int | None = None


@dataclass(frozen=True)
class ConsumerView:
    """What the consumer durably committed, plus bytes it holds but did not commit."""

    stream_id: str
    epoch: int
    committed_count: int
    offset: int
    last_id: str
    chain: str
    pending_bytes: int


def receipt_key(control_key, stream_id):
    return hmac.new(control_key, RECEIPT_DOMAIN + stream_id.encode(), hashlib.sha256).digest()


def credential_key(control_key, stream_id):
    return hmac.new(control_key, CREDENTIAL_DOMAIN + stream_id.encode(), hashlib.sha256).digest()


def receipt_identity(stream_id, epoch, seq):
    """The only deduplication key a receipt is allowed to use."""
    return f"{stream_id}:{epoch}:{seq}"


def build_receipt(
    control_key,
    *,
    stream_id,
    epoch,
    seq,
    event_id,
    digest,
    start,
    end,
    chain,
    holder,
    mirror_offset,
    mirror_length,
):
    body = {
        "stream_id": stream_id,
        "epoch": epoch,
        "seq": seq,
        "event_id": event_id,
        "digest": digest,
        "start": start,
        "end": end,
        "chain": chain,
        "holder": holder,
        "mirror_offset": mirror_offset,
        "mirror_length": mirror_length,
    }
    body["key"] = receipt_identity(stream_id, epoch, seq)
    body["sig"] = hmac.new(
        receipt_key(control_key, stream_id), canonical_json(body), hashlib.sha256
    ).hexdigest()
    return body


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_receipt_json(receipt):
    return canonical_json(receipt).decode("utf-8")


def sign_record(control_key, record):
    body = {k: v for k, v in record.items() if k != "attestation"}
    body["attestation"] = hmac.new(
        hmac.new(control_key, CONTROL_DOMAIN + body["stream_id"].encode(), hashlib.sha256).digest(),
        canonical_json(body),
        hashlib.sha256,
    ).hexdigest()
    return body


def verify_record(control_key, record):
    if not isinstance(record, dict) or "attestation" not in record:
        return False, "record has no relay attestation"
    expected = sign_record(control_key, record)["attestation"]
    if not hmac.compare_digest(expected, record["attestation"]):
        return False, "record attestation does not verify"
    return True, "ok"


def verify_receipt(control_key, receipt):
    if not isinstance(receipt, dict) or "sig" not in receipt:
        return False, "missing signature"
    body = {k: v for k, v in receipt.items() if k != "sig"}
    expected = hmac.new(
        receipt_key(control_key, body.get("stream_id", "")),
        canonical_json(body),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, receipt["sig"]):
        return False, "bad signature"
    if receipt.get("key") != receipt_identity(
        body.get("stream_id"), body.get("epoch"), body.get("seq")
    ):
        return False, "receipt key does not match stream/epoch/seq"
    return True, "ok"


def build_credential(control_key, *, stream_id, epoch, committed_count, offset, last_id, chain, holder):
    body = {
        "stream_id": stream_id,
        "epoch": epoch,
        "committed_count": committed_count,
        "offset": offset,
        "last_id": last_id,
        "chain": chain,
        "holder": holder,
    }
    body["sig"] = hmac.new(
        credential_key(control_key, stream_id), canonical_json(body), hashlib.sha256
    ).hexdigest()
    return body


def verify_credential(control_key, credential):
    if not isinstance(credential, dict) or "sig" not in credential:
        return False, "missing signature"
    body = {k: v for k, v in credential.items() if k != "sig"}
    expected = hmac.new(
        credential_key(control_key, body.get("stream_id", "")),
        canonical_json(body),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, credential["sig"]):
        return False, "bad signature"
    if not body.get("holder"):
        return False, "credential has no holder"
    return True, "ok"


def classify_tail(view, consumer, pending_bytes):
    """Return ``(status, awaiting_next_segment, discard_pending)``.

    ``closed`` requires the consumer to be exactly at the sealed body end
    (``seal_start`` when supplied, else ``size``).  A partial tail past that
    end is the over-read that must be discarded.  Otherwise the partial tail
    is retained and the stream is still waiting: it is never "a bad stream
    that ended", and partial bytes are never committed.
    """
    if consumer.stream_id != view.stream_id:
        raise ValueError("stream identity mismatch")
    if consumer.epoch != view.epoch:
        raise ValueError("epoch mismatch")

    body_end = view.seal_start if view.sealed and view.seal_start is not None else view.size

    if view.sealed:
        if consumer.offset > body_end:
            return "integrity_failure", False, False
        if consumer.offset == body_end:
            if pending_bytes:
                return "closed_confirmed_truncation", False, True
            return "closed", False, False
        return "awaiting_more", True, False

    if consumer.offset < body_end and consumer.committed_count < view.count:
        return "awaiting_more", True, False
    return "current_awaiting_next_segment", True, False


def next_read(consumer, view):
    """The byte range the consumer must ask for next, or ``None``.

    Only event bytes are ever requested.  For a sealed volume the body ends at
    the seal's ``start``; the seal document is evidence about the body, not
    another event.  A consumer that holds no uncommitted tail at the end of a
    sealed body has nothing left to read at all.
    """
    if consumer.epoch != view.epoch or not view.sealed:
        if consumer.epoch != view.epoch:
            return None
        return (consumer.offset, view.size)
    body_end = view.seal_start if view.seal_start is not None else view.size
    if consumer.offset >= body_end:
        return None
    return (consumer.offset, body_end)
