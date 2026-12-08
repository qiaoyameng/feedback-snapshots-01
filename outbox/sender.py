"""Buffered sender: packs records one at a time, journals every position.

Safety property: each record is packed into a *temporary* buffer and only
appended to the shared send buffer on success, so a pack failure on record N
can never destroy or pollute records 1..N-1.
"""

import msgpack

from .buffer import RecordBuffer


class PackFailure(Exception):
    def __init__(self, seq, record, original):
        super().__init__("pack failed for record seq=%d: %r" % (seq, original))
        self.seq = seq
        self.record = record
        self.original = original


def pack_record_payload(record):
    """Normal pack: default Packer, order-preserving map, bin type."""
    return msgpack.packb(record, use_bin_type=True)


class BufferedSender:
    def __init__(self, journal):
        self.journal = journal
        self.buf = RecordBuffer()
        self.sent_offset = 0  # bytes confirmed consumed by the transport
        self._next_seq = 0

    def pack_record(self, record):
        seq = self._next_seq
        self._next_seq += 1
        try:
            payload = pack_record_payload(record)
        except Exception as exc:
            # Committed buffer is untouched; the failure is journaled with the
            # exact committed position so diagnosis does not guess.
            self.journal.append(
                kind="pack_error",
                seq=seq,
                committed=self.buf.committed_offset,
                error=repr(exc),
            )
            raise PackFailure(seq, record, exc) from exc
        slot = self.buf.append_frame(seq, payload)
        self.journal.append(
            kind="packed",
            seq=slot.seq,
            offset=slot.offset,
            length=slot.length,
            crc=slot.crc,
        )
        return slot

    def flush(self, channel):
        """Write unsent bytes; tolerate short writes, journal every position.

        Returns the number of additional bytes confirmed written. A short
        write (n < requested) stops the flush without raising; a transport
        exception is journaled as write_error with the last confirmed
        position and re-raised.
        """
        data = self.buf.bytes_from(self.sent_offset)
        written = 0
        while written < len(data):
            requested = len(data) - written
            try:
                n = channel.write(data[written:])
            except Exception as exc:
                self.journal.append(kind="write_error", upto=self.sent_offset, error=repr(exc))
                raise
            if n is None:
                n = requested
            self.sent_offset += n
            written += n
            self.journal.append(kind="sent", upto=self.sent_offset)
            if n < requested:
                # short write: transport stopped mid-record; position is exact
                self.journal.append(kind="short_write", upto=self.sent_offset)
                break
        return written
