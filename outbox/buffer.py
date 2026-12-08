"""Committed send buffer with per-record consumption positions."""

from dataclasses import dataclass

from . import framing


@dataclass
class FrameSlot:
    seq: int
    offset: int  # absolute offset of the frame in the send stream
    length: int  # framed length (header + payload)
    crc: int

    @property
    def end(self):
        return self.offset + self.length


class RecordBuffer:
    """Append-only buffer of committed frames.

    Bytes become visible only through `append_frame`; a failed pack therefore
    can never leak partial bytes into the committed region. Anything found
    beyond `committed_offset` in a raw buffer image is, by definition,
    pollution to be truncated -- never sent.
    """

    def __init__(self):
        self._buf = bytearray()
        self.slots = []

    @property
    def committed_offset(self):
        return len(self._buf)

    def append_frame(self, seq, payload):
        framed = framing.encode_frame(seq, payload)
        slot = FrameSlot(
            seq=seq,
            offset=len(self._buf),
            length=len(framed),
            crc=framing.HEADER.unpack(framed[: framing.HEADER.size])[2],
        )
        self._buf += framed
        self.slots.append(slot)
        return slot

    def bytes_from(self, offset):
        return bytes(self._buf[offset:])

    def image(self):
        return bytes(self._buf)

    def frames_for(self, seqs):
        """Bytes of exactly the requested records, in stream order."""
        wanted = set(seqs)
        out = bytearray()
        for slot in self.slots:
            if slot.seq in wanted:
                out += self._buf[slot.offset : slot.end]
        return bytes(out)
