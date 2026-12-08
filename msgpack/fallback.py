"""Fallback pure Python implementation of msgpack"""

import struct
import sys
from datetime import datetime as _DateTime

if hasattr(sys, "pypy_version_info"):
    from __pypy__ import newlist_hint
    from __pypy__.builders import BytesBuilder

    _USING_STRINGBUILDER = True

    class BytesIO:
        def __init__(self, s=b""):
            if s:
                self.builder = BytesBuilder(len(s))
                self.builder.append(s)
            else:
                self.builder = BytesBuilder()

        def write(self, s):
            if isinstance(s, memoryview):
                s = s.tobytes()
            elif isinstance(s, bytearray):
                s = bytes(s)
            self.builder.append(s)

        def getvalue(self):
            return self.builder.build()

else:
    from io import BytesIO

    _USING_STRINGBUILDER = False

    def newlist_hint(size):
        return []


# frozendict is a builtin type added in Python 3.15 (PEP 814).
if sys.version_info >= (3, 15):
    import builtins

    frozendict = builtins.frozendict
else:

    class frozendict:
        pass


from .exceptions import BufferFull, ExtraData, FormatError, OutOfData, StackError
from .ext import ExtType, Timestamp

EX_SKIP = 0
EX_CONSTRUCT = 1
EX_READ_ARRAY_HEADER = 2
EX_READ_MAP_HEADER = 3

TYPE_IMMEDIATE = 0
TYPE_ARRAY = 1
TYPE_MAP = 2
TYPE_RAW = 3
TYPE_BIN = 4
TYPE_EXT = 5

DEFAULT_RECURSE_LIMIT = 1024
#: Default nesting cap for the iterative streaming unpacker.  The parser is
#: explicit-stack based, so this only guards against pathological input; it is
#: kept above the historical 1024 recursion threshold so that legal trees well
#: beyond the old recursive limit (e.g. 1200 levels) decode out of the box.
DEFAULT_MAX_DEPTH = 2048

# Parser phases for the resumable explicit-stack state machine.
_PHASE_HEADER = "header"
_PHASE_BODY = "body"
_PHASE_SKIP_BODY = "skip_body"

#: Aliases accepted for the nesting cap by Unpacker/Packer.
_MAX_DEPTH_ALIASES = (
    "max_nest_depth",
    "max_nesting_depth",
    "nest_limit",
    "recursion_limit",
    "max_recursion_depth",
)


def _check_type_strict(obj, t, type=type, tuple=tuple):
    if type(t) is tuple:
        return type(obj) in t
    else:
        return type(obj) is t


def _get_data_from_buffer(obj):
    view = memoryview(obj)
    if view.itemsize != 1:
        raise ValueError("cannot unpack from multi-byte object")
    return view


def unpackb(packed, **kwargs):
    """
    Unpack an object from `packed`.

    Raises ``ExtraData`` when *packed* contains extra bytes.
    Raises ``ValueError`` when *packed* is incomplete.
    Raises ``FormatError`` when *packed* is not valid msgpack.
    Raises ``StackError`` when *packed* contains too nested.
    Other exceptions can be raised during unpacking.

    See :class:`Unpacker` for options.
    """
    unpacker = Unpacker(None, max_buffer_size=len(packed), **kwargs)
    unpacker.feed(packed)
    try:
        ret = unpacker.unpack()
    except OutOfData:
        raise ValueError("Unpack failed: incomplete input")
    except RecursionError:
        raise StackError
    if unpacker._got_extradata():
        raise ExtraData(ret, unpacker._get_extradata())
    return ret


_NO_FORMAT_USED = ""
_MSGPACK_HEADERS = {
    0xC4: (1, _NO_FORMAT_USED, TYPE_BIN),
    0xC5: (2, ">H", TYPE_BIN),
    0xC6: (4, ">I", TYPE_BIN),
    0xC7: (2, "Bb", TYPE_EXT),
    0xC8: (3, ">Hb", TYPE_EXT),
    0xC9: (5, ">Ib", TYPE_EXT),
    0xCA: (4, ">f"),
    0xCB: (8, ">d"),
    0xCC: (1, _NO_FORMAT_USED),
    0xCD: (2, ">H"),
    0xCE: (4, ">I"),
    0xCF: (8, ">Q"),
    0xD0: (1, "b"),
    0xD1: (2, ">h"),
    0xD2: (4, ">i"),
    0xD3: (8, ">q"),
    0xD4: (1, "b1s", TYPE_EXT),
    0xD5: (2, "b2s", TYPE_EXT),
    0xD6: (4, "b4s", TYPE_EXT),
    0xD7: (8, "b8s", TYPE_EXT),
    0xD8: (16, "b16s", TYPE_EXT),
    0xD9: (1, _NO_FORMAT_USED, TYPE_RAW),
    0xDA: (2, ">H", TYPE_RAW),
    0xDB: (4, ">I", TYPE_RAW),
    0xDC: (2, ">H", TYPE_ARRAY),
    0xDD: (4, ">I", TYPE_ARRAY),
    0xDE: (2, ">H", TYPE_MAP),
    0xDF: (4, ">I", TYPE_MAP),
}


class _ContainerFrame:
    """One open array/map container on the explicit parser stack."""

    __slots__ = ("kind", "size", "count", "container", "key", "map_phase")

    def __init__(self, kind, size, container):
        self.kind = kind
        self.size = size
        self.count = 0
        self.container = container
        # Maps alternate between reading a key and reading its value.
        self.map_phase = "key"
        self.key = None


class Unpacker:
    """Streaming unpacker.

    Arguments:

    :param file_like:
        File-like object having `.read(n)` method.
        If specified, unpacker reads serialized data from it and `.feed()` is not usable.

    :param int read_size:
        Used as `file_like.read(read_size)`. Must be equal to or smaller than *max_buffer_size*.

    :param bool use_list:
        If true, unpack msgpack array to Python list.
        Otherwise, unpack to Python tuple. (default: True)

    :param bool raw:
        If true, unpack msgpack raw to Python bytes.
        Otherwise, unpack to Python str by decoding with UTF-8 encoding (default).

    :param int timestamp:
        Control how timestamp type is unpacked:

            0 - Timestamp
            1 - float  (Seconds from the EPOCH)
            2 - int  (Nanoseconds from the EPOCH)
            3 - datetime.datetime  (UTC).

    :param bool strict_map_key:
        If true (default), only str or bytes are accepted for map (dict) keys.

    :param object_hook:
        When specified, it should be callable.
        Unpacker calls it with a dict argument after unpacking msgpack map.
        (See also simplejson)

    :param object_pairs_hook:
        When specified, it should be callable.
        Unpacker calls it with a list of key-value pairs after unpacking msgpack map.
        (See also simplejson)

    :param list_hook:
        When specified, it should be callable.
        Unpacker calls it with the decoded list after unpacking msgpack array.

    :param str unicode_errors:
        The error handler for decoding unicode. (default: 'strict')
        This option should be used only when you have msgpack data which
        contains invalid UTF-8 string.

    :param int max_buffer_size:
        Limits size of data waiting unpacked.  0 means 2**31-1.
        The default value is 100*1024*1024 (100MiB).
        Raises `BufferFull` exception when it is insufficient.
        You should set this parameter when unpacking data from untrusted source.

    :param int max_str_len:
        Deprecated, use *max_buffer_size* instead.
        Limits max length of str. (default: max_buffer_size)

    :param int max_bin_len:
        Deprecated, use *max_buffer_size* instead.
        Limits max length of bin. (default: max_buffer_size)

    :param int max_array_len:
        Limits max length of array.
        (default: max_buffer_size)

    :param int max_map_len:
        Limits max length of map.
        (default: max_buffer_size//2)

    :param int max_ext_len:
        Deprecated, use *max_buffer_size* instead.
        Limits max size of ext type.  (default: max_buffer_size)

    :param int max_depth:
        Limits the nesting depth of containers while decoding one message.
        The pure Python unpacker uses an explicit stack, so very deep but
        legal trees (for example 1200 levels) decode without hitting Python's
        recursion limit.  The default is ``DEFAULT_MAX_DEPTH`` (2048);
        ``0`` disables the depth check.  The same limit is enforced by
        ``unpack()``, ``skip()`` and the header readers when containers are
        opened, including across chunked ``feed()`` calls and file-like
        reads.  Aliases ``nest_limit``, ``max_nest_depth``,
        ``max_nesting_depth``, ``recursion_limit`` and
        ``max_recursion_depth`` are accepted.

    Example of streaming deserialize from file-like object::

        unpacker = Unpacker(file_like)
        for o in unpacker:
            process(o)

    Example of streaming deserialize from socket::

        unpacker = Unpacker()
        while True:
            buf = sock.recv(1024**2)
            if not buf:
                break
            unpacker.feed(buf)
            for o in unpacker:
                process(o)

    An operation that stops with ``OutOfData`` is resumable: feed more bytes
    and call the *same* method again (``unpack()`` and iteration are
    interchangeable).  Switching to a different consume method while an
    object is incomplete raises ``ValueError``, matching the C extension.

    Raises ``ExtraData`` when *packed* contains extra bytes.
    Raises ``OutOfData`` when *packed* is incomplete.
    Raises ``FormatError`` when *packed* is not valid msgpack.
    Raises ``StackError`` when *packed* contains too nested.
    Other exceptions can be raised during unpacking.
    """

    def __init__(
        self,
        file_like=None,
        *,
        read_size=0,
        use_list=True,
        raw=False,
        timestamp=0,
        strict_map_key=True,
        object_hook=None,
        object_pairs_hook=None,
        list_hook=None,
        unicode_errors=None,
        max_buffer_size=100 * 1024 * 1024,
        ext_hook=ExtType,
        max_str_len=-1,
        max_bin_len=-1,
        max_array_len=-1,
        max_map_len=-1,
        max_ext_len=-1,
        max_depth=DEFAULT_MAX_DEPTH,
        **_extra,
    ):
        for alias in _MAX_DEPTH_ALIASES:
            if alias in _extra:
                alias_value = _extra.pop(alias)
                if max_depth == DEFAULT_MAX_DEPTH:
                    max_depth = alias_value
        if _extra:
            unexpected = next(iter(_extra))
            raise TypeError(
                f"Unpacker.__init__() got an unexpected keyword argument {unexpected!r}"
            )

        if unicode_errors is None:
            unicode_errors = "strict"

        if file_like is None:
            self._feeding = True
        else:
            if not callable(file_like.read):
                raise TypeError("`file_like.read` must be callable")
            self.file_like = file_like
            self._feeding = False

        #: array of bytes fed.
        self._buffer = bytearray()
        #: Which position we currently reads
        self._buff_i = 0

        # When Unpacker is used as an iterable, between the calls to next(),
        # the buffer is not "consumed" completely, for efficiency sake.
        # Instead, it is done sloppily.  To make sure we raise BufferFull at
        # the correct moments, we have to keep track of how sloppy we were.
        # Furthermore, when the buffer is incomplete (that is: in the case
        # we raise an OutOfData) we need to rollback the buffer to the correct
        # state, which _buf_checkpoint records.
        self._buf_checkpoint = 0

        if not max_buffer_size:
            max_buffer_size = 2**31 - 1
        if max_str_len == -1:
            max_str_len = max_buffer_size
        if max_bin_len == -1:
            max_bin_len = max_buffer_size
        if max_array_len == -1:
            max_array_len = max_buffer_size
        if max_map_len == -1:
            max_map_len = max_buffer_size // 2
        if max_ext_len == -1:
            max_ext_len = max_buffer_size

        self._max_buffer_size = max_buffer_size
        if read_size > self._max_buffer_size:
            raise ValueError("read_size must be smaller than max_buffer_size")
        self._read_size = read_size or min(self._max_buffer_size, 16 * 1024)
        self._raw = bool(raw)
        self._strict_map_key = bool(strict_map_key)
        self._unicode_errors = unicode_errors
        self._use_list = use_list
        if not (0 <= timestamp <= 3):
            raise ValueError("timestamp must be 0..3")
        self._timestamp = timestamp
        self._list_hook = list_hook
        self._object_hook = object_hook
        self._object_pairs_hook = object_pairs_hook
        self._ext_hook = ext_hook
        self._max_str_len = max_str_len
        self._max_bin_len = max_bin_len
        self._max_array_len = max_array_len
        self._max_map_len = max_map_len
        self._max_ext_len = max_ext_len
        # A non-positive depth disables the nesting check.
        self._max_depth = max_depth if max_depth and max_depth > 0 else 0
        self._stream_offset = 0

        # --- Resumable explicit-stack parse state -------------------------
        # _mode is None when no top-level operation is in flight; otherwise
        # one of EX_CONSTRUCT / EX_SKIP / EX_READ_ARRAY_HEADER /
        # EX_READ_MAP_HEADER.  An OutOfData leaves this (and the machine
        # state below) intact so the same method can resume after feeding.
        self._running = False
        self._mode = None
        self._op_start = 0
        self._stack = []
        self._result = None
        self._phase = _PHASE_HEADER
        self._body_tag = None
        self._body_n = 0
        self._body_remaining = 0
        self._ext_code = None

        if list_hook is not None and not callable(list_hook):
            raise TypeError("`list_hook` is not callable")
        if object_hook is not None and not callable(object_hook):
            raise TypeError("`object_hook` is not callable")
        if object_pairs_hook is not None and not callable(object_pairs_hook):
            raise TypeError("`object_pairs_hook` is not callable")
        if object_hook is not None and object_pairs_hook is not None:
            raise TypeError("object_pairs_hook and object_hook are mutually exclusive")
        if not callable(ext_hook):
            raise TypeError("`ext_hook` is not callable")

    def feed(self, next_bytes):
        assert self._feeding
        if self._running:
            raise RuntimeError("Unpacker.feed() cannot be called while unpacking is in progress")
        view = _get_data_from_buffer(next_bytes)
        try:
            if len(self._buffer) - self._buff_i + len(view) > self._max_buffer_size:
                raise BufferFull

            # Drop bytes already accounted as consumed.  This also keeps a
            # long streaming skip from retaining the whole body.
            self._compact()

            # Use extend here: INPLACE_ADD += doesn't reliably typecast memoryview in jython
            self._buffer.extend(view if view.contiguous else view.tobytes())
        finally:
            view.release()

    def _consume(self):
        """Account for the bytes between the checkpoint and the read cursor."""
        self._stream_offset += self._buff_i - self._buf_checkpoint
        self._buf_checkpoint = self._buff_i

    def _compact(self):
        """Remove the accounted prefix of the buffer and shift the cursor."""
        self._consume()
        if self._buf_checkpoint > 0:
            del self._buffer[: self._buf_checkpoint]
            self._buff_i -= self._buf_checkpoint
            self._buf_checkpoint = 0

    def _got_extradata(self):
        return self._buff_i < len(self._buffer)

    def _get_extradata(self):
        return bytes(self._buffer[self._buff_i :])

    def read_bytes(self, n):
        """Read up to *n* raw bytes from the stream, returning ``bytes``.

        Unlike a msgpack value, a short read at EOF returns the bytes that
        were available (matching the C extension).  This is a raw byte
        escape hatch used together with ``read_array_header``.
        """
        if n < 0:
            raise ValueError("nbytes must be non-negative")
        if self._running:
            raise RuntimeError(
                "Unpacker.read_bytes() cannot be called while unpacking is in progress"
            )
        if self._mode is not None:
            raise ValueError("Cannot switch unpacking methods while an object is incomplete")

        self._running = True
        try:
            available = len(self._buffer) - self._buff_i
            nread = min(n, max(0, available))
            ret = bytes(self._buffer[self._buff_i : self._buff_i + nread])
            self._buff_i += nread
            self._consume()

            if len(ret) < n and self.file_like is not None:
                extra = self.file_like.read(n - len(ret)) or b""
                if not isinstance(extra, bytes):
                    extra = bytes(extra)
                ret += extra
                # Those bytes bypassed the internal buffer; account them
                # directly for tell().
                self._stream_offset += len(extra)
            return ret
        finally:
            self._running = False

    def _ensure(self, n):
        """Make sure at least *n* bytes are available at the cursor.

        In feed mode a shortage suspends the operation with ``OutOfData``.
        In file mode the file-like is read until enough bytes arrive or EOF.
        """
        if len(self._buffer) - self._buff_i >= n:
            return
        if self._feeding:
            raise OutOfData

        while len(self._buffer) - self._buff_i < n:
            self._compact()
            unread = len(self._buffer) - self._buff_i
            room = self._max_buffer_size - unread
            if room <= 0:
                raise BufferFull
            deficit = n - unread
            to_read = min(max(self._read_size, deficit), room)
            read_data = self.file_like.read(to_read)
            if not read_data:
                raise OutOfData
            self._buffer.extend(read_data)

    def _limit_error(self, n, limit, name):
        if n > limit:
            raise ValueError(f"{n} exceeds {name}({limit})")

    def _parse_header(self):
        """Parse one complete header atom at the cursor.

        Returns a descriptor tuple:

        * ``("imm", value)`` for an immediate/fixed value fully contained
          in the header (nil/bool/int/float/fixext);
        * ``("raw", n)`` / ``("bin", n)`` / ``("ext", code, n)`` for a
          variable-length leaf whose body follows;
        * ``("array", n)`` / ``("map", n)`` for a container header.

        A fragmented header raises ``OutOfData`` without advancing the
        cursor, so a resume simply re-parses the atom.
        """
        self._ensure(1)
        buffer = self._buffer
        i = self._buff_i
        b = buffer[i]

        if b & 0b10000000 == 0:  # positive fixnum
            self._buff_i = i + 1
            return ("imm", b)
        if b & 0b11100000 == 0b11100000:  # negative fixnum
            self._buff_i = i + 1
            return ("imm", -1 - (b ^ 0xFF))
        if b & 0b11100000 == 0b10100000:  # fixstr
            n = b & 0b00011111
            self._limit_error(n, self._max_str_len, "max_str_len")
            self._buff_i = i + 1
            return ("raw", n)
        if b & 0b11110000 == 0b10010000:  # fixarray
            n = b & 0b00001111
            self._limit_error(n, self._max_array_len, "max_array_len")
            self._buff_i = i + 1
            return ("array", n)
        if b & 0b11110000 == 0b10000000:  # fixmap
            n = b & 0b00001111
            self._limit_error(n, self._max_map_len, "max_map_len")
            self._buff_i = i + 1
            return ("map", n)
        if b == 0xC0:
            self._buff_i = i + 1
            return ("imm", None)
        if b == 0xC2:
            self._buff_i = i + 1
            return ("imm", False)
        if b == 0xC3:
            self._buff_i = i + 1
            return ("imm", True)
        if 0xC4 <= b <= 0xC6:  # bin 8/16/32
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            if len(fmt) > 0:
                (n,) = struct.unpack_from(fmt, buffer, i + 1)
            else:
                n = buffer[i + 1]
            self._buff_i = i + 1 + size
            self._limit_error(n, self._max_bin_len, "max_bin_len")
            return ("bin", n)
        if 0xC7 <= b <= 0xC9:  # ext 8/16/32 (length + typecode in trail)
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            length, code = struct.unpack_from(fmt, buffer, i + 1)
            self._buff_i = i + 1 + size
            self._limit_error(length, self._max_ext_len, "max_ext_len")
            return ("ext", code, length)
        if 0xCA <= b <= 0xD3:  # float / fixed-width ints
            size, fmt = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            if len(fmt) > 0:
                obj = struct.unpack_from(fmt, buffer, i + 1)[0]
            else:
                obj = buffer[i + 1]
            self._buff_i = i + 1 + size
            return ("imm", obj)
        if 0xD4 <= b <= 0xD8:  # fixext: typecode + fixed data, all in atom
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            if self._max_ext_len < size:
                raise ValueError(f"{size} exceeds max_ext_len({self._max_ext_len})")
            self._ensure(1 + size + 1)
            i = self._buff_i
            code, data = struct.unpack_from(fmt, buffer, i + 1)
            self._buff_i = i + 1 + size + 1
            return ("ext_value", code, bytes(data))
        if 0xD9 <= b <= 0xDB:  # str 8/16/32
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            if len(fmt) > 0:
                (n,) = struct.unpack_from(fmt, buffer, i + 1)
            else:
                n = buffer[i + 1]
            self._buff_i = i + 1 + size
            self._limit_error(n, self._max_str_len, "max_str_len")
            return ("raw", n)
        if 0xDC <= b <= 0xDD:  # array 16/32
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            (n,) = struct.unpack_from(fmt, buffer, i + 1)
            self._buff_i = i + 1 + size
            self._limit_error(n, self._max_array_len, "max_array_len")
            return ("array", n)
        if 0xDE <= b <= 0xDF:  # map 16/32
            size, fmt, _typ = _MSGPACK_HEADERS[b]
            self._ensure(1 + size)
            i = self._buff_i
            (n,) = struct.unpack_from(fmt, buffer, i + 1)
            self._buff_i = i + 1 + size
            self._limit_error(n, self._max_map_len, "max_map_len")
            return ("map", n)
        raise FormatError("Unknown header: 0x%x" % b)

    def _read_body(self, n):
        """Read and copy a complete variable-length leaf body."""
        self._ensure(n)
        start = self._buff_i
        body = bytes(self._buffer[start : start + n])
        self._buff_i = start + n
        return body

    def _make_ext(self, code, data):
        if code == -1:  # timestamp
            ts = Timestamp.from_bytes(data)
            if self._timestamp == 1:
                return ts.to_unix()
            if self._timestamp == 2:
                return ts.to_unix_nano()
            if self._timestamp == 3:
                return ts.to_datetime()
            return ts
        return self._ext_hook(code, data)

    def _build_leaf(self, tag, n, body, code=None):
        if tag == "raw":
            if self._raw:
                return body
            return body.decode("utf_8", self._unicode_errors)
        if tag == "bin":
            return body
        if tag == "ext":
            return self._make_ext(code, body)
        raise AssertionError(f"unknown leaf tag {tag!r}")

    def _drain_skip_body(self):
        """Discard a variable-length body in bounded, resumable chunks.

        The body is never materialized as one object: the cursor advances over
        whatever is buffered, the consumed prefix is reclaimed, and a shortage
        suspends with ``_body_remaining`` preserved.
        """
        remaining = self._body_remaining
        while remaining > 0:
            available = len(self._buffer) - self._buff_i
            if available <= 0:
                self._ensure(1)
                continue
            take = remaining if remaining < available else available
            self._buff_i += take
            remaining -= take
            self._body_remaining = remaining
            self._consume()
            self._compact()
        self._phase = _PHASE_HEADER

    def _open_frame(self, kind, n):
        if self._max_depth and len(self._stack) >= self._max_depth:
            raise StackError(f"nesting depth exceeds max_depth({self._max_depth})")
        if kind == TYPE_ARRAY:
            container = None if self._mode == EX_SKIP else newlist_hint(min(n, 10000))
        else:
            if self._mode == EX_SKIP:
                container = None
            elif self._object_pairs_hook is not None:
                container = []
            else:
                container = {}
        self._stack.append(_ContainerFrame(kind, n, container))

    def _finalize_frame(self, frame):
        if frame.kind == TYPE_ARRAY:
            if self._mode == EX_SKIP:
                return None
            container = frame.container
            if self._list_hook is not None:
                container = self._list_hook(container)
            # Keep the historical fallback ordering: the hook sees the list
            # and use_list=False converts the (possibly hooked) result.
            return container if self._use_list else tuple(container)

        if self._mode == EX_SKIP:
            return None
        if self._object_pairs_hook is not None:
            # The whole pairs list is built before the hook runs, so the map
            # is fully consumed even if the hook does not iterate it.
            return self._object_pairs_hook(frame.container)
        if self._object_hook is not None:
            return self._object_hook(frame.container)
        return frame.container

    def _deliver(self, value):
        """Deliver a completed value to the innermost open container.

        Returns True when it completes the top-level message (and
        ``self._result`` holds the value), False when the parser should keep
        reading the next child.  Container completion cascades to its parent.
        """
        while self._stack:
            frame = self._stack[-1]

            if frame.kind == TYPE_ARRAY:
                if self._mode != EX_SKIP:
                    frame.container.append(value)
                frame.count += 1
                if frame.count < frame.size:
                    return False
                self._stack.pop()
                value = self._finalize_frame(frame)
                continue

            # Map frame: alternate key / value slots.
            if frame.map_phase == "key":
                if self._mode == EX_CONSTRUCT:
                    key = value
                    if self._strict_map_key and type(key) not in (str, bytes):
                        raise ValueError("%s is not allowed for map key" % str(type(key)))
                    if isinstance(key, str) and self._object_pairs_hook is None:
                        key = sys.intern(key)
                    frame.key = key
                else:
                    frame.key = None
                frame.map_phase = "value"
                return False

            if self._mode == EX_CONSTRUCT:
                if self._object_pairs_hook is not None:
                    frame.container.append((frame.key, value))
                else:
                    frame.container[frame.key] = value
            frame.key = None
            frame.map_phase = "key"
            frame.count += 1
            if frame.count < frame.size:
                return False
            self._stack.pop()
            value = self._finalize_frame(frame)
            continue

        self._result = value
        return True

    def _reset_operation(self):
        self._mode = None
        self._stack = []
        self._result = None
        self._phase = _PHASE_HEADER
        self._body_tag = None
        self._body_n = 0
        self._body_remaining = 0
        self._ext_code = None

    def _drive(self):
        """Run the state machine until one top-level operation completes."""
        while True:
            if self._phase == _PHASE_HEADER:
                descriptor = self._parse_header()
                tag = descriptor[0]

                # Header-reader entry points only accept their own container
                # type and leave the stream position at the header start on
                # mismatch, exactly like the C extension.
                if self._mode == EX_READ_ARRAY_HEADER:
                    if tag == "array":
                        return descriptor[1]
                    self._buff_i = self._op_start
                    raise ValueError("Expected array")
                if self._mode == EX_READ_MAP_HEADER:
                    if tag == "map":
                        return descriptor[1]
                    self._buff_i = self._op_start
                    raise ValueError("Expected map")

                if tag == "imm" or tag == "ext_value":
                    value = descriptor[1] if tag == "imm" else descriptor[2]
                    if tag == "ext_value":
                        value = self._make_ext(descriptor[1], value)
                    if self._deliver(value):
                        return self._result
                    continue

                if tag in ("raw", "bin", "ext"):
                    if tag == "ext":
                        _tag, code, length = descriptor
                        self._ext_code = code
                    else:
                        _tag, length = descriptor
                        self._ext_code = None
                    self._body_tag = tag
                    self._body_n = length
                    if self._mode == EX_SKIP:
                        self._phase = _PHASE_SKIP_BODY
                        self._body_remaining = length
                    else:
                        self._phase = _PHASE_BODY
                    continue

                kind = TYPE_ARRAY if tag == "array" else TYPE_MAP
                n = descriptor[1]
                self._open_frame(kind, n)
                if n == 0:
                    frame = self._stack.pop()
                    completed = self._finalize_frame(frame)
                    if self._deliver(completed):
                        return self._result
                continue

            if self._phase == _PHASE_BODY:
                body = self._read_body(self._body_n)
                tag = self._body_tag
                code = self._ext_code
                self._phase = _PHASE_HEADER
                self._body_tag = None
                self._ext_code = None
                value = self._build_leaf(tag, self._body_n, body, code)
                if self._deliver(value):
                    return self._result
                continue

            # _PHASE_SKIP_BODY
            self._drain_skip_body()
            if self._deliver(None):
                return self._result

    def _run(self, mode):
        if self._running:
            raise RuntimeError(
                "Unpacker cannot be called recursively while unpacking is in progress"
            )
        if self._mode is not None and self._mode != mode:
            raise ValueError("Cannot switch unpacking methods while an object is incomplete")

        self._running = True
        if self._mode is None:
            self._mode = mode
            self._op_start = self._buff_i
            self._stack = []
            self._result = None
            self._phase = _PHASE_HEADER
            self._body_tag = None
            self._body_n = 0
            self._body_remaining = 0
            self._ext_code = None
        try:
            result = self._drive()
        except OutOfData:
            # Suspend with all machine state intact; report the real progress
            # made so far via tell().
            self._consume()
            raise
        except BaseException:
            # A format/limit/hook failure is fatal for this message: drop the
            # in-flight machine state but keep the buffer and the observable
            # cursor/offset consistent.  A fresh top-level call may resume
            # from the current position.
            self._consume()
            self._reset_operation()
            raise
        else:
            self._mode = None
            self._stack = []
            self._result = None
            self._phase = _PHASE_HEADER
            self._body_tag = None
            self._body_n = 0
            self._body_remaining = 0
            self._ext_code = None
            self._consume()
            return result
        finally:
            self._running = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return self._run(EX_CONSTRUCT)
        except OutOfData:
            raise StopIteration

    next = __next__

    def skip(self):
        """Read and ignore one object, returning ``None``."""
        self._run(EX_SKIP)

    def unpack(self):
        """Unpack one object."""
        return self._run(EX_CONSTRUCT)

    def read_array_header(self):
        """Read the header of the next array and return its element count."""
        return self._run(EX_READ_ARRAY_HEADER)

    def read_map_header(self):
        """Read the header of the next map and return its pair count."""
        return self._run(EX_READ_MAP_HEADER)

    def tell(self):
        """Number of input bytes consumed, i.e. the next object's start."""
        return self._stream_offset


class Packer:
    """
    MessagePack Packer

    Usage::

        packer = Packer()
        astream.write(packer.pack(a))
        astream.write(packer.pack(b))

    Packer's constructor has some keyword arguments:

    :param default:
        When specified, it should be callable.
        Convert user type to builtin type that Packer supports.
        See also simplejson's document.

    :param bool use_single_float:
        Use single precision float type for float. (default: False)

    :param bool autoreset:
        Reset buffer after each pack and return its content as `bytes`. (default: True).
        If set this to false, use `bytes()` to get content and `.reset()` to clear buffer.

    :param bool use_bin_type:
        Use bin type introduced in msgpack spec 2.0 for bytes.
        It also enables str8 type for unicode. (default: True)

    :param bool strict_types:
        If set to true, types will be checked to be exact. Derived classes
        from serializable types will not be serialized and will be
        treated as unsupported type and forwarded to default.
        Additionally tuples will not be serialized as lists.
        This is useful when trying to implement accurate serialization
        for python types.

    :param bool datetime:
        If set to true, datetime with tzinfo is packed into Timestamp type.
        Note that the tzinfo is stripped in the timestamp.
        You can get UTC datetime with `timestamp=3` option of the Unpacker.

    :param str unicode_errors:
        The error handler for encoding unicode. (default: 'strict')
        DO NOT USE THIS!!  This option is kept for very specific usage.

    :param int buf_size:
        Internal buffer size. This option is used only for C implementation.

    :param int max_depth:
        Maximum nesting depth while packing containers.  Defaults to
        ``DEFAULT_MAX_DEPTH`` (2048), matching the pure-Python Unpacker;
        the historical C/Packer recursion budget is 1024.  Raise Python's
        recursion limit together with this cap to pack legal trees deeper
        than 1024 (for example 1200 levels).  The alias ``nest_limit`` is
        accepted.
    """

    def __init__(
        self,
        *,
        default=None,
        use_single_float=False,
        autoreset=True,
        use_bin_type=True,
        strict_types=False,
        datetime=False,
        unicode_errors=None,
        buf_size=None,
        max_depth=DEFAULT_MAX_DEPTH,
        **_extra,
    ):
        if "nest_limit" in _extra:
            max_depth = _extra.pop("nest_limit")
        if _extra:
            unexpected = next(iter(_extra))
            raise TypeError(f"Packer.__init__() got an unexpected keyword argument {unexpected!r}")
        self._strict_types = strict_types
        self._use_float = use_single_float
        self._autoreset = autoreset
        self._use_bin_type = use_bin_type
        self._buffer = BytesIO()
        self._datetime = bool(datetime)
        self._unicode_errors = unicode_errors or "strict"
        self._max_depth = max_depth
        if default is not None and not callable(default):
            raise TypeError("default must be callable")
        self._default = default

    def _pack(
        self,
        obj,
        nest_limit=DEFAULT_RECURSE_LIMIT,
        check=isinstance,
        check_type_strict=_check_type_strict,
    ):
        default_used = False
        if self._strict_types:
            check = check_type_strict
            list_types = list
        else:
            list_types = (list, tuple)
        dict_types = (dict, frozendict)
        while True:
            if nest_limit < 0:
                raise ValueError("recursion limit exceeded")
            if obj is None:
                return self._buffer.write(b"\xc0")
            if check(obj, bool):
                if obj:
                    return self._buffer.write(b"\xc3")
                return self._buffer.write(b"\xc2")
            if check(obj, int):
                if 0 <= obj < 0x80:
                    return self._buffer.write(struct.pack("B", obj))
                if -0x20 <= obj < 0:
                    return self._buffer.write(struct.pack("b", obj))
                if 0x80 <= obj <= 0xFF:
                    return self._buffer.write(struct.pack("BB", 0xCC, obj))
                if -0x80 <= obj < 0:
                    return self._buffer.write(struct.pack(">Bb", 0xD0, obj))
                if 0xFF < obj <= 0xFFFF:
                    return self._buffer.write(struct.pack(">BH", 0xCD, obj))
                if -0x8000 <= obj < -0x80:
                    return self._buffer.write(struct.pack(">Bh", 0xD1, obj))
                if 0xFFFF < obj <= 0xFFFFFFFF:
                    return self._buffer.write(struct.pack(">BI", 0xCE, obj))
                if -0x80000000 <= obj < -0x8000:
                    return self._buffer.write(struct.pack(">Bi", 0xD2, obj))
                if 0xFFFFFFFF < obj <= 0xFFFFFFFFFFFFFFFF:
                    return self._buffer.write(struct.pack(">BQ", 0xCF, obj))
                if -0x8000000000000000 <= obj < -0x80000000:
                    return self._buffer.write(struct.pack(">Bq", 0xD3, obj))
                if not default_used and self._default is not None:
                    obj = self._default(obj)
                    default_used = True
                    continue
                raise OverflowError("Integer value out of range")
            if check(obj, (bytes, bytearray)):
                n = len(obj)
                if n >= 2**32:
                    raise ValueError("%s is too large" % type(obj).__name__)
                self._pack_bin_header(n)
                return self._buffer.write(obj)
            if check(obj, str):
                obj = obj.encode("utf-8", self._unicode_errors)
                n = len(obj)
                if n >= 2**32:
                    raise ValueError("String is too large")
                self._pack_raw_header(n)
                return self._buffer.write(obj)
            if check(obj, memoryview):
                n = obj.nbytes
                if n >= 2**32:
                    raise ValueError("Memoryview is too large")
                self._pack_bin_header(n)
                return self._buffer.write(obj)
            if check(obj, float):
                if self._use_float:
                    return self._buffer.write(struct.pack(">Bf", 0xCA, obj))
                return self._buffer.write(struct.pack(">Bd", 0xCB, obj))
            if check(obj, (ExtType, Timestamp)):
                if check(obj, Timestamp):
                    code = -1
                    data = obj.to_bytes()
                else:
                    code = obj.code
                    data = obj.data
                assert isinstance(code, int)
                assert isinstance(data, bytes)
                L = len(data)
                if L == 1:
                    self._buffer.write(b"\xd4")
                elif L == 2:
                    self._buffer.write(b"\xd5")
                elif L == 4:
                    self._buffer.write(b"\xd6")
                elif L == 8:
                    self._buffer.write(b"\xd7")
                elif L == 16:
                    self._buffer.write(b"\xd8")
                elif L <= 0xFF:
                    self._buffer.write(struct.pack(">BB", 0xC7, L))
                elif L <= 0xFFFF:
                    self._buffer.write(struct.pack(">BH", 0xC8, L))
                else:
                    self._buffer.write(struct.pack(">BI", 0xC9, L))
                self._buffer.write(struct.pack("b", code))
                self._buffer.write(data)
                return
            if check(obj, list_types):
                n = len(obj)
                self._pack_array_header(n)
                for i in range(n):
                    self._pack(obj[i], nest_limit - 1)
                return
            if check(obj, dict_types):
                return self._pack_map_pairs(len(obj), obj.items(), nest_limit - 1)

            if self._datetime and check(obj, _DateTime) and obj.tzinfo is not None:
                obj = Timestamp.from_datetime(obj)
                default_used = 1
                continue

            if not default_used and self._default is not None:
                obj = self._default(obj)
                default_used = 1
                continue

            if self._datetime and check(obj, _DateTime):
                raise ValueError(f"Cannot serialize {obj!r} where tzinfo=None")

            raise TypeError(f"Cannot serialize {obj!r}")

    def pack(self, obj):
        try:
            self._pack(obj, self._max_depth)
        except:
            self._buffer = BytesIO()  # force reset
            raise
        if self._autoreset:
            ret = self._buffer.getvalue()
            self._buffer = BytesIO()
            return ret

    def pack_map_pairs(self, pairs):
        self._pack_map_pairs(len(pairs), pairs, self._max_depth)
        if self._autoreset:
            ret = self._buffer.getvalue()
            self._buffer = BytesIO()
            return ret

    def pack_array_header(self, n):
        if n < 0:
            raise ValueError("array size must be non-negative")
        if n >= 2**32:
            raise ValueError
        self._pack_array_header(n)
        if self._autoreset:
            ret = self._buffer.getvalue()
            self._buffer = BytesIO()
            return ret

    def pack_map_header(self, n):
        if n < 0:
            raise ValueError("map size must be non-negative")
        if n >= 2**32:
            raise ValueError
        self._pack_map_header(n)
        if self._autoreset:
            ret = self._buffer.getvalue()
            self._buffer = BytesIO()
            return ret

    def pack_ext_type(self, typecode, data):
        if not isinstance(typecode, int):
            raise TypeError("typecode must have int type.")
        if not 0 <= typecode <= 127:
            raise ValueError("typecode should be 0-127")
        if not isinstance(data, bytes):
            raise TypeError("data must have bytes type")
        L = len(data)
        if L > 0xFFFFFFFF:
            raise ValueError("Too large data")
        if L == 1:
            self._buffer.write(b"\xd4")
        elif L == 2:
            self._buffer.write(b"\xd5")
        elif L == 4:
            self._buffer.write(b"\xd6")
        elif L == 8:
            self._buffer.write(b"\xd7")
        elif L == 16:
            self._buffer.write(b"\xd8")
        elif L <= 0xFF:
            self._buffer.write(b"\xc7" + struct.pack("B", L))
        elif L <= 0xFFFF:
            self._buffer.write(b"\xc8" + struct.pack(">H", L))
        else:
            self._buffer.write(b"\xc9" + struct.pack(">I", L))
        self._buffer.write(struct.pack("B", typecode))
        self._buffer.write(data)
        if self._autoreset:
            ret = self._buffer.getvalue()
            self._buffer = BytesIO()
            return ret

    def _pack_array_header(self, n):
        if n <= 0x0F:
            return self._buffer.write(struct.pack("B", 0x90 + n))
        if n <= 0xFFFF:
            return self._buffer.write(struct.pack(">BH", 0xDC, n))
        if n <= 0xFFFFFFFF:
            return self._buffer.write(struct.pack(">BI", 0xDD, n))
        raise ValueError("Array is too large")

    def _pack_map_header(self, n):
        if n <= 0x0F:
            return self._buffer.write(struct.pack("B", 0x80 + n))
        if n <= 0xFFFF:
            return self._buffer.write(struct.pack(">BH", 0xDE, n))
        if n <= 0xFFFFFFFF:
            return self._buffer.write(struct.pack(">BI", 0xDF, n))
        raise ValueError("Dict is too large")

    def _pack_map_pairs(self, n, pairs, nest_limit=DEFAULT_RECURSE_LIMIT):
        self._pack_map_header(n)
        for k, v in pairs:
            self._pack(k, nest_limit - 1)
            self._pack(v, nest_limit - 1)

    def _pack_raw_header(self, n):
        if n <= 0x1F:
            self._buffer.write(struct.pack("B", 0xA0 + n))
        elif self._use_bin_type and n <= 0xFF:
            self._buffer.write(struct.pack(">BB", 0xD9, n))
        elif n <= 0xFFFF:
            self._buffer.write(struct.pack(">BH", 0xDA, n))
        elif n <= 0xFFFFFFFF:
            self._buffer.write(struct.pack(">BI", 0xDB, n))
        else:
            raise ValueError("Raw is too large")

    def _pack_bin_header(self, n):
        if not self._use_bin_type:
            return self._pack_raw_header(n)
        elif n <= 0xFF:
            return self._buffer.write(struct.pack(">BB", 0xC4, n))
        elif n <= 0xFFFF:
            return self._buffer.write(struct.pack(">BH", 0xC5, n))
        elif n <= 0xFFFFFFFF:
            return self._buffer.write(struct.pack(">BI", 0xC6, n))
        else:
            raise ValueError("Bin is too large")

    def bytes(self):
        """Return internal buffer contents as bytes object"""
        return self._buffer.getvalue()

    def reset(self):
        """Reset internal buffer.

        This method is useful only when autoreset=False.
        """
        self._buffer = BytesIO()

    def getbuffer(self):
        """Return view of internal buffer."""
        if _USING_STRINGBUILDER:
            return memoryview(self.bytes())
        else:
            return self._buffer.getbuffer()
