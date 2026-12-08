"""Signed MessagePack document helpers.

A signed document is two files: the raw MessagePack body and a sidecar
holding the HMAC over exactly those body bytes.  The signature covers the
on-disk encoding, not a re-packed interpretation, so verification can never
diverge from what was actually published.
"""

import hashlib
import hmac
import os

import msgpack

from .errors import SignatureError

FRAME_VERSION = 1


def write_signed(path, body, signer):
    tmp = f"{path}.tmp"
    with open(tmp, "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    record = msgpack.packb(
        {
            "v": FRAME_VERSION,
            "key_id": signer.key_id,
            "body_digest": hashlib.sha256(body).digest(),
            "sig": hmac.new(signer.key, body, hashlib.sha256).digest(),
        },
        use_bin_type=True,
    )
    sig_path = f"{path}.sig"
    sig_tmp = f"{sig_path}.tmp"
    with open(sig_tmp, "wb") as stream:
        stream.write(record)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(sig_tmp, sig_path)


def sign_file(path, signer):
    """Create the signature sidecar for an already-written body file.

    The file is hashed in fixed size chunks so files larger than RAM never
    have to be held in memory.
    """
    hasher = hashlib.sha256()
    mac = hmac.new(signer.key, b"", hashlib.sha256)
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
            mac.update(chunk)
    record = msgpack.packb(
        {
            "v": FRAME_VERSION,
            "key_id": signer.key_id,
            "body_digest": hasher.digest(),
            "sig": mac.digest(),
        },
        use_bin_type=True,
    )
    sig_path = f"{path}.sig"
    sig_tmp = f"{sig_path}.tmp"
    with open(sig_tmp, "wb") as stream:
        stream.write(record)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(sig_tmp, sig_path)
    return hasher.digest()


def verify_signed_file(path, keychain):
    """Streaming verification of a signed file; return its body digest."""
    sig_path = f"{path}.sig"
    try:
        with open(sig_path, "rb") as stream:
            record = msgpack.unpackb(stream.read(), raw=False)
    except FileNotFoundError as exc:
        raise SignatureError(f"missing signature sidecar: {sig_path}") from exc
    except Exception as exc:
        raise SignatureError(f"signature sidecar is unreadable: {sig_path}") from exc
    hasher = hashlib.sha256()
    mac = hmac.new(keychain.key(record["key_id"]), b"", hashlib.sha256)
    try:
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
                mac.update(chunk)
    except FileNotFoundError as exc:
        raise SignatureError(f"missing signed body: {path}") from exc
    body_digest = hasher.digest()
    if not hmac.compare_digest(record.get("body_digest", b""), body_digest):
        raise SignatureError(f"signature is bound to different bytes: {path}")
    if not hmac.compare_digest(record.get("sig", b""), mac.digest()):
        raise SignatureError(f"signature verification failed: {path}")
    return body_digest


def read_signed(path, keychain):
    """Return the verified body bytes of a signed document."""
    try:
        with open(path, "rb") as stream:
            body = stream.read()
        with open(f"{path}.sig", "rb") as stream:
            record = msgpack.unpackb(stream.read(), raw=False)
    except FileNotFoundError as exc:
        raise SignatureError(f"missing signed document part: {path}") from exc
    except Exception as exc:
        raise SignatureError(f"signed document is unreadable: {path}") from exc
    body_digest = hashlib.sha256(body).digest()
    if not hmac.compare_digest(record.get("body_digest", b""), body_digest):
        raise SignatureError(f"signature is bound to different bytes: {path}")
    key = keychain.key(record["key_id"])
    expected = hmac.new(key, body, hashlib.sha256).digest()
    if not hmac.compare_digest(record.get("sig", b""), expected):
        raise SignatureError(f"signature verification failed: {path}")
    return body


def load_signed(path, keychain):
    return msgpack.unpackb(read_signed(path, keychain), raw=False)
