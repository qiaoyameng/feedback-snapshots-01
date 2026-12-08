"""Receiver: decodes frames, applies each record exactly once, journals facts.

The receiver's journal is the source of truth for "which business facts
already exist". Acks may be lost on the wire; the journal may not. Recovery
reads this journal instead of re-sending the whole batch.
"""

import msgpack

from . import framing


class Receiver:
    def __init__(self, journal, apply):
        self.journal = journal
        self.apply = apply
        self.decoder = framing.FrameDecoder()
        self.applied = set()
        for event in journal.read_all():
            if event.get("kind") == "applied":
                self.applied.add(event["seq"])

    def feed(self, data):
        self.decoder.feed(data)
        self.journal.append(kind="rx_bytes", stream_upto=self.decoder.stream_end)
        while True:
            frame = self.decoder.next_frame()
            if frame is None:
                break
            offset, seq, payload, crc_ok = frame
            if not crc_ok:
                self.journal.append(kind="crc_error", seq=seq, offset=offset)
                continue
            if seq in self.applied:
                # Duplicate delivery (e.g. ack was lost and sender retried):
                # the business fact already exists; never apply twice.
                self.journal.append(kind="dup_ignored", seq=seq, offset=offset)
                continue
            record = msgpack.unpackb(payload, raw=False)
            self.apply(record)
            self.applied.add(seq)
            self.journal.append(kind="applied", seq=seq, offset=offset)
