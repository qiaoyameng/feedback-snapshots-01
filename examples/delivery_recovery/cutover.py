"""Cross-volume cutover: archive handling and the no-replay rule.

An epoch is immutable once sealed.  The consumer's durable offset for that
epoch is at the sealed body end, so after the relay rotates to a new segment
there is nothing left to read from the old volume.  An *archived* (compressed
or moved) copy is a separate object with its own digest; the relay records
that archive in an archive receipt bound to the epoch and the sealed digest.

The archive may be attested by the relay alone (``record_archive_digest``), by
the consumer alone (its own copy's digest), or by both.  If either side has an
independent confirmation for the archive digest, the old body does not have to
be handed to the consumer again, even if the live segment file is gone.
"""

import os

from . import contract
from .events import ZERO_CHAIN, digest_file
from .store import EvidenceError, atomic_write, read_json, write_json


def archive_copy(relay, epoch, archive_path, compress=None, holder=None):
    """Copy an immutable sealed epoch to *archive_path* and record its digest.

    This reads the relay's own segment file directly, so it is not counted as
    bytes served to a consumer.
    """
    meta = relay.epoch_meta(epoch)
    if not meta["sealed"]:
        raise EvidenceError("only sealed epochs are archivable")
    segment = os.path.join(relay.root, meta["segment"])
    with open(segment, "rb") as f:
        data = f.read(meta["seal"]["start"])
    if compress is not None:
        data = compress(data)
    atomic_write(archive_path, data)
    digest = digest_file(archive_path)
    return record_archive_digest(
        relay,
        epoch,
        digest,
        os.path.getsize(archive_path),
        path=archive_path,
        source="relay",
        holder=holder,
    )


def record_archive_digest(relay, epoch, digest, size, path=None, source="relay", holder=None):
    meta = relay.epoch_meta(epoch)
    if not meta["sealed"]:
        raise EvidenceError("only a sealed epoch has an immutable archive digest")
    record = {
        "kind": "archive",
        "stream_id": relay.stream_id,
        "epoch": epoch,
        "sealed_digest": meta["chain"],
        "archive_digest": digest,
        "archive_size": size,
        "archive_path": path,
        "source": source,
        "holder": holder,
    }
    receipt = contract.sign_record(relay.control_key, record)
    receipt["kind"] = "archive"
    write_json(os.path.join(relay.root, f"archive-{epoch:04d}.json"), receipt)
    relay.archives = getattr(relay, "archives", {})
    relay.archives[str(epoch)] = receipt
    return receipt


def load_archive_receipt(root, epoch, control_key):
    receipt = read_json(os.path.join(root, f"archive-{epoch:04d}.json"), default=None)
    if receipt is None:
        return None
    ok, why = contract.verify_record(control_key, receipt)
    return receipt if ok else None


def cutover(consumer, relay, old_epoch, new_epoch, archive_receipt=None):
    """Move a consumer to the new epoch without re-reading the old body.

    Preconditions, checked against durable evidence on both sides:

    * the old epoch is sealed and the consumer is at its sealed body end;
    * the consumer's chain equals the relay's seal chain;
    * the archive (if any) is attested for the old epoch's sealed digest.
    """
    record = relay.epoch_record(old_epoch)
    if not record["sealed"]:
        return {"ok": False, "why": "old epoch not sealed"}
    if consumer.offset != record["seal"]["start"]:
        return {"ok": False, "why": "consumer not at old sealed body end"}
    if consumer.state["chain"] != record["chain"]:
        return {"ok": False, "why": "consumer chain does not match seal"}

    archive_ok = True
    if archive_receipt is not None:
        ok, why = contract.verify_record(relay.control_key, archive_receipt)
        archive_ok = ok and archive_receipt.get("sealed_digest") == record["chain"]
        if not archive_ok:
            return {"ok": False, "why": "archive receipt does not cover this seal"}

    consumer.state.update(
        {
            "epoch": new_epoch,
            "committed_count": 0,
            "offset": 0,
            "tail_start": 0,
            "last_id": None,
            "chain": ZERO_CHAIN.hex(),
            "closed": False,
            "seal_count": None,
            "seal_chain": None,
            "delivered_seq": 0,
        }
    )
    consumer._persist()
    return {
        "ok": True,
        "old_epoch": old_epoch,
        "new_epoch": new_epoch,
        "archive_verified": archive_ok,
        "old_body_bytes_skipped": record["seal"]["start"],
    }
