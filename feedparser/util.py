# Copyright 2010-2025 Kurt McKee <contactme@kurtmckee.org>
# Copyright 2002-2008 Mark Pilgrim
# All rights reserved.
#
# This file is a part of feedparser.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice,
#   this list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS 'AS IS'
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

import warnings


# Monotonic revision counter for explicit mutations of ``FeedParserDict``
# instances.  The enclosure cache uses it to notice in-place ``rel`` edits
# to shared mutable link objects without re-walking every link on each read.
_feedparser_dict_revision = 0


def _bump_feedparser_dict_revision():
    global _feedparser_dict_revision
    _feedparser_dict_revision += 1
    return _feedparser_dict_revision


def _scan_enclosure_links(links):
    """Snapshot the ``rel="enclosure"`` links in *links*.

    The links are walked in their actual order and each matching link is
    copied into a tuple of ``(name, value)`` pairs with the ``rel`` entry
    removed.  The returned snapshots are plain data so that every call to
    :attr:`FeedParserDict.enclosures` can materialize fresh, independent
    result objects.  This is the only place the links sequence is scanned.
    """

    snapshots = []
    for link in links:
        if link["rel"] == "enclosure":
            snapshots.append(
                tuple((name, value) for name, value in link.items() if name != "rel")
            )
    return tuple(snapshots)


class _EnclosuresCache:
    """Cached enclosure field snapshots for one entry's ``links``."""

    __slots__ = ("links", "length", "dict_revision", "snapshots")

    def __init__(self, links, snapshots):
        self.links = links
        self.length = len(links)
        self.dict_revision = _feedparser_dict_revision
        self.snapshots = snapshots

    def is_current(self, links):
        # O(1) fast path: a stable links sequence (same object, same length,
        # and no explicit FeedParserDict mutation anywhere) needs no scan.
        return (
            self.links is links
            and len(links) == self.length
            and _feedparser_dict_revision == self.dict_revision
        )

    def materialize(self):
        return [FeedParserDict(pairs) for pairs in self.snapshots]


class FeedParserDict(dict):
    keymap = {
        "channel": "feed",
        "items": "entries",
        "guid": "id",
        "date": "updated",
        "date_parsed": "updated_parsed",
        "description": ["summary", "subtitle"],
        "description_detail": ["summary_detail", "subtitle_detail"],
        "url": ["href"],
        "modified": "updated",
        "modified_parsed": "updated_parsed",
        "issued": "published",
        "issued_parsed": "published_parsed",
        "copyright": "rights",
        "copyright_detail": "rights_detail",
        "tagline": "subtitle",
        "tagline_detail": "subtitle_detail",
    }

    def __getitem__(self, key, _stacklevel=2):
        """
        :return: A :class:`FeedParserDict`.
        """

        if key == "category":
            try:
                return dict.__getitem__(self, "tags")[0]["term"]
            except IndexError:
                raise KeyError("object doesn't have key 'category'")
        elif key == "enclosures":
            return self._get_enclosures()
        elif key == "license":
            for link in dict.__getitem__(self, "links"):
                if link["rel"] == "license" and "href" in link:
                    return link["href"]
        elif key == "updated":
            # Temporarily help developers out by keeping the old
            # broken behavior that was reported in issue 310.
            # This fix was proposed in issue 328.
            if not dict.__contains__(self, "updated") and dict.__contains__(
                self, "published"
            ):
                warnings.warn(
                    "To avoid breaking existing software while "
                    "fixing issue 310, a temporary mapping has been created "
                    "from `updated` to `published` if `updated` doesn't "
                    "exist. This fallback will be removed in a future version "
                    "of feedparser.",
                    DeprecationWarning,
                    stacklevel=_stacklevel,
                )
                return dict.__getitem__(self, "published")
            return dict.__getitem__(self, "updated")
        elif key == "updated_parsed":
            if not dict.__contains__(self, "updated_parsed") and dict.__contains__(
                self, "published_parsed"
            ):
                warnings.warn(
                    "To avoid breaking existing software while "
                    "fixing issue 310, a temporary mapping has been created "
                    "from `updated_parsed` to `published_parsed` if "
                    "`updated_parsed` doesn't exist. This fallback will be "
                    "removed in a future version of feedparser.",
                    DeprecationWarning,
                    stacklevel=_stacklevel,
                )
                return dict.__getitem__(self, "published_parsed")
            return dict.__getitem__(self, "updated_parsed")
        else:
            realkey = self.keymap.get(key, key)
            if isinstance(realkey, list):
                for k in realkey:
                    if dict.__contains__(self, k):
                        return dict.__getitem__(self, k)
            elif dict.__contains__(self, realkey):
                return dict.__getitem__(self, realkey)
        return dict.__getitem__(self, key)

    def _get_enclosures(self):
        """Return fresh enclosure objects for the current ``links`` state.

        The links are scanned only when the cached snapshot is stale: a
        different links sequence, a changed length (append/replace/clear),
        or an in-place mutation of a tracked ``FeedParserDict`` link (such as
        a shared link whose ``rel`` is changed) forces a rescan.  Every call
        materializes new objects from the cached field snapshots, so caller
        annotations on returned enclosures never write back to ``links`` or
        leak into a later read.
        """

        links = dict.__getitem__(self, "links")
        cache = self.__dict__.get("_fp_enclosures_cache")
        if cache is None or not cache.is_current(links):
            cache = _EnclosuresCache(links, _scan_enclosure_links(links))
            self.__dict__["_fp_enclosures_cache"] = cache
        return cache.materialize()

    def __contains__(self, key):
        if key in ("updated", "updated_parsed"):
            # Temporarily help developers out by keeping the old
            # broken behavior that was reported in issue 310.
            # This fix was proposed in issue 328.
            return dict.__contains__(self, key)
        try:
            self.__getitem__(key, _stacklevel=3)
        except KeyError:
            return False
        return True

    has_key = __contains__

    def get(self, key, default=None):
        """
        :return: A :class:`FeedParserDict`.
        """

        try:
            return self.__getitem__(key, _stacklevel=3)
        except KeyError:
            return default

    def __setitem__(self, key, value):
        _bump_feedparser_dict_revision()
        key = self.keymap.get(key, key)
        if isinstance(key, list):
            key = key[0]
        return dict.__setitem__(self, key, value)

    def __delitem__(self, key):
        _bump_feedparser_dict_revision()
        return dict.__delitem__(self, key)

    def __getattr__(self, key):
        # __getattribute__() is called first; this will be called
        # only if an attribute was not already found
        try:
            return self.__getitem__(key, _stacklevel=3)
        except KeyError:
            raise AttributeError("object has no attribute '%s'" % key)

    def __hash__(self):
        # This is incorrect behavior -- dictionaries shouldn't be hashable.
        # Note to self: remove this behavior in the future.
        return id(self)
