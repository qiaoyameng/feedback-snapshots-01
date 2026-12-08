"""Selective projection unpacking for the pure-Python fallback backend.

A projection walk materializes only the values whose *paths* the caller
selected.  Unselected bytes are traversed with the unpacker's regular skip
machinery, so no user objects and no ``object_hook`` / ``list_hook`` /
``ext_hook`` calls are produced for them.

The engine is iterative with an explicit frame stack.  Every parser action is
followed by a buffer checkpoint, which means an :class:`~msgpack.OutOfData`
raised mid-object can be resumed after feeding more bytes without re-emitting
any match that was already found.  Matches are only handed back once the whole
top-level object is complete, so incomplete previews never reach the caller.
"""

import sys

from .exceptions import OutOfData

EX_CONSTRUCT = 1

TYPE_ARRAY = 1
TYPE_MAP = 2

DUPLICATE_ALL = "all"
DUPLICATE_FIRST = "first"
DUPLICATE_LAST = "last"

OVERLAP_ALL = "all"
OVERLAP_ANCESTOR = "ancestor"
OVERLAP_DESCENDANT = "descendant"


class ProjectedValue:
    """One value selected by a projection.

    :ivar path: tuple of map keys / array indices leading to the value.
    :ivar value: the unpacked value, built with the same construction semantics
        as a full read.
    :ivar start: byte offset where the value's MessagePack encoding begins.
    :ivar end: byte offset one past the value's last encoded byte.
    :ivar occurrence: zero-based index among the retained values sharing the
        same *path* (repeated map keys produce several occurrences).
    """

    __slots__ = ("path", "value", "start", "end", "occurrence")

    def __init__(self, path, value, start, end, occurrence):
        self.path = path
        self.value = value
        self.start = start
        self.end = end
        self.occurrence = occurrence

    @property
    def span(self):
        """Physical byte range ``(start, end)`` of the value."""
        return (self.start, self.end)

    def __iter__(self):
        yield self.path
        yield self.value
        yield self.start
        yield self.end
        yield self.occurrence

    def __eq__(self, other):
        if isinstance(other, ProjectedValue):
            other = tuple(other)
        if isinstance(other, tuple):
            return tuple(self) == other
        return NotImplemented

    def __repr__(self):
        return (
            "ProjectedValue(path=%r, value=%r, start=%d, end=%d, occurrence=%d)"
            % (self.path, self.value, self.start, self.end, self.occurrence)
        )


class _Node:
    """Trie node for the compiled selector."""

    __slots__ = ("children", "terminal", "path")

    def __init__(self, path):
        self.children = {}
        self.terminal = False
        self.path = path


def compile_paths(paths):
    """Compile a path tuple or an iterable of path tuples into a trie."""
    if isinstance(paths, tuple):
        paths = (paths,)
    root = _Node(())
    try:
        iterator = iter(paths)
    except TypeError:
        raise TypeError("projection must be a path tuple or an iterable of path tuples")
    for path in iterator:
        if not isinstance(path, tuple):
            raise TypeError("each projection path must be a tuple of str, bytes or int segments")
        node = root
        for segment in path:
            if isinstance(segment, bool) or not isinstance(segment, (str, bytes, int)):
                raise TypeError(
                    "projection path segments must be str, bytes or int, not %s"
                    % type(segment).__name__
                )
            if isinstance(segment, int) and segment < 0:
                raise ValueError("array index in a projection path must be non-negative")
            child = node.children.get(segment)
            if child is None:
                child = _Node(node.path + (segment,))
                node.children[segment] = child
            node = child
        node.terminal = True
    return root


def terminal_paths(root):
    """Collect every terminal selector path in a compiled trie."""
    found = []

    def walk(node):
        if node.terminal:
            found.append(node.path)
        for child in node.children.values():
            walk(child)

    walk(root)
    return set(found)


def _is_container(first_byte):
    b = first_byte
    return (
        (b & 0xF0) == 0x90
        or (b & 0xF0) == 0x80
        or b == 0xDC
        or b == 0xDD
        or b == 0xDE
        or b == 0xDF
    )


class _Frame:
    __slots__ = (
        "node",
        "remaining",
        "start",
        "fully",
        "parent",
    )

    def __init__(self, node, remaining, start, fully, parent):
        self.node = node
        self.remaining = remaining
        self.start = start
        self.fully = fully
        self.parent = parent


class _ArrayFrame(_Frame):
    __slots__ = ("index", "items")

    def __init__(self, node, remaining, start, fully, parent):
        super().__init__(node, remaining, start, fully, parent)
        self.index = 0
        self.items = [] if fully else None

    def add(self, engine, value):
        if self.items is not None:
            self.items.append(value)

    def step(self, engine):
        if self.remaining == 0:
            engine.close_frame(self)
            return
        child = self.node.children.get(self.index)
        if child is None:
            if self.fully:
                value = engine.construct_value()
                self.items.append(value)
            else:
                engine.skip_value()
        else:
            engine.begin_value(child)
        # Parser state is advanced only after the (possibly resumable) I/O
        # action succeeded, so an OutOfData retry repeats the same element.
        self.index += 1
        self.remaining -= 1


class _MapFrame(_Frame):
    __slots__ = ("expecting_key", "pending_key", "child_node", "pairs")

    def __init__(self, node, remaining, start, fully, parent):
        super().__init__(node, remaining, start, fully, parent)
        self.expecting_key = True
        self.pending_key = None
        self.child_node = None
        self.pairs = [] if fully else None

    def add(self, engine, value):
        if self.pairs is not None:
            self.pairs.append((self.pending_key, value))

    def step(self, engine):
        if self.remaining == 0:
            engine.close_frame(self)
            return
        if self.expecting_key:
            # Keys are always materialized: they are needed to route the value
            # and to rebuild fully selected maps.
            key = engine.construct_value()
            unpacker = engine.unpacker
            if unpacker._strict_map_key and type(key) not in (str, bytes):
                raise ValueError("%s is not allowed for map key" % str(type(key)))
            if isinstance(key, str):
                key = sys.intern(key)
            self.pending_key = key
            try:
                self.child_node = self.node.children.get(key)
            except TypeError:
                # Unhashable key (e.g. container key with strict_map_key=False).
                self.child_node = None
            self.expecting_key = False
            return

        child = self.child_node
        if child is None:
            if self.fully:
                value = engine.construct_value()
                self.pairs.append((self.pending_key, value))
            else:
                engine.skip_value()
        else:
            engine.begin_value(child)
        # Same retry discipline as arrays: commit the pair only once its value
        # has been fully read or skipped.
        self.expecting_key = True
        self.remaining -= 1


class ProjectionExtractor:
    """Drives one projected object read over a fallback :class:`Unpacker`."""

    def __init__(self, unpacker, root, duplicates, overlap):
        self.unpacker = unpacker
        self._root = root
        self._duplicates = duplicates
        self._overlap = overlap
        self._frames = []
        self._records = []
        self._path_position = {}
        self._started = False
        self._done = False

    def run(self):
        if self._done:
            raise OutOfData("No more data to unpack.")
        if not self._started:
            # Keep _started clear until this returns so an OutOfData raised on
            # the very first byte retries the whole root value after a feed.
            self.begin_value(self._root)
            self._started = True
        while self._frames:
            self._frames[-1].step(self)
        self._done = True
        return self._finalize()

    # -- primitive parser actions -----------------------------------------

    def construct_value(self):
        unpacker = self.unpacker
        value = unpacker._unpack(EX_CONSTRUCT)
        unpacker._consume()
        return value

    def skip_value(self):
        unpacker = self.unpacker
        unpacker.begin_skip()
        unpacker._skip_pump()

    def _peek_first_byte(self):
        unpacker = self.unpacker
        unpacker._reserve(1)
        return unpacker._buffer[unpacker._buff_i]

    # - walk ---------------------------------------------------------------

    def begin_value(self, node):
        unpacker = self.unpacker
        parent = self._frames[-1] if self._frames else None
        fully = bool(parent.fully) if parent is not None else False
        start = unpacker.tell()
        first_byte = self._peek_first_byte()

        if not _is_container(first_byte):
            if node.terminal:
                value = self.construct_value()
                self._record(node, value, start, unpacker.tell())
                if fully:
                    parent.add(self, value)
            elif fully:
                parent.add(self, self.construct_value())
            else:
                self.skip_value()
            return

        typ, count, _ = unpacker._read_header()
        unpacker._consume()
        frame_fully = fully or node.terminal
        if typ == TYPE_ARRAY:
            frame = _ArrayFrame(node, count, start, frame_fully, parent)
        else:
            assert typ == TYPE_MAP
            frame = _MapFrame(node, count, start, frame_fully, parent)
        self._frames.append(frame)

    def close_frame(self, frame):
        unpacker = self.unpacker
        end = unpacker.tell()
        if frame.fully:
            result = self._build_result(frame)
        else:
            result = None
        if frame.node.terminal:
            self._record(frame.node, result, frame.start, end)
        self._frames.pop()
        if frame.parent is not None:
            frame.parent.add(self, result)

    def _build_result(self, frame):
        unpacker = self.unpacker
        if isinstance(frame, _ArrayFrame):
            items = frame.items
            if unpacker._list_hook is not None:
                items = unpacker._list_hook(items)
            return items if unpacker._use_list else tuple(items)

        pairs = frame.pairs
        if unpacker._object_pairs_hook is not None:
            return unpacker._object_pairs_hook(pairs)
        result = {}
        for key, value in pairs:
            result[key] = value
        if unpacker._object_hook is not None:
            result = unpacker._object_hook(result)
        return result

    # -- match collection --------------------------------------------------

    def _record(self, node, value, start, end):
        path = node.path
        record = (path, value, start, end)
        if self._duplicates == DUPLICATE_FIRST and path in self._path_position:
            return
        if self._duplicates == DUPLICATE_LAST and path in self._path_position:
            self._records[self._path_position[path]] = record
            return
        self._path_position[path] = len(self._records)
        self._records.append(record)

    def _finalize(self):
        records = self._records
        if self._overlap != OVERLAP_ALL:
            selected_paths = [path for path, _, _, _ in records]
            retained = []
            for path, value, start, end in records:
                if self._overlap == OVERLAP_ANCESTOR:
                    if any(self._is_descendant(path, other) for other in selected_paths):
                        continue
                else:  # OVERLAP_DESCENDANT
                    if any(self._is_descendant(other, path) for other in selected_paths):
                        continue
                retained.append((path, value, start, end))
            records = retained

        occurrences = {}
        result = []
        # Stream order: nested containers finish before their ancestors, so
        # sort by the physical start offset to report outer values first.
        for path, value, start, end in sorted(records, key=lambda record: record[2]):
            occurrence = occurrences.get(path, 0)
            occurrences[path] = occurrence + 1
            result.append(ProjectedValue(path, value, start, end, occurrence))
        return result

    @staticmethod
    def _is_descendant(descendant, ancestor):
        return (
            len(descendant) > len(ancestor)
            and descendant[: len(ancestor)] == ancestor
        )
