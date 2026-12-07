from __future__ import annotations

import contextlib
import ctypes
import logging
import math
import os
import re
import sys
import tempfile
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from functools import partial
from hashlib import md5
from importlib.metadata import version
from typing import IO, TYPE_CHECKING, Any, TypeVar
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    import pathlib
    from typing import TypeGuard

    from fsspec.spec import AbstractFileSystem


DEFAULT_BLOCK_SIZE = 5 * 2**20

T = TypeVar("T")


def _unquote_userinfo(value: str) -> str:
    # Percent-decode userinfo; keep the raw value on any decode error (all-or-nothing).
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError:
        return value


def infer_storage_options(
    urlpath: str, inherit_storage_options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Infer storage options from URL path and merge it with existing storage
    options.

    Parameters
    ----------
    urlpath: str or unicode
        Either local absolute file path or URL (hdfs://namenode:8020/file.csv)
    inherit_storage_options: dict (optional)
        Its contents will get merged with the inferred information from the
        given path

    Returns
    -------
    Storage options dict.

    Examples
    --------
    >>> infer_storage_options('/mnt/datasets/test.csv')  # doctest: +SKIP
    {"protocol": "file", "path", "/mnt/datasets/test.csv"}
    >>> infer_storage_options(
    ...     'hdfs://username:pwd@node:123/mnt/datasets/test.csv?q=1',
    ...     inherit_storage_options={'extra': 'value'},
    ... )  # doctest: +SKIP
    {"protocol": "hdfs", "username": "username", "password": "pwd",
    "host": "node", "port": 123, "path": "/mnt/datasets/test.csv",
    "url_query": "q=1", "extra": "value"}
    """

    # Discover Windows paths including disk name in this special case.
    is_filesystem = re.match(r"^[a-zA-Z]:[\\/]", urlpath)

    # Discover URI according to RFC 3986: Scheme names consist of a
    # sequence of characters beginning with a letter and followed by
    # any combination of letters, digits, plus ("+"), period ("."),
    # or hyphen ("-").
    # https://datatracker.ietf.org/doc/html/rfc3986#section-3.1
    is_uri = re.match(r"^[a-zA-Z0-9+.-]+://", urlpath)

    if is_filesystem or is_uri is None:
        return {"protocol": "file", "path": urlpath}

    parsed_path = urlsplit(urlpath)
    protocol = parsed_path.scheme or "file"
    if parsed_path.fragment:
        path = "#".join([parsed_path.path, parsed_path.fragment])
    else:
        path = parsed_path.path
    if protocol == "file":
        # Special case parsing file protocol URL on Windows according to:
        # https://msdn.microsoft.com/en-us/library/jj710207.aspx
        windows_path = re.match(r"^/([a-zA-Z])[:|]([\\/].*)$", path)
        if windows_path:
            drive, path = windows_path.groups()
            path = f"{drive}:{path}"

    if protocol in ["http", "https"]:
        # for HTTP, we don't want to parse, as requests will anyway
        return {"protocol": protocol, "path": urlpath}

    options: dict[str, Any] = {"protocol": protocol, "path": path}

    if parsed_path.netloc:
        # Parse `hostname` from netloc manually because `parsed_path.hostname`
        # lowercases the hostname which is not always desirable (e.g. in S3):
        # https://github.com/dask/dask/issues/1417
        host = parsed_path.netloc.rsplit("@", 1)[-1]
        if host.startswith("[") and "]" in host:
            # An IPv6 literal carries colons of its own, so only a colon after
            # the closing bracket separates the port.
            options["host"] = host[: host.index("]") + 1]
        else:
            options["host"] = host.rsplit(":", 1)[0]

        if protocol in ("s3", "s3a", "gcs", "gs"):
            options["path"] = options["host"] + options["path"]
        else:
            options["host"] = options["host"]
        if parsed_path.port:
            options["port"] = parsed_path.port
        if parsed_path.username:
            options["username"] = _unquote_userinfo(parsed_path.username)
        if parsed_path.password:
            options["password"] = _unquote_userinfo(parsed_path.password)

    if parsed_path.query:
        options["url_query"] = parsed_path.query
    if parsed_path.fragment:
        options["url_fragment"] = parsed_path.fragment

    if inherit_storage_options:
        update_storage_options(options, inherit_storage_options)

    return options


def update_storage_options(
    options: dict[str, Any], inherited: dict[str, Any] | None = None
) -> None:
    if not inherited:
        inherited = {}
    collisions = set(options) & set(inherited)
    if collisions:
        for collision in collisions:
            if options.get(collision) != inherited.get(collision):
                raise KeyError(
                    f"Collision between inferred and specified storage "
                    f"option:\n{collision}"
                )
    options.update(inherited)


# Compression extensions registered via fsspec.compression.register_compression
compressions: dict[str, str] = {}


def infer_compression(filename: str) -> str | None:
    """Infer compression, if available, from filename.

    Infer a named compression type, if registered and available, from filename
    extension. This includes builtin (gz, bz2, zip) compressions, as well as
    optional compressions. See fsspec.compression.register_compression.
    """
    extension = os.path.splitext(filename)[-1].strip(".").lower()
    if extension in compressions:
        return compressions[extension]
    return None


def build_name_function(max_int: float) -> Callable[[int], str]:
    """Returns a function that receives a single integer
    and returns it as a string padded by enough zero characters
    to align with maximum possible integer

    >>> name_f = build_name_function(57)

    >>> name_f(7)
    '07'
    >>> name_f(31)
    '31'
    >>> build_name_function(1000)(42)
    '0042'
    >>> build_name_function(999)(42)
    '042'
    >>> build_name_function(0)(0)
    '0'
    """
    if max_int < 0:
        raise ValueError("max_int must be non-negative")
    pad_length = len(str(int(max_int)))

    def name_function(i: int) -> str:
        return str(i).zfill(pad_length)

    return name_function


def seek_delimiter(file: IO[bytes], delimiter: bytes, blocksize: int) -> bool:
    r"""Seek current file to file start, file end, or byte after delimiter seq.

    Seeks file to next chunk delimiter, where chunks are defined on file start,
    a delimiting sequence, and file end. Use file.tell() to see location afterwards.
    Note that file start is a valid split, so must be at offset > 0 to seek for
    delimiter.

    Parameters
    ----------
    file: a file
    delimiter: bytes
        a delimiter like ``b'\n'`` or message sentinel, matching file .read() type
    blocksize: int
        Number of bytes to read from the file at once.


    Returns
    -------
    Returns True if a delimiter was found, False if at file start or end.

    """

    if file.tell() == 0:
        # beginning-of-file, return without seek
        return False

    # Interface is for binary IO, with delimiter as bytes, but initialize last
    # with result of file.read to preserve compatibility with text IO.
    last: bytes | None = None
    while True:
        current = file.read(blocksize)
        if not current:
            # end-of-file without delimiter
            return False
        full = last + current if last else current
        try:
            if delimiter in full:
                i = full.index(delimiter)
                file.seek(file.tell() - (len(full) - i) + len(delimiter))
                return True
            elif len(current) < blocksize:
                # end-of-file without delimiter
                return False
        except (OSError, ValueError):
            pass
        last = full[-len(delimiter) :]


def read_block(
    f: IO[bytes],
    offset: int,
    length: int | None,
    delimiter: bytes | None = None,
    split_before: bool = False,
) -> bytes:
    """Read a block of bytes from a file

    Parameters
    ----------
    f: File
        Open file
    offset: int
        Byte offset to start read
    length: int or None
        Number of bytes to read, read through end of file if None
    delimiter: bytes (optional)
        Ensure reading starts and stops at delimiter bytestring
    split_before: bool (optional)
        Start/stop read *before* delimiter bytestring.


    If using the ``delimiter=`` keyword argument we ensure that the read
    starts and stops at delimiter boundaries that follow the locations
    ``offset`` and ``offset + length``.  If ``offset`` is zero then we
    start at zero, regardless of delimiter.  The bytestring returned WILL
    include the terminating delimiter string.

    Examples
    --------

    >>> from io import BytesIO  # doctest: +SKIP
    >>> f = BytesIO(b'Alice, 100\\nBob, 200\\nCharlie, 300')  # doctest: +SKIP
    >>> read_block(f, 0, 13)  # doctest: +SKIP
    b'Alice, 100\\nBo'

    >>> read_block(f, 0, 13, delimiter=b'\\n')  # doctest: +SKIP
    b'Alice, 100\\nBob, 200\\n'

    >>> read_block(f, 10, 10, delimiter=b'\\n')  # doctest: +SKIP
    b'Bob, 200\\nCharlie, 300'
    """
    if delimiter:
        f.seek(offset)
        found_start_delim = seek_delimiter(f, delimiter, 2**16)
        if length is None:
            if found_start_delim and split_before:
                f.seek(f.tell() - len(delimiter))
            return f.read()
        start = f.tell()
        length -= start - offset

        f.seek(start + length)
        found_end_delim = seek_delimiter(f, delimiter, 2**16)
        end = f.tell()

        # Adjust split location to before delimiter if seek found the
        # delimiter sequence, not start or end of file.
        if found_start_delim and split_before:
            start -= len(delimiter)

        if found_end_delim and split_before:
            end -= len(delimiter)

        offset = start
        length = end - start

    f.seek(offset)

    return f.read(length)


def tokenize(*args: Any, **kwargs: Any) -> str:
    """Deterministic token

    (modified from dask.base)

    >>> tokenize([1, 2, '3'])
    '9d71491b50023b06fc76928e6eddb952'

    >>> tokenize('Hello') == tokenize('Hello')
    True
    """
    if kwargs:
        args += (kwargs,)
    try:
        h = md5(str(args).encode())
    except ValueError:
        # FIPS systems: https://github.com/fsspec/filesystem_spec/issues/380
        h = md5(str(args).encode(), usedforsecurity=False)
    return h.hexdigest()


def stringify_path(filepath: str | os.PathLike[str] | pathlib.Path) -> str:
    """Attempt to convert a path-like object to a string.

    Parameters
    ----------
    filepath: object to be converted

    Returns
    -------
    filepath_str: maybe a string version of the object

    Notes
    -----
    Objects supporting the fspath protocol are coerced according to its
    __fspath__ method.

    For backwards compatibility with older Python version, pathlib.Path
    objects are specially coerced.

    Any other object is passed through unchanged, which includes bytes,
    strings, buffers, or anything else that's not even path-like.
    """
    if isinstance(filepath, str):
        return filepath
    elif hasattr(filepath, "__fspath__"):
        return filepath.__fspath__()
    elif hasattr(filepath, "path"):
        return filepath.path
    else:
        return filepath  # type: ignore[return-value]


def make_instance(
    cls: Callable[..., T], args: Sequence[Any], kwargs: dict[str, Any]
) -> T:
    inst = cls(*args, **kwargs)
    inst._determine_worker()  # type: ignore[attr-defined]
    return inst


def common_prefix(paths: Iterable[str]) -> str:
    """For a list of paths, find the shortest prefix common to all"""
    parts = [p.split("/") for p in paths]
    lmax = min(len(p) for p in parts)
    end = 0
    for i in range(lmax):
        end = all(p[i] == parts[0][i] for p in parts)
        if not end:
            break
    i += end
    return "/".join(parts[0][:i])


def other_paths(
    paths: list[str],
    path2: str | list[str],
    exists: bool = False,
    flatten: bool = False,
) -> list[str]:
    """In bulk file operations, construct a new file tree from a list of files

    Parameters
    ----------
    paths: list of str
        The input file tree
    path2: str or list of str
        Root to construct the new list in. If this is already a list of str, we just
        assert it has the right number of elements.
    exists: bool (optional)
        For a str destination, it is already exists (and is a dir), files should
        end up inside.
    flatten: bool (optional)
        Whether to flatten the input directory tree structure so that the output files
        are in the same directory.

    Returns
    -------
    list of str
    """

    if isinstance(path2, str):
        path2 = path2.rstrip("/")

        if flatten:
            path2 = ["/".join((path2, p.split("/")[-1])) for p in paths]
        else:
            cp = common_prefix(paths)
            if exists:
                cp = cp.rpartition("/")[0]
            if not cp and all(not s.startswith("/") for s in paths):
                path2 = ["/".join([path2, p]) for p in paths]
            else:
                path2 = [p.replace(cp, path2, 1) for p in paths]
    else:
        assert len(paths) == len(path2)
    return path2


def check_contained(root: str, paths: list[str]) -> None:
    """Raise if any of ``paths`` lies outside the destination ``root``.

    Bulk copies build their destination names by joining source names onto a
    destination root. Those names come from the source listing, so a name
    holding ".." segments resolves above the root and writes outside the
    destination the caller asked for.

    Parameters
    ----------
    root: str
        The destination the caller passed.
    paths: list of str
        The destination names built for that root.
    """
    root_abs = os.path.abspath(root)
    # normcase so that a case-insensitive platform does not report a false
    # escape, while the message keeps the paths as the caller would see them.
    root_key = os.path.normcase(root_abs)
    prefix = root_key.rstrip(os.sep) + os.sep
    for path in paths:
        path_abs = os.path.abspath(path)
        path_key = os.path.normcase(path_abs)
        if path_key != root_key and not path_key.startswith(prefix):
            raise ValueError(
                f"path {path!r} would be copied to {path_abs!r}, which is "
                f"outside the destination {root!r}"
            )


def is_exception(obj: Any) -> bool:
    return isinstance(obj, BaseException)


def isfilelike(f: Any) -> TypeGuard[IO[bytes]]:
    return all(hasattr(f, attr) for attr in ["read", "close", "tell"])


def get_protocol(url: str) -> str:
    url = stringify_path(url)
    parts = re.split(r"(\:\:|\://)", url, maxsplit=1)
    if len(parts) > 1:
        return parts[0]
    return "file"


def get_file_extension(url: str) -> str:
    url = stringify_path(url)
    # Only consider the final path component: a "." in a parent directory name
    # (e.g. "/path/to.dir/file") is not the file's extension.
    name = url.rsplit("/", 1)[-1]
    # A leading dot marks a hidden file rather than an extension, so ".bashrc"
    # has none, while ".hidden.txt" still has "txt".
    stem, dot, extension = name.lstrip(".").rpartition(".")
    if stem and dot:
        return extension
    return ""


def can_be_local(path: str) -> bool:
    """Can the given URL be used with open_local?"""
    from fsspec import get_filesystem_class

    try:
        return getattr(get_filesystem_class(get_protocol(path)), "local_file", False)
    except (ValueError, ImportError):
        # not in registry or import failed
        return False


def get_package_version_without_import(name: str) -> str | None:
    """For given package name, try to find the version without importing it

    Import and package.__version__ is still the backup here, so an import
    *might* happen.

    Returns either the version string, or None if the package
    or the version was not readily  found.
    """
    if name in sys.modules:
        mod = sys.modules[name]
        if hasattr(mod, "__version__"):
            return mod.__version__
    try:
        return version(name)
    except:  # noqa: E722
        pass
    try:
        import importlib

        mod = importlib.import_module(name)
        return mod.__version__
    except (ImportError, AttributeError):
        return None


def setup_logging(
    logger: logging.Logger | None = None,
    logger_name: str | None = None,
    level: str = "DEBUG",
    clear: bool = True,
) -> logging.Logger:
    if logger is None and logger_name is None:
        raise ValueError("Provide either logger object or logger name")
    logger = logger or logging.getLogger(logger_name)
    handle = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(funcName)s -- %(message)s"
    )
    handle.setFormatter(formatter)
    if clear:
        logger.handlers.clear()
    logger.addHandler(handle)
    logger.setLevel(level)
    return logger


def _unstrip_protocol(name: str, fs: AbstractFileSystem) -> str:
    return fs.unstrip_protocol(name)


def mirror_from(
    origin_name: str, methods: Iterable[str]
) -> Callable[[type[T]], type[T]]:
    """Mirror attributes and methods from the given
    origin_name attribute of the instance to the
    decorated class"""

    def origin_getter(method: str, self: Any) -> Any:
        origin = getattr(self, origin_name)
        return getattr(origin, method)

    def wrapper(cls: type[T]) -> type[T]:
        for method in methods:
            wrapped_method = partial(origin_getter, method)
            setattr(cls, method, property(wrapped_method))
        return cls

    return wrapper


@contextlib.contextmanager
def nullcontext(obj: T) -> Iterator[T]:
    yield obj


def parse_content_range_header(
    headers: Mapping[str, str],
) -> tuple[int | None, int | None, int | None]:
    """Return ``(start, end, total)`` from a ``Content-Range`` header."""
    m = re.match(r"bytes (\d+-\d+|\*)/(\d+|\*)", headers.get("Content-Range", ""))
    if not m:
        return None, None, None
    if m[1] == "*":
        start = end = None
    else:
        start, end = [int(x) for x in m[1].split("-")]
    return start, end, None if m[2] == "*" else int(m[2])


def response_is_requested_range(
    status: int, headers: Mapping[str, str], start: int | None, end: int | None
) -> bool:
    """Whether the response is the requested range, not the whole file."""
    if status == 206:
        return True
    if start is not None and parse_content_range_header(headers)[0] == start:
        return True
    if start is None or start < 0 or end is None:
        return False
    return int(headers.get("Content-Length", end + 1)) <= end - start


def range_response_window(
    out: bytes,
    status: int,
    headers: Mapping[str, str],
    start: int | None,
    end: int | None,
) -> bytes:
    """The requested window of a response body that may be the whole file."""
    lo = 0 if start is None else start
    if lo < 0 and (end is None or end >= len(out)):
        # a suffix range asks for the tail of either response
        return out[lo:]
    if status != 206:
        window = end - lo if end is not None and (lo >= 0) == (end >= 0) else None
        content_range_start = parse_content_range_header(headers)[0]
        if lo >= 0 and content_range_start is not None and content_range_start != lo:
            window = 0
        if window is not None and len(out) > window:
            if lo > 0:
                raise ValueError(
                    "The HTTP server doesn't appear to support range requests. "
                    "Only reading this file from the beginning is supported. "
                    "Open with block_size=0 for a streaming file interface."
                )
            return out[:end] if lo == 0 else out[len(out) + lo : end]
    return out


def merge_offset_ranges(
    paths: list[str],
    starts: list[int | None] | int | None,
    ends: list[int | None] | int | None,
    max_gap: int = 0,
    max_block: int | None = None,
    sort: bool = True,
    *,
    records: Mapping[str, Sequence[tuple[int, int]]] | None = None,
) -> tuple[list[str], list[int], list[int | None]]:
    """Merge adjacent byte-offset ranges when the inter-range
    gap is <= `max_gap`, and when the merged byte range does not
    exceed `max_block` (if specified). Every input range is covered by
    at least one returned range. Overlapping input ranges are merged
    where `max_block` allows it, so returned ranges may overlap once a
    chain of overlapping inputs reaches `max_block`; a single input
    range larger than `max_block` is still returned whole.

    An `end` of `None` means to the end of the file. By default, this
    function will re-order the input paths and byte ranges to ensure
    sorted order.

    Passing `sort=False` skips the re-ordering, which is only worthwhile
    when the inputs are already grouped by path and ascending by start
    within each path. Ranges that break that order still appear in the
    output, as their own range rather than merged, so coverage holds for
    any input order.

    When ``records`` is given, a mapping of path to ascending
    ``(start, end)`` record ranges, each request is first expanded to the
    records its start byte selects and the result is merged with
    :func:`merge_record_ranges`. Gaps containing records that no request
    selected may still be read, but they are not part of any request's
    result.
    """
    if records is not None:
        if not isinstance(starts, list):
            starts = [starts] * len(paths)
        if not isinstance(ends, list):
            ends = [ends] * len(paths)
        if len(starts) != len(paths) or len(ends) != len(paths):
            raise ValueError
        if any(s is None or e is None for s, e in zip(starts, ends)):
            raise ValueError("record-aware merging needs explicit starts and ends")
        return merge_record_ranges(
            paths, starts, ends, records, max_gap=max_gap, max_block=max_block
        )
    # Check input
    if not isinstance(paths, list):
        raise TypeError
    if not isinstance(starts, list):
        starts = [starts] * len(paths)
    if not isinstance(ends, list):
        ends = [ends] * len(paths)
    if len(starts) != len(paths) or len(ends) != len(paths):
        raise ValueError

    starts_i: list[int] = [s or 0 for s in starts]
    ends_i: list[int | None] = ends

    # Early Return
    if len(starts_i) <= 1:
        return paths, starts_i, ends_i

    # Sort by paths and then ranges if `sort=True`
    if sort:
        ranges = sorted(
            zip(paths, starts_i, ends_i),
            # None end sorts last (covers furthest into the file)
            key=lambda pse: (pse[0], pse[1], math.inf if pse[2] is None else pse[2]),
        )
        paths = [r[0] for r in ranges]
        starts_i = [r[1] for r in ranges]
        ends_i = [r[2] for r in ranges]

    # Loop through the coupled `paths`, `starts`, and
    # `ends`, and merge adjacent blocks when appropriate
    new_paths = paths[:1]
    new_starts = starts_i[:1]
    new_ends = ends_i[:1]
    for path, start, end in zip(paths[1:], starts_i[1:], ends_i[1:]):
        prev_end = new_ends[-1]
        if path != new_paths[-1]:
            # Cannot merge with previous block
            new_paths.append(path)
            new_starts.append(start)
            new_ends.append(end)
        elif start < new_starts[-1]:
            # Out of order (only possible when `sort=False`). Walking the
            # current block start backwards would uncover bytes already
            # attributed to it, so give this range its own block
            new_paths.append(path)
            new_starts.append(start)
            new_ends.append(end)
        elif prev_end is None:
            # Previous block already covers the rest of the file
            continue
        elif start < prev_end:
            # Overlap / nested
            if end is not None and end <= prev_end:
                # Already covered by the current block
                continue
            elif (
                end is not None
                and max_block is not None
                and (end - new_starts[-1]) > max_block
            ):
                # Extending would exceed `max_block`. Start a new block,
                # which overlaps the previous one, rather than letting a
                # chain of overlaps grow the block without bound
                new_paths.append(path)
                new_starts.append(start)
                new_ends.append(end)
            else:
                # An `end` of None extends the block to EOF; a separate
                # block would subsume the current one anyway
                new_ends[-1] = end
        elif (start - prev_end) > max_gap or (
            max_block is not None
            and (end is None or (end - new_starts[-1]) > max_block)
        ):
            # Gap too large, or merging would exceed `max_block`
            new_paths.append(path)
            new_starts.append(start)
            new_ends.append(end)
        else:
            # Merge with the previous block
            new_ends[-1] = end

    return new_paths, new_starts, new_ends


class ReadRange(tuple):
    """A ``(path, start, end)`` byte range of an actual read.

    Tuple-compatible, with the fields also available by name.
    """

    __slots__ = ()

    def __new__(cls, path, start, end):
        return tuple.__new__(cls, (path, start, end))

    path = property(lambda self: self[0])
    start = property(lambda self: self[1])
    end = property(lambda self: self[2])

    def as_dict(self):
        return {"path": self.path, "start": self.start, "end": self.end}


class Record(tuple):
    """A ``(path, start, end, data)`` record from a line-delimited file.

    The byte range locates the record in its source file, independently of
    whichever merged read happened to supply it.
    """

    __slots__ = ()

    def __new__(cls, path, start, end, data):
        return tuple.__new__(cls, (path, start, end, data))

    path = property(lambda self: self[0])
    start = property(lambda self: self[1])
    end = property(lambda self: self[2])
    data = property(lambda self: self[3])

    @property
    def range(self):
        return self.start, self.end

    def __eq__(self, other):
        if isinstance(other, (bytes, bytearray)):
            return self.data == other
        if isinstance(other, (tuple, list)):
            return tuple(self) == tuple(other)
        return NotImplemented

    __hash__ = tuple.__hash__

    def as_dict(self):
        return {
            "path": self.path,
            "start": self.start,
            "end": self.end,
            "data": self.data,
        }


class RequestRecords(list):
    """The records selected by one half-open request range.

    Behaves as a list of :class:`Record`. ``ranges`` are the selected
    records' byte ranges, ``empty`` says whether none was selected, and
    ``error`` holds a read exception under ``on_error="return"``.
    """

    def __init__(self, records=(), *, path, request, error=None):
        super().__init__(records)
        self.path = path
        self.request = request
        self.error = error

    @property
    def ranges(self):
        return [record.range for record in self]

    @property
    def source(self):
        return self.path

    @property
    def sources(self):
        return [record.path for record in self]

    @property
    def data(self):
        return b"".join(record.data for record in self)

    @property
    def empty(self):
        return len(self) == 0

    def as_dict(self):
        return {
            "path": self.path,
            "request": self.request,
            "records": [record.as_dict() for record in self],
            "ranges": self.ranges,
            "empty": self.empty,
            "error": self.error,
        }


class RecordRangeResult(list):
    """Per-request results, with the actual reads that supplied them.

    A list of :class:`RequestRecords` in input order; ``reads`` lists the
    consolidated ``(path, start, end)`` calls made underneath.
    """

    def __init__(self, requests, *, reads=()):
        super().__init__(requests)
        self.reads = [ReadRange(*read) for read in reads]

    @property
    def ranges(self):
        return [request.ranges for request in self]

    @property
    def empty(self):
        return [request.empty for request in self]

    def as_dict(self):
        return {
            "reads": [read.as_dict() for read in self.reads],
            "requests": [request.as_dict() for request in self],
        }


def _record_starts(records) -> list[int]:
    return [start for start, _ in records]


def record_ranges(records, requests):
    """Select the records whose start byte falls in each half-open request.

    ``records`` is an ascending sequence of ``(start, end)`` record ranges.
    For each ``(start, end)`` request, return the ranges of the records whose
    ``start`` is at or after ``start`` and before ``end``. A record that
    begins before the request but overlaps it does not belong to it; a record
    that begins at ``end`` does not either. Empty requests return ``[]``.
    """
    starts = _record_starts(records)
    out = []
    for start, end in requests:
        if start >= end:
            out.append([])
            continue
        first = bisect_left(starts, start)
        last = bisect_left(starts, end)
        out.append(records[first:last])
    return out


def merge_record_ranges(
    paths: list[str],
    starts: list[int],
    ends: list[int],
    records: Mapping[str, Sequence[tuple[int, int]]],
    max_gap: int = 0,
    max_block: int | None = None,
) -> tuple[list[str], list[int], list[int]]:
    """Merge half-open requests into reads that end on record boundaries.

    ``records`` maps each path to its ascending ``(start, end)`` record
    ranges. Each request is expanded to the records its start bytes select;
    those records' first start and last end define the bytes that must be
    read. Expanded ranges of the same path are merged when their gap is at
    most ``max_gap`` and the merged block stays within ``max_block``.

    A gap may contain complete records that no request selected: they can be
    part of the merged read, but they are never reported as selected records.
    Only ranges from the same path are merged.

    Returns consolidated ``(paths, starts, ends)``.
    """
    if not isinstance(paths, list):
        raise TypeError
    if len(starts) != len(paths) or len(ends) != len(paths):
        raise ValueError

    blocks_by_path: dict[str, list[tuple[int, int]]] = {}
    for path, start, end in zip(paths, starts, ends):
        if start >= end:
            continue
        selected = record_ranges(records[path], [(start, end)])[0]
        if selected:
            blocks_by_path.setdefault(path, []).append(
                (selected[0][0], selected[-1][1])
            )

    merged: list[tuple[str, int, int]] = []
    for path in sorted(blocks_by_path):
        blocks = sorted(blocks_by_path[path])
        current_start, current_end = blocks[0]
        for start, end in blocks[1:]:
            gap = start - current_end
            span = max(current_end, end) - current_start
            if gap <= max_gap and (max_block is None or span <= max_block):
                current_end = max(current_end, end)
            else:
                merged.append((path, current_start, current_end))
                current_start, current_end = start, end
        merged.append((path, current_start, current_end))

    return (
        [path for path, _, _ in merged],
        [start for _, start, _ in merged],
        [end for _, _, end in merged],
    )


def _normalise_requests(paths, starts, ends):
    if isinstance(paths, str):
        if ends is None:
            if isinstance(starts, Sequence) and not isinstance(starts, (str, bytes)):
                requests = [(int(start), int(end)) for start, end in starts]
                return [paths] * len(requests), requests
            raise TypeError("give request pairs as starts, or pass starts and ends")
        starts = [starts] if not isinstance(starts, list) else starts
        ends = [ends] * len(starts) if not isinstance(ends, list) else ends
        return [paths] * len(starts), list(zip(starts, ends))

    paths = list(paths)
    if ends is None:
        if len(starts) != len(paths):
            raise ValueError
        requests = []
        for request in starts:
            if not isinstance(request, Sequence) or isinstance(request, (str, bytes)):
                raise TypeError("starts must be (start, end) pairs when ends is None")
            requests.append(tuple(request))
        return paths, requests

    starts = [starts] * len(paths) if not isinstance(starts, list) else list(starts)
    ends = [ends] * len(paths) if not isinstance(ends, list) else list(ends)
    if len(starts) != len(paths) or len(ends) != len(paths):
        raise ValueError
    return paths, list(zip(starts, ends))


def _group_requests(paths, requests, max_gap, max_block, merge):
    groups = []
    by_path: dict[str, list[int]] = {}
    order = []
    for index, (path, (start, end)) in enumerate(zip(paths, requests)):
        if start is None or end is None or start >= end:
            continue
        if path not in by_path:
            by_path[path] = []
            order.append(path)
        by_path[path].append(index)

    for path in order:
        indices = sorted(by_path[path], key=lambda i: requests[i])
        if not merge:
            groups.extend((path, [index]) for index in indices)
            continue
        current = [indices[0]]
        current_start = requests[indices[0]][0]
        current_end = requests[indices[0]][1]
        for index in indices[1:]:
            start, end = requests[index]
            gap = start - current_end
            span = max(current_end, end) - current_start
            if gap <= max_gap and (max_block is None or span <= max_block):
                current.append(index)
                current_end = max(current_end, end)
            else:
                groups.append((path, current))
                current = [index]
                current_start, current_end = start, end
        groups.append((path, current))
    return groups


def _parse_record_boundaries(data: bytes, base: int, delimiter: bytes, size):
    starts = []
    if base == 0:
        starts.append(0)
    # A record starts right after a delimiter. A read beginning part-way
    # through a record therefore cannot claim its own first byte is a record
    # start; only delimiters actually present in the data define boundaries.
    index = data.find(delimiter)
    while index != -1:
        start = base + index + len(delimiter)
        if size is None or start < size:
            starts.append(start)
        index = data.find(delimiter, index + len(delimiter))
    return sorted(set(starts))


def _record_end(data, global_start, base, delimiter, size):
    index = data.find(delimiter, global_start - base)
    if index != -1:
        return base + index + len(delimiter)
    if size is not None:
        return size
    return None


def _select_records(record_starts, request_start, request_end):
    first = bisect_left(record_starts, request_start)
    if request_end is None:
        last = len(record_starts)
    else:
        last = bisect_left(record_starts, request_end)
    return record_starts[first:last]


def _size_of(fs, path):
    try:
        return fs.size(path)
    except Exception:
        return None


def _read_span(fs, path, start, end, reads, kwargs, cache=None):
    key = (path, start, end)
    if cache is not None and key in cache:
        return cache[key]
    reads.append((path, start, end))
    data = fs.cat_file(path, start=start, end=end, **kwargs)
    if cache is not None:
        cache[key] = data
    return data


def _group_plan(path, indices, requests, sizes, delimiter):
    """Decide the initial read for a group and whether it can stop at EOF."""
    starts = [requests[i][0] for i in indices]
    ends = [requests[i][1] for i in indices]
    size = sizes.get(path)
    group_start = min(starts)
    group_end = max(ends)
    if group_end is None:
        group_end = size
    if group_start is None:
        group_start = 0

    if (size is not None and group_start >= size) or (
        group_end is not None and group_start >= group_end
    ):
        return None
    read_start = max(0, group_start - len(delimiter))
    read_end = group_end
    if size is not None and read_end is not None:
        read_end = min(read_end, size)
    return read_start, read_end


def _finish_group(path, indices, requests, size, data, read_start, read_end, delimiter):
    """Return the final bytes, their offset, and whether any selected record
    still needs bytes beyond the data."""
    data_end = read_start + len(data)
    eof = (read_end is not None and data_end < read_end) or (
        size is not None and data_end >= size
    )

    selected = []
    for index in indices:
        request_start, request_end = requests[index]
        selected.extend(
            _select_records(
                _parse_record_boundaries(data, read_start, delimiter, size),
                request_start,
                request_end,
            )
        )
    needed = None
    if selected:
        last_start = max(selected)
        record_end = _record_end(data, last_start, read_start, delimiter, size)
        if record_end is None or record_end > data_end:
            if not eof:
                needed = last_start
    return data, read_start, eof, needed


def _fetch_group(
    fs, path, indices, requests, sizes, delimiter, reads, kwargs, cache=None
):
    plan = _group_plan(path, indices, requests, sizes, delimiter)
    size = sizes.get(path)
    if plan is None:
        return b"", (requests[indices[0]][0] or 0), True
    read_start, read_end = plan
    if read_end is None:
        data = _read_span(fs, path, read_start, None, reads, kwargs, cache)
    else:
        data = _read_span(fs, path, read_start, read_end, reads, kwargs, cache)

    data, read_start, eof, needed = _finish_group(
        path, indices, requests, size, data, read_start, read_end, delimiter
    )
    chunk = max(len(data), 64)
    while needed is not None:
        data_end = read_start + len(data)
        next_end = data_end + chunk
        if size is not None:
            next_end = min(size, next_end)
        if next_end <= data_end:
            break
        extra = _read_span(fs, path, data_end, next_end, reads, kwargs, cache)
        wanted = next_end - data_end
        if not extra:
            break
        data += extra
        if len(extra) < wanted or (size is not None and data_end + len(extra) >= size):
            eof = True
        data, read_start, eof, needed = _finish_group(
            path, indices, requests, size, data, read_start, next_end, delimiter
        )
        if eof:
            break
        chunk *= 2
    return data, read_start, eof


async def _fetch_group_async(
    fs, path, indices, requests, sizes, delimiter, reads, kwargs
):
    plan = _group_plan(path, indices, requests, sizes, delimiter)
    size = sizes.get(path)
    if plan is None:
        return b"", (requests[indices[0]][0] or 0), True
    read_start, read_end = plan
    reads.append((path, read_start, read_end))
    if read_end is None:
        data = await fs._cat_file(path, start=read_start, end=None, **kwargs)
    else:
        data = await fs._cat_file(path, start=read_start, end=read_end, **kwargs)

    data, read_start, eof, needed = _finish_group(
        path, indices, requests, size, data, read_start, read_end, delimiter
    )
    chunk = max(len(data), 64)
    while needed is not None:
        data_end = read_start + len(data)
        next_end = data_end + chunk
        if size is not None:
            next_end = min(size, next_end)
        if next_end <= data_end:
            break
        reads.append((path, data_end, next_end))
        extra = await fs._cat_file(path, start=data_end, end=next_end, **kwargs)
        wanted = next_end - data_end
        if not extra:
            break
        data += extra
        if len(extra) < wanted or (size is not None and data_end + len(extra) >= size):
            eof = True
        data, read_start, eof, needed = _finish_group(
            path, indices, requests, size, data, read_start, next_end, delimiter
        )
        if eof:
            break
        chunk *= 2
    return data, read_start, eof


async def read_record_ranges_async(
    fs,
    paths,
    starts=None,
    ends=None,
    *,
    delimiter=b"\n",
    max_gap: int | None = 64_000,
    max_block: int | None = 256_000_000,
    merge: bool = True,
    on_error: str = "return",
    **kwargs,
):
    """Asynchronous form of :func:`read_record_ranges`.

    Sizes come from ``fs._size`` and reads from ``fs._cat_file``; the record
    selection and merge rules are identical.
    """
    paths, requests = _normalise_requests(paths, starts, ends)
    sizes = {}
    for path in dict.fromkeys(paths):
        try:
            sizes[path] = await fs._size(path)
        except Exception:
            sizes[path] = None

    if not merge:
        max_gap = 0
    groups = _group_requests(paths, requests, max_gap, max_block, merge)

    reads: list[tuple[str, int, int]] = []
    fetched = {}
    for path, indices in groups:
        try:
            fetched[path, tuple(indices)] = await _fetch_group_async(
                fs, path, indices, requests, sizes, delimiter, reads, kwargs
            )
        except Exception as exc:
            if on_error == "raise":
                raise
            fetched[path, tuple(indices)] = (exc, 0, None)

    if on_error == "raise":
        out = _build_result(paths, requests, groups, sizes, fetched, delimiter)
    else:
        errors = {
            (path, tuple(indices)): item[0]
            for path, indices in groups
            for item in [fetched[path, tuple(indices)]]
            if isinstance(item[0], Exception)
        }
        good_groups = [
            (path, indices)
            for path, indices in groups
            if (path, tuple(indices)) not in errors
        ]
        out = _build_result(paths, requests, good_groups, sizes, fetched, delimiter)
        for path, indices in groups:
            exc = errors.get((path, tuple(indices)))
            if exc is not None:
                for index in indices:
                    out[index] = RequestRecords(
                        [], path=path, request=requests[index], error=exc
                    )
    return RecordRangeResult(out, reads=reads)


def _build_result(paths, requests, groups, fs_sizes, fetched, delimiter):
    cache: dict[tuple[str, int, int], Record] = {}
    out: list[RequestRecords] = [None] * len(requests)
    for path, indices in groups:
        data, base, eof = fetched[path, tuple(indices)]
        size = fs_sizes.get(path)
        starts = _parse_record_boundaries(data, base, delimiter, size)
        for index in indices:
            request = requests[index]
            start, end = request
            selected_starts = _select_records(starts, start, end)
            records = []
            for record_start in selected_starts:
                record_end = _record_end(data, record_start, base, delimiter, size)
                if record_end is None:
                    record_end = base + len(data)
                key = (path, record_start, record_end)
                if key not in cache:
                    cache[key] = Record(
                        path,
                        record_start,
                        record_end,
                        data[record_start - base : record_end - base],
                    )
                records.append(cache[key])
            out[index] = RequestRecords(records, path=path, request=request)
    for index, request in enumerate(requests):
        if out[index] is None:
            out[index] = RequestRecords([], path=paths[index], request=request)
    return out


def read_record_ranges(
    fs,
    paths,
    starts=None,
    ends=None,
    *,
    delimiter: bytes = b"\n",
    max_gap: int | None = 64_000,
    max_block: int | None = 256_000_000,
    merge: bool = True,
    on_error: str = "return",
    **kwargs,
):
    """Read newline-delimited records selected by half-open byte requests.

    A record belongs to a request when its first byte is inside that request:
    ``request.start <= record.start < request.end``. A record that merely
    overlaps the request does not belong to it, and a complete record that
    falls between two requests is never reported, even when a merged read
    covers its bytes.

    Neighbouring requests in the same file are merged into fewer underlying
    ``cat_file`` calls up to ``max_gap`` bytes apart and ``max_block`` bytes
    long. Reads are extended only to reach record ends (newline or EOF), and
    each file is read separately.

    Parameters
    ----------
    fs: AbstractFileSystem
        Filesystem whose ``cat_file`` supplies the bytes.
    paths, starts, ends:
        Parallel lists, or one path with a list of ``(start, end)`` pairs.
    delimiter: bytes
        Record terminator, by default a newline. The terminator is part of
        the record.
    merge: bool
        Set false to fetch each request separately, which gives the
        per-request baseline for comparison.
    on_error: "return" or "raise"
        Whether a failed read is attached to the affected requests or raised.

    Returns
    -------
    RecordRangeResult
        One :class:`RequestRecords` per request, in input order; its
        ``reads`` attribute lists the actual ``(path, start, end)`` calls.
    """
    paths, requests = _normalise_requests(paths, starts, ends)
    sizes = {}
    for path in dict.fromkeys(paths):
        sizes[path] = _size_of(fs, path)

    if not merge:
        max_gap = 0
    groups = _group_requests(paths, requests, max_gap, max_block, merge)

    reads: list[tuple[str, int, int]] = []
    read_cache = {}
    fetched = {}
    for path, indices in groups:
        try:
            fetched[path, tuple(indices)] = _fetch_group(
                fs,
                path,
                indices,
                requests,
                sizes,
                delimiter,
                reads,
                kwargs,
                None if merge else read_cache,
            )
        except Exception as exc:
            if on_error == "raise":
                raise
            fetched[path, tuple(indices)] = (exc, 0, None)

    if on_error == "raise":
        result = _build_result(paths, requests, groups, sizes, fetched, delimiter)
    else:
        out: list[RequestRecords | None] = [None] * len(requests)
        errors = {}
        for path, indices in groups:
            item = fetched[path, tuple(indices)]
            if isinstance(item[0], Exception):
                errors[path, tuple(indices)] = item[0]
        good_groups = [
            (path, indices)
            for path, indices in groups
            if (path, tuple(indices)) not in errors
        ]
        out = _build_result(paths, requests, good_groups, sizes, fetched, delimiter)
        for path, indices in groups:
            exc = errors.get((path, tuple(indices)))
            if exc is not None:
                for index in indices:
                    out[index] = RequestRecords(
                        [], path=path, request=requests[index], error=exc
                    )
        result = RecordRangeResult(out, reads=reads)
    if isinstance(result, RecordRangeResult):
        return result
    return RecordRangeResult(result, reads=reads)


def file_size(filelike: IO[bytes]) -> int:
    """Find length of any open read-mode file-like"""
    pos = filelike.tell()
    try:
        return filelike.seek(0, 2)
    finally:
        filelike.seek(pos)


@contextlib.contextmanager
def atomic_write(path: str, mode: str = "wb"):
    """
    A context manager that opens a temporary file next to `path` and, on exit,
    replaces `path` with the temporary file, thereby updating `path`
    atomically.
    """
    fd, fn = tempfile.mkstemp(
        dir=os.path.dirname(path), prefix=os.path.basename(path) + "-"
    )
    try:
        with open(fd, mode) as fp:
            yield fp
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fn)
        raise
    else:
        os.replace(fn, path)


def _translate(pat, STAR, QUESTION_MARK):
    # Copied from: https://github.com/python/cpython/pull/106703.
    res: list[str] = []
    add = res.append
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        i = i + 1
        if c == "*":
            # compress consecutive `*` into one
            if (not res) or res[-1] is not STAR:
                add(STAR)
        elif c == "?":
            add(QUESTION_MARK)
        elif c == "[":
            j = i
            if j < n and pat[j] == "!":
                j = j + 1
            if j < n and pat[j] == "]":
                j = j + 1
            while j < n and pat[j] != "]":
                j = j + 1
            if j >= n:
                add("\\[")
            else:
                stuff = pat[i:j]
                if "-" not in stuff:
                    stuff = stuff.replace("\\", r"\\")
                else:
                    chunks = []
                    k = i + 2 if pat[i] == "!" else i + 1
                    while True:
                        k = pat.find("-", k, j)
                        if k < 0:
                            break
                        chunks.append(pat[i:k])
                        i = k + 1
                        k = k + 3
                    chunk = pat[i:j]
                    if chunk:
                        chunks.append(chunk)
                    else:
                        chunks[-1] += "-"
                    # Remove empty ranges -- invalid in RE.
                    for k in range(len(chunks) - 1, 0, -1):
                        if chunks[k - 1][-1] > chunks[k][0]:
                            chunks[k - 1] = chunks[k - 1][:-1] + chunks[k][1:]
                            del chunks[k]
                    # Escape backslashes and hyphens for set difference (--).
                    # Hyphens that create ranges shouldn't be escaped.
                    stuff = "-".join(
                        s.replace("\\", r"\\").replace("-", r"\-") for s in chunks
                    )
                # Escape set operations (&&, ~~ and ||).
                stuff = re.sub(r"([&~|])", r"\\\1", stuff)
                i = j + 1
                if not stuff:
                    # Empty range: never match.
                    add("(?!)")
                elif stuff == "!":
                    # Negated empty range: match any character.
                    add(".")
                else:
                    if stuff[0] == "!":
                        stuff = "^" + stuff[1:]
                    elif stuff[0] in ("^", "["):
                        stuff = "\\" + stuff
                    add(f"[{stuff}]")
        else:
            add(re.escape(c))
    assert i == n
    return res


def glob_translate(pat):
    # Copied from: https://github.com/python/cpython/pull/106703.
    # The keyword parameters' values are fixed to:
    # recursive=True, include_hidden=True, seps="/"
    """Translate a pathname with shell wildcards to a regular expression."""
    # fsspec paths always use "/" as their separator (AbstractFileSystem.sep), on every
    # platform, and glob() has already put the pattern through _strip_protocol by the
    # time it reaches here. Taking the separators from os.path instead would make a
    # backslash a separator on Windows only, so a key containing one, which is an
    # ordinary character on an object store, would stop matching there.
    seps = "/"
    escaped_seps = "".join(map(re.escape, seps))
    any_sep = f"[{escaped_seps}]" if len(seps) > 1 else escaped_seps
    not_sep = f"[^{escaped_seps}]"
    one_last_segment = f"{not_sep}+"
    one_segment = f"{one_last_segment}{any_sep}"
    any_segments = f"(?:.+{any_sep})?"
    any_last_segments = ".*"
    results = []
    parts = re.split(any_sep, pat)
    last_part_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        if part == "*":
            results.append(one_segment if idx < last_part_idx else one_last_segment)
            continue
        if part == "**":
            results.append(any_segments if idx < last_part_idx else any_last_segments)
            continue
        elif "**" in part:
            raise ValueError(
                "Invalid pattern: '**' can only be an entire path component"
            )
        if part:
            results.extend(_translate(part, f"{not_sep}*", not_sep))
        if idx < last_part_idx:
            results.append(any_sep)
    res = "".join(results)
    return rf"(?s:{res})\Z"


try:
    PyBytes_FromStringAndSize = ctypes.pythonapi.PyBytes_FromStringAndSize
    PyBytes_FromStringAndSize.argtypes = (ctypes.c_void_p, ctypes.c_ssize_t)
    PyBytes_FromStringAndSize.restype = ctypes.py_object

    PyBytes_AsString = ctypes.pythonapi.PyBytes_AsString
    PyBytes_AsString.argtypes = (ctypes.py_object,)
    PyBytes_AsString.restype = ctypes.c_void_p
    HAS_CPYTHON_API = True
except Exception:
    PyBytes_FromStringAndSize = None
    PyBytes_AsString = None
    HAS_CPYTHON_API = False


# Please refer to following discussion to understand why this is required at this point
# Discussion = https://github.com/fsspec/gcsfs/pull/795#discussion_r3032749881
def _fast_slice(src_bytes: bytes, offset: int, read_size: int) -> bytes:
    if read_size == 0:
        return b""
    if offset < 0 or offset + read_size > len(src_bytes):
        raise ValueError("Slice indices out of bounds")

    if HAS_CPYTHON_API:
        dest_bytes = PyBytes_FromStringAndSize(None, read_size)
        src_ptr = PyBytes_AsString(src_bytes)
        dest_ptr = PyBytes_AsString(dest_bytes)
        # Releases the GIL
        ctypes.memmove(dest_ptr, src_ptr + offset, read_size)
        return dest_bytes
    else:
        # Standard fallback for PyPy/non-CPython
        return src_bytes[offset : offset + read_size]
