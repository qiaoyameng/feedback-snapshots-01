"""Migration relay for msgpack streams mixing ext-type generations.

An old relay cannot parse ext values introduced by a newer peer.  Re-encoding
them through the usual ``ext_hook`` keeps the payload but may change the outer
length header (e.g. ``fixext4`` becomes ``ext8``), so the next old endpoint no
longer receives the bytes it sent.  On top of that, two stations may own
same-numbered ext dictionaries; a relay merging both streams into one registry
can only restore one side when a dictionary is reopened.

:class:`Migrator` solves both problems:

* Known ext codes are decoded through the dictionary of the *source* batch and
  re-encoded following the approved (canonical) packing rules.
* Unknown ext codes become :class:`~msgpack.ext.UnknownExt`, which keeps the
  original encoding (header included), the source batch, and evidence that no
  definition was registered.  Packing an ``UnknownExt`` writes the original
  bytes verbatim, so an old endpoint can take the stream over.
* Dictionaries may be registered or reopened late; :meth:`Migrator.resolve`
  then resolves each captured value against the dictionary of *its own*
  source only.

``Migrator`` always uses the pure Python implementation, because the C
extension does not expose the raw ext encoding.
"""

from .ext import UnknownExt
from .fallback import Packer, Unpacker, unpackb

__all__ = ("ExtDictionary", "Migrator")


class ExtDictionary:
    """Decoder registry for one source's ext type codes.

    Decoders are callables taking ``(code, data)`` like ``ext_hook``.
    """

    def __init__(self, decoders=None):
        self._decoders = {}
        if decoders:
            self.update(decoders)

    def register(self, code, decoder=None):
        """Register *decoder* for *code*.  Usable as a decorator."""
        if decoder is None:

            def decorator(func):
                self.register(code, func)
                return func

            return decorator
        if not isinstance(code, int) or not 0 <= code <= 127:
            raise ValueError("code must be 0~127")
        if not callable(decoder):
            raise TypeError("decoder must be callable")
        self._decoders[code] = decoder
        return decoder

    def update(self, decoders):
        for code, decoder in dict(decoders).items():
            self.register(code, decoder)

    def __contains__(self, code):
        return code in self._decoders

    def __len__(self):
        return len(self._decoders)

    def decode(self, code, data):
        return self._decoders[code](code, data)


class Migrator:
    """Relay that migrates msgpack streams between ext-type generations.

    Extra keyword arguments are forwarded to the pure Python
    :class:`~msgpack.fallback.Unpacker` (e.g. ``raw=True``).
    """

    def __init__(self, **unpacker_options):
        if "ext_hook" in unpacker_options or "raw_ext_hook" in unpacker_options:
            raise TypeError("ext hooks are managed by the Migrator")
        self._unpacker_options = unpacker_options
        self._dictionaries = {}

    def register_dictionary(self, source, decoders=None):
        """Open or reopen the ext dictionary for *source*.

        Re-registering a source replaces its dictionary; values captured
        earlier keep their source tag and resolve against the new
        dictionary from then on.
        """
        dictionary = ExtDictionary(decoders)
        self._dictionaries[source] = dictionary
        return dictionary

    def dictionary(self, source):
        """Return the dictionary registered for *source*, or ``None``."""
        return self._dictionaries.get(source)

    def _make_raw_ext_hook(self, source):
        def raw_ext_hook(code, data, raw):
            dictionary = self._dictionaries.get(source)
            if dictionary is not None and code in dictionary:
                return dictionary.decode(code, data)
            return UnknownExt(code, data, raw=raw, source=source)

        return raw_ext_hook

    def unpacker(self, source, file_like=None, **kwargs):
        """Return an Unpacker tagging unknown ext values with *source*."""
        options = {**self._unpacker_options, **kwargs}
        return Unpacker(file_like, raw_ext_hook=self._make_raw_ext_hook(source), **options)

    def unpackb(self, data, source, **kwargs):
        """Unpack one object from *data*, tagging unknown exts with *source*."""
        options = {**self._unpacker_options, **kwargs}
        return unpackb(data, raw_ext_hook=self._make_raw_ext_hook(source), **options)

    def migrate(self, data, source, **kwargs):
        """Re-encode a whole byte stream from *source* and return the bytes.

        Known fields may change following the approved packing rules;
        unknown ext values are forwarded byte-identically.
        """
        unpacker = self.unpacker(source, **kwargs)
        unpacker.feed(data)
        packer = Packer()
        parts = []
        for obj in unpacker:
            parts.append(packer.pack(obj))
        return b"".join(parts)

    def migrate_stream(self, source, chunks, out, **kwargs):
        """Migrate a stream with bounded memory.

        *chunks* is an iterable of byte strings (e.g. socket reads) and
        *out* is a file-like object with ``write()``.  Objects are packed
        and written one at a time, so peak memory stays bounded by the
        largest single object rather than the whole stream.  Returns the
        number of objects migrated.
        """
        unpacker = self.unpacker(source, **kwargs)
        packer = Packer()
        count = 0
        for chunk in chunks:
            unpacker.feed(chunk)
            for obj in unpacker:
                out.write(packer.pack(obj))
                count += 1
        return count

    def resolve(self, obj):
        """Resolve captured values after a dictionary (re)opens.

        Walks *obj* and decodes every :class:`UnknownExt` whose code is
        now known to the dictionary of *its own* source.  Values from
        other sources and still-unknown codes are left untouched.
        """
        if isinstance(obj, UnknownExt):
            dictionary = self._dictionaries.get(obj.source)
            if dictionary is not None and obj.code in dictionary:
                return dictionary.decode(obj.code, obj.data)
            return obj
        if isinstance(obj, list):
            return [self.resolve(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.resolve(item) for item in obj)
        if isinstance(obj, dict):
            return {self.resolve(key): self.resolve(value) for key, value in obj.items()}
        return obj
