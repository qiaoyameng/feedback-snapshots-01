"""Event and seal documents shared by the relay and consumer sides.

Event documents deliberately carry *no* source or stream identity.  Identity
lives in the stream's durable manifest and in every receipt's key, so two
independent physical streams can contain byte-identical events and still have
two independent sets of receipts.
"""

import hashlib
import hmac
import json

import msgpack

ZERO_CHAIN = hashlib.sha256(b"").digest()


def pack_event(event_id, body):
    """Pack one standalone MessagePack event document."""
    return msgpack.packb({"id": event_id, "body": body}, use_bin_type=True)


def unpack_document(raw):
    return msgpack.unpackb(raw, raw=False, strict_map_key=False)


def is_seal(document):
    return isinstance(document, dict) and document.get("kind") == "seal"


def pack_seal(count, last_id, chain_hex):
    return msgpack.packb(
        {"kind": "seal", "count": count, "last_id": last_id, "digest": chain_hex},
        use_bin_type=True,
    )


def chain_step(previous_chain, raw_document):
    """Chain a raw event document onto the rolling volume digest.

    ``previous_chain`` is a 32-byte digest (or ``ZERO_CHAIN``).  Exactly this
    operation is performed by both sides; a mismatch at the seal means the
    consumer did not receive the same ordered body as the producer.
    """
    if isinstance(previous_chain, str):
        previous_chain = bytes.fromhex(previous_chain)
    return hashlib.sha256(previous_chain + raw_document).digest()


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def digest_file(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def chain_hex(chain):
    return chain if isinstance(chain, str) else chain.hex()
