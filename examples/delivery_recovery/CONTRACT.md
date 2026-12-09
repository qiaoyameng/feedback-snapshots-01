# Delivery recovery contract

Scope: one producer-side relay stream carrying standalone MessagePack events,
and one consumer that must survive a crash between "the event is durably
received" and "the relay has recorded where it is".  Measurements for every
clause are in `results.md`, produced by the code in this directory.

This is a contract for the delivery protocol, not a change to `msgpack` itself.
The decoder used is exactly `msgpack.Unpacker` / `msgpack.unpackb` from this
tree.

## 1. Terms

**Event.** A standalone MessagePack document.  A stream is a plain
concatenation of event documents; nothing prefixes a document.  The document
has `id` and `body`.  It carries no stream identity.

**Epoch / volume.** A monotonically increasing segment with a fixed byte
prefix.  Once sealed, an epoch is immutable.  A new volume is a new epoch.

**Consumer commit.** The consumer durability record
`(epoch, committed_count, offset, chain, tail)`, stored in one atomically
replaced `state.json`.  `offset` is the absolute byte position just past the
last fully decoded and dispatched event.  `chain` is the rolling digest of
the committed body.  `tail` is the bytes received but not yet decoded.

**Receipt.** A signed assertion
`{stream_id, epoch, seq, event_id, digest, start, end, chain, holder}` whose
key is `(stream_id, epoch, seq)`.  There is one receipt per committed event.

**Seal.** A relay-authored document
`{kind:"seal", count, last_id, digest}` at the end of an epoch.  The relay's
`epoch_record` carries a signed attestation over the seal, so a consumer can
accept a seal without receiving the seal document's bytes.

## 2. Position rules

**P1. Position is not bytes.**  A relay may not report "committed through
offset N" from a byte count, a byte prefix, or `Unpacker.tell()`.  Streaming
`Unpacker.tell()` can stay at the previous object after a partial `feed`, or
advance over bytes that were read but never dispatched.  The consumer's
`offset` is only advanced by a complete, decoded and dispatched document.

**P2. The consumer owns its resume point.**  A consumer resumes from its own
`(epoch, committed_count, offset, chain)`, not from the relay's ack cursor and
not from the longest shared byte prefix.  The relay's ack position is a
producer-side fact; it may lag the consumer, and does after a lost response.

**P3. Same bytes, different signings.**  A stream's identity comes from its
provisioned manifest, not from the documents.  Equal bytes in independent
streams produce equal event digests but disjoint receipt keys and disjoint
signatures.  A receipt from one stream is refused by the other
(`foreign_stream`).

**P4. Uncommitted tail is not a position.**  Bytes past `offset` are retained
in `tail.bin` and are never counted as committed, never used to answer "how
far did we get".

## 3. Tail and ending rules

**T1. Incomplete next document means "wait".**  If the bytes after `offset`
do not form a complete MessagePack document, the consumer retains them and
reports `awaiting_more` (or `current_awaiting_next_segment` when the relay
has more to offer).  It does not call the stream ended and does not commit
the fragment.

**T2. Only a seal proves an ending.**  `closed` requires the relay's
attested seal: the seal's `count`, `last_id` and `digest` must equal the
consumer's own `committed_count`, `last_id` and `chain`, and the seal's body
end (`seal.start`) must equal the consumer's `offset`.  A truncated next
document without a seal is not "a bad stream that ended".

**T3. Confirmed truncation discards exactly the over-read tail.**
When a valid seal arrives while the consumer holds bytes past `offset`, the
status is `closed_confirmed_truncation`, the consumer closes, and it drops
the uncommitted tail.  It never discards the tail merely because the next
document is short.

**T4. The seal document is evidence, not an event.**  A sealed body ends at
`seal.start`.  The consumer requests only event bytes; the seal and anything
after it are never decoded as events.  A consumer at the sealed body end has
`next_read = None`.

## 4. Receipt rules

**R1. Receipt before acknowledgement.**  The consumer journals and fsyncs a
receipt line before the state commit that makes the event visible.  A crash
between the two leaves only an orphan receipt line, which is dropped on
reopen because its sequence is beyond the durable commit.

**R2. One receipt per event.**  Receipt keys are `(stream_id, epoch, seq)`.
Re-offering already committed bytes decodes nothing new, so it mints no new
event and no new receipt.  Replaying a receipt key produces the identical
body; the relay answers `duplicate` and does not overwrite it.

**R3. A lost response is not a lost commit.**  If the relay's
acknowledgement is lost after the consumer's durable commit, the consumer
keeps the receipt in its journal and `delivered_seq` stays behind.  The relay's
ack position equals only the contiguous prefix it has recorded.  The next
pass re-offers the journaled receipt, and `acked_position` catches up.
Recovery is by receipt identity, never by resending the event body.

**R4. The relay validates receipts against its own index.**  A receipt is
recorded only if its `event_id`, `digest`, byte range and chain equal the
relay's indexed frame.  A tampered receipt is `bad_receipt`; a receipt whose
key already exists with a different body is `conflict`.

## 5. Takeover rules

**K1. Credentials bind the sealed position.**  A takeover credential is
signed over `(stream_id, epoch, committed_count, offset, last_id, chain,
holder)`, with `offset` at the sealed body end.  A previous holder's
position and an unsealed relay state cannot authorize takeover.

**K2. The successor starts at the predecessor's durable position.**  The
credential must equal the successor's local durable state (so takeover does
not restart from zero and does not replay the old body).  A credential for a
different holder or for a pre-seal position is refused.

**K3. Takeover does not re-mint receipts.**  Receipt keys already recorded
for the epoch are unchanged by a holder change; the successor's journal has
the same keys and never adds a second receipt for an event.

## 6. Volume rotation rules

**V1. A sealed epoch is never appended to.**  `rotate` requires a seal.
The new epoch starts at offset 0 with a fresh chain and a fresh receipt
namespace (`(stream_id, new_epoch, seq)`).

**V2. An old body confirmed elsewhere is not handed over again.**  Archiving
the sealed body produces an archive receipt signed over
`(stream_id, epoch, sealed_digest, archive_digest, size)`.  If that receipt
verifies, the cutover needs no bytes from the old volume.  The consumer's
durable offset for the old epoch already sits at the sealed body end; rotation
does not move it backwards and does not re-read it.

**V3. Bounded practical work.**  The cutover measurement in `results.md`
reports the bytes pulled from the relay after the old volume was confirmed:
152 B for a 3222 B full replay (4.72%), below the 1/5 bound.

**V4. Bounded memory.**  A document larger than 8 MiB is refused rather than
buffered unboundedly.  The consumer's footprint over its own baseline is
measured, not its absolute interpreter RSS; the 220-document run grows about
1.0 MiB, below 32 MiB.

## 7. Durable layout

Relay directory, per stream:

```
manifest.json            stream_id, epoch metadata, count, size, last_id, chain, seal
epoch-NNNN.bin           raw concatenated event documents + the seal document
epoch-NNNN.index.jsonl   one line per appended document
acks.json                receipts recorded by the relay
seal-NNNN.json           the published seal
archive-NNNN.json        the archive receipt for a sealed body
```

Consumer directory:

```
state.json               identity, epoch, committed_count, offset, last_id, chain,
                         closed, seal fields, delivered_seq, tail (base64)
receipts.jsonl           one receipt line per committed event
```

Both use temp-file + fsync + atomic-replace for every mutable file.  A relay
append replies only after segment bytes, index lines and manifest are durable.
A consumer commit writes its receipt journal first, then one state file; the
tail rides in the same state file as the position, so the two can never
disagree after a crash.

## 8. What the comparison exercises

`results.md` records nine two-process scenarios:

1. whole-document and 7-byte-feed decoding of the same bytes;
2. a pause with an incomplete next document, then completion;
3. a confirmed truncation with and without the attested seal;
4. a local re-offer of committed bytes;
5. a lost receipt response with a lagged relay ack and healing;
6. takeover with forged and pre-seal credentials refused;
7. two independent streams with identical bytes;
8. rotation over a 40-event old volume and a 2-event new volume;
9. a 220-document run under the memory bound.

Each scenario compares the relay's durable directory, the consumer's durable
directory and the report of a real process, and asserts that every actual
event is visible exactly once.

## 9. Running it

From the repository root:

```sh
PYTHONPATH=. .venv/bin/python -m examples.delivery_recovery.report
```

This runs the matrix and writes `examples/delivery_recovery/results.json`
and `examples/delivery_recovery/results.md`.  The relay and consumer are
separate processes; their only channel is the file mailbox in the run
directory, and every scenario can be rerun from scratch.

The processes do not bind a network socket.  That is a deliberate choice:
the comparison is about durable delivery evidence, and a local file channel
is available in every environment.  Nothing in the contract depends on the
transport.

## 10. Non-goals and limits

The two-process harness runs on local files.  It does not simulate power loss
at every instruction; it exercises the durable ordering (receipt journal
before commit, segment/index/manifest before append reply) by constructing the
crash boundary at those points.  The seal is authenticated with an HMAC keyed
by the control key; key distribution is assumed to have happened before the
stream was provisioned.
