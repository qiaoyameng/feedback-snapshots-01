Advanced usage
===============

Packer
------

autoreset
~~~~~~~~~

When you used ``autoreset=False`` option of :class:`~msgpack.Packer`, 
``pack()`` method doesn't return packed ``bytes``.

You can use :meth:`~msgpack.Packer.bytes` or :meth:`~msgpack.Packer.getbuffer` to
get packed data.

``bytes()`` returns ``bytes`` object.  ``getbuffer()`` returns some bytes-like
object.  It's concrete type is implement detail and it will be changed in future
versions.

You can reduce temporary bytes object by using ``Unpacker.getbuffer()``.

.. code-block:: python

    packer = Packer(use_bin_type=True, autoreset=False)

    packer.pack([1, 2])
    packer.pack([3, 4])

    with open('data.bin', 'wb') as f:
        f.write(packer.getbuffer())

    packer.reset()  # reset internal buffer


Projected (selective) unpacking
-------------------------------

When only a few deep fields of a large MessagePack object are needed, use
:func:`msgpack.unpackb_projected` (or :meth:`Unpacker.unpack_projected`) with
a list of *paths*. A path is a tuple of map keys (``str``/``bytes``) and array
indices (``int``). Every selected value is returned as a
:class:`~msgpack.ProjectedValue` carrying both the decoded value and its
physical byte range (``start``/``end``), so it can be re-opened later with a
full read at exactly the same offset.

.. code-block:: python

    import msgpack

    packed = msgpack.packb(
        {"id": 7, "items": [10, 20, {"k": "kept"}], "blob": b"x" * 10**6}
    )
    for result in msgpack.unpackb_projected(packed, [("id",), ("items", 2, "k")]):
        print(result.path, result.value, result.span)

Unselected values are traversed but never built: they do not call
``object_hook``, ``list_hook`` or ``ext_hook``, and unselected large
raw/bin/ext bodies are discarded as they are read, so a chunk-fed stream keeps
its peak memory small regardless of their size.

Repeated map keys are handled with ``duplicate_keys``: ``"all"`` (default),
``"first"`` or ``"last"``. When selected paths nest inside each other,
``path_overlap`` selects ``"all"`` (default), ``"ancestor"`` (outermost
values only) or ``"descendant"`` (nested values only).

With a streaming :class:`~msgpack.Unpacker`, an incomplete object raises
:class:`~msgpack.OutOfData`; feed more bytes and call
``unpack_projected()`` again. No partial result is returned before the whole
top-level object is complete, and the offsets reported on resume match a
single-shot read. The streaming method is provided by the pure-Python
implementation (:class:`msgpack.fallback.Unpacker`); ``unpackb_projected()``
is available regardless of whether the C extension is installed.
