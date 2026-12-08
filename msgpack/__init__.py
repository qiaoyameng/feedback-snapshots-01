# ruff: noqa: F401
import os

from .exceptions import *  # noqa: F403
from .ext import ExtType, Timestamp
from .projection import (
    DUPLICATE_ALL,
    DUPLICATE_FIRST,
    DUPLICATE_LAST,
    OVERLAP_ALL,
    OVERLAP_ANCESTOR,
    OVERLAP_DESCENDANT,
    ProjectedValue,
    compile_paths,
)

version = (1, 2, 4)
__version__ = "1.2.4"


if os.environ.get("MSGPACK_PUREPYTHON"):
    from .fallback import Packer, Unpacker, unpackb, unpackb_projected
else:
    try:
        from ._cmsgpack import Packer, Unpacker, unpackb
    except ImportError:
        from .fallback import Packer, Unpacker, unpackb, unpackb_projected
    else:
        # The projection engine lives in the pure-Python implementation and is
        # offered alongside the accelerated one-shot/streaming entry points.
        from .fallback import unpackb_projected


def pack(o, stream, **kwargs):
    """
    Pack object `o` and write it to `stream`

    See :class:`Packer` for options.
    """
    packer = Packer(**kwargs)
    stream.write(packer.pack(o))


def packb(o, **kwargs):
    """
    Pack object `o` and return packed bytes

    See :class:`Packer` for options.
    """
    return Packer(**kwargs).pack(o)


def unpack(stream, **kwargs):
    """
    Unpack an object from `stream`.

    Raises `ExtraData` when `stream` contains extra bytes.
    See :class:`Unpacker` for options.
    """
    data = stream.read()
    return unpackb(data, **kwargs)


# alias for compatibility to simplejson/marshal/pickle.
load = unpack
loads = unpackb

dump = pack
dumps = packb
