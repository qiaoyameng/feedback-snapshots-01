"""Length-prefixed record framing with per-record sequence and CRC.

Frame layout (all big-endian):
    seq:     uint32   transport-level record number (consumption position id)
    length:  uint32   payload byte count
    crc32:   uint32   CRC32 of payload
    payload: bytes    one msgpack object (normal pack, order-preserving map)
"""

import struct
import zlib

HEADER = struct.Struct(">III")
MAX_PAYLOAD = 64 * 1024 * 1024


class FrameError(Exception):
    pass


def encode_frame(seq, payload):
    return HEADER.pack(seq, len(payload), zlib.crc32(payload) & 0xFFFFFFFF) + payload


class FrameDecoder:
    """Incremental decoder; tolerates arbitrary chunking and short writes.

    `stream_offset` is the absolute offset in the byte stream of the first
    buffered byte, so a partial frame after a short write is located exactly.
    """

    def __init__(self):
        self._buf = bytearray()
        self.stream_offset = 0

    @property
    def buffered(self):
        return len(self._buf)

    @property
    def stream_end(self):
        """Absolute offset just past the last byte fed so far."""
        return self.stream_offset + len(self._buf)

    def feed(self, data):
        self._buf += data

    def next_frame(self):
        """Return (frame_offset, seq, payload, crc_ok) or None if incomplete."""
        if len(self._buf) < HEADER.size:
            return None
        seq, length, crc = HEADER.unpack(self._buf[: HEADER.size])
        if length > MAX_PAYLOAD:
            raise FrameError("declared payload length %d exceeds limit" % length)
        if len(self._buf) < HEADER.size + length:
            return None
        start = HEADER.size
        payload = bytes(self._buf[start : start + length])
        offset = self.stream_offset
        del self._buf[: start + length]
        self.stream_offset += start + length
        return offset, seq, payload, (zlib.crc32(payload) & 0xFFFFFFFF) == crc
