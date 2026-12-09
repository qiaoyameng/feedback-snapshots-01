"""Frame boundaries for a stream that is a concatenation of MessagePack docs.

A relay may only report a durable position after a whole event has been
decoded.  The streaming ``Unpacker`` deliberately does not expose enough
information for that: after a partial ``feed`` its ``tell()`` can stay at the
previous object or move over bytes that were read but never dispatched.  This
module therefore determines the exact length of the next document from the
MessagePack header bytes, decodes the document with the real decoder, and only
then advances its committed offset.

The length scanner is intentionally a reader, not a second decoder: it never
materialises values, so a declared length cannot make it allocate the payload.
"""

import hashlib

import msgpack

from msgpack.exceptions import FormatError


class FrameError(ValueError):
    """Bytes could not be the start of a valid MessagePack document."""


def _need(buf, i, n):
    if i + n > len(buf):
        return False
    return True


def frame_length(buf, pos=0):
    """Return the length of the MessagePack document at *pos*, or ``None``.

    ``None`` means "not enough bytes yet": the caller must append more input
    and retry.  ``FrameError`` means the bytes cannot become a valid document
    at this position (for example the reserved byte 0xc1).
    """
    n = len(buf)
    i = pos
    remaining = 1
    stack = []

    while True:
        while remaining == 0:
            if not stack:
                return i - pos
            remaining = stack.pop()

        if i >= n:
            return None
        b = buf[i]
        i += 1
        remaining -= 1

        if b <= 0x7F or b >= 0xE0 or b in (0xC0, 0xC2, 0xC3):
            continue

        if 0x80 <= b <= 0x8F:  # fixmap
            count = (b & 0x0F) * 2
            if count:
                stack.append(remaining)
                remaining = count
            continue
        if 0x90 <= b <= 0x9F:  # fixarray
            count = b & 0x0F
            if count:
                stack.append(remaining)
                remaining = count
            continue
        if 0xA0 <= b <= 0xBF:  # fixstr
            size = b & 0x1F
            if not _need(buf, i, size):
                return None
            i += size
            continue

        if 0xC4 <= b <= 0xC6:  # bin8/16/32
            width = (1, 2, 4)[b - 0xC4]
            if not _need(buf, i, width):
                return None
            size = int.from_bytes(buf[i : i + width], "big")
            i += width
            if not _need(buf, i, size):
                return None
            i += size
            continue
        if 0xC7 <= b <= 0xC9:  # ext8/16/32
            width = (1, 2, 4)[b - 0xC7]
            if not _need(buf, i, width):
                return None
            size = int.from_bytes(buf[i : i + width], "big")
            i += width
            if not _need(buf, i, size + 1):  # ext type byte + payload
                return None
            i += size + 1
            continue
        if b == 0xCA:  # float32
            if not _need(buf, i, 4):
                return None
            i += 4
            continue
        if b == 0xCB:  # float64
            if not _need(buf, i, 8):
                return None
            i += 8
            continue
        if 0xCC <= b <= 0xCF:  # uint8/16/32/64
            size = (1, 2, 4, 8)[b - 0xCC]
            if not _need(buf, i, size):
                return None
            i += size
            continue
        if 0xD0 <= b <= 0xD3:  # int8/16/32/64
            size = (1, 2, 4, 8)[b - 0xD0]
            if not _need(buf, i, size):
                return None
            i += size
            continue
        if 0xD4 <= b <= 0xD8:  # fixext1/2/4/8/16
            size = (1, 2, 4, 8, 16)[b - 0xD4]
            if not _need(buf, i, size + 1):
                return None
            i += size + 1
            continue
        if 0xD9 <= b <= 0xDB:  # str8/16/32
            width = (1, 2, 4)[b - 0xD9]
            if not _need(buf, i, width):
                return None
            size = int.from_bytes(buf[i : i + width], "big")
            i += width
            if not _need(buf, i, size):
                return None
            i += size
            continue
        if 0xDC <= b <= 0xDD:  # array16/32
            width = (2, 4)[b - 0xDC]
            if not _need(buf, i, width):
                return None
            count = int.from_bytes(buf[i : i + width], "big")
            i += width
            if count:
                stack.append(remaining)
                remaining = count
            continue
        if 0xDE <= b <= 0xDF:  # map16/32
            width = (2, 4)[b - 0xDE]
            if not _need(buf, i, width):
                return None
            count = int.from_bytes(buf[i : i + width], "big") * 2
            i += width
            if count:
                stack.append(remaining)
                remaining = count
            continue

        raise FrameError(f"reserved MessagePack byte 0x{b:02x} at {pos + i - 1}")


def first_frame_length(buf):
    return frame_length(buf)


def decode_document(buf):
    """Decode one document from a buffer, returning ``(value, length)``."""
    length = frame_length(buf)
    if length is None:
        raise msgpack.OutOfData("incomplete MessagePack document")
    try:
        value = msgpack.unpackb(bytes(buf[:length]), raw=False, strict_map_key=False)
    except (FormatError, ValueError) as exc:
        raise FrameError(str(exc)) from exc
    return value, length


class Frame:
    __slots__ = ("value", "start", "end", "digest", "size")

    def __init__(self, value, start, end, digest):
        self.value = value
        self.start = start
        self.end = end
        self.digest = digest
        self.size = end - start

    def __repr__(self):
        return f"Frame({self.value!r}, {self.start}:{self.end}, {self.digest[:12]})"


class FrameScanner:
    """Bounded incremental scanner over a byte stream.

    ``feed`` appends input, ``drain`` returns every complete frame whose
    document decoded successfully.  ``committed`` is the offset immediately
    after the last dispatched frame; an incomplete tail is retained but never
    counted as committed.
    """

    def __init__(self, start_offset=0):
        self._buffer = bytearray()
        self._committed = start_offset
        self._start_offset = start_offset

    @property
    def committed(self):
        return self._committed

    @property
    def pending_bytes(self):
        return len(self._buffer)

    def feed(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        self._buffer.extend(data)

    def drain(self):
        frames = []
        while True:
            length = frame_length(self._buffer)
            if length is None:
                break
            start = self._committed
            raw = bytes(self._buffer[:length])
            try:
                value = msgpack.unpackb(bytes(raw), raw=False, strict_map_key=False)
            except (FormatError, ValueError) as exc:
                raise FrameError(
                    f"invalid MessagePack document at offset {start}: {exc}"
                ) from exc
            del self._buffer[:length]
            self._committed += length
            frames.append(Frame(value, start, self._committed, hashlib.sha256(raw).hexdigest()))
        return frames

    def require_empty(self):
        if self._buffer:
            raise FrameError(
                f"{len(self._buffer)} bytes remain after the last committed frame"
            )
