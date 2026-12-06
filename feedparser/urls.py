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

import re
import urllib.parse

from .html import BaseHTMLProcessor

# If you want feedparser to allow all URL schemes, set this to ()
# List culled from Python's urlparse documentation at:
#   http://docs.python.org/library/urlparse.html
# as well as from "URI scheme" at Wikipedia:
#   https://secure.wikimedia.org/wikipedia/en/wiki/URI_scheme
# Many more will likely need to be added!
ACCEPTABLE_URI_SCHEMES = (
    "file",
    "ftp",
    "gopher",
    "h323",
    "hdl",
    "http",
    "https",
    "imap",
    "magnet",
    "mailto",
    "mms",
    "news",
    "nntp",
    "prospero",
    "rsync",
    "rtsp",
    "rtspu",
    "sftp",
    "shttp",
    "sip",
    "sips",
    "snews",
    "svn",
    "svn+ssh",
    "telnet",
    "wais",
    # Additional common-but-unofficial schemes
    "aim",
    "callto",
    "cvs",
    "facetime",
    "feed",
    "git",
    "gtalk",
    "irc",
    "ircs",
    "irc6",
    "itms",
    "mms",
    "msnim",
    "skype",
    "ssh",
    "smb",
    "svn",
    "ymsg",
)

_urifixer = re.compile("^([A-Za-z][A-Za-z0-9+-.]*://)(/*)(.*?)")

# Attributes in embedded (X)HTML that may carry a URI reference.  This is
# intentionally close to ``RelativeURIResolver.relative_uris`` below and is
# used only to tell whether a value still contains an unresolved reference.
_relative_uri_attribute_re = re.compile(
    r"""\b(?:action|background|cite|classid|codebase|data|href|longdesc"""
    r"""|poster|profile|src|usemap)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)


def is_absolute_uri(uri):
    """Return whether *uri* is an absolute URI with an acceptable scheme."""

    if not uri:
        return False
    try:
        scheme = urllib.parse.urlparse(uri)[0]
    except ValueError:
        return False
    if not scheme:
        return False
    if not ACCEPTABLE_URI_SCHEMES:
        return True
    return scheme in ACCEPTABLE_URI_SCHEMES


def is_usable_base(base):
    """Return whether *base* can be used to produce an absolute URI."""

    return is_absolute_uri(base)


def has_relative_uri_references(markup):
    """Return whether embedded markup contains any unresolved URI reference."""

    if not markup:
        return False
    for match in _relative_uri_attribute_re.finditer(markup):
        value = (match.group(1) or match.group(2) or "").strip()
        if not value:
            continue
        if not is_absolute_uri(value):
            return True
    return False


def _normalize_declaration(literal):
    return _urifixer.sub(r"\1\3", literal)


def get_response_base(href, content_location):
    """Derive the response-level base URI.

    :return:
        A ``(base, base_source, base_literal, base_origin)`` tuple.
        ``base`` is an empty string when no usable base is available.
    """

    href = href or ""
    content_location = (content_location or "").strip()

    if content_location and is_absolute_uri(content_location):
        return content_location, "content-location", content_location, "content-location"
    if content_location and is_usable_base(href):
        normalized = _normalize_declaration(content_location)
        joined = _urljoin(href, normalized)
        if is_usable_base(joined):
            return joined, "content-location", content_location, "content-location"

    if is_usable_base(href):
        return href, "response", href, "response"

    return "", "none", "", "none"


def fold_base(root_base, declarations):
    """Fold xml:base declarations onto a response-level base.

    :param declarations:
        An iterable of ``(literal, source)`` pairs ordered from the root
        element down to the element being inspected.

    :return:
        A ``(base, base_source, base_literal, base_origin)`` tuple.
        ``base`` is an empty string when the declarations cannot produce a
        usable base.
    """

    base = root_base or ""
    base_source = "response" if base else "none"
    base_literal = base
    base_origin = base_source

    for literal, source in declarations:
        literal = (literal or "").strip()
        if not literal:
            continue

        scheme = ""
        try:
            scheme = urllib.parse.urlparse(literal)[0]
        except ValueError:
            scheme = ""
        if scheme and not is_absolute_uri(literal):
            # An unsafe or unsupported scheme is ignored, so references
            # continue to use the enclosing base.
            continue

        base_literal = literal
        base_source = source
        if is_absolute_uri(literal):
            base = _normalize_declaration(literal)
            base_origin = "absolute"
        elif is_usable_base(base):
            base = _urljoin(base, _normalize_declaration(literal))
            if not is_usable_base(base):
                base = ""
        elif not base:
            # Without a usable parent base the declaration remains pending.
            base = literal

    if not is_usable_base(base):
        base = ""
    return base, base_source, base_literal, base_origin


def resolve_reference(base, literal, enabled=True):
    """Resolve one URI reference.

    :return:
        A ``(resolved, state)`` tuple.  ``resolved`` is always a string;
        ``state`` is one of ``"absolute"``, ``"resolved"``, ``"literal"``,
        or ``"pending"``.
    """

    literal = (literal or "").strip()
    if is_absolute_uri(literal):
        return literal, "absolute"
    if not enabled:
        return literal, "literal"
    if not is_usable_base(base):
        return literal, "pending"
    resolved = make_safe_absolute_uri(base, literal)
    if resolved and is_absolute_uri(resolved):
        return resolved, "resolved"
    return literal, "pending"


def _urljoin(base, uri):
    uri = _urifixer.sub(r"\1\3", uri)
    try:
        uri = urllib.parse.urljoin(base, uri)
    except ValueError:
        uri = ""
    return uri


def make_safe_absolute_uri(base, rel=None):
    # bail if ACCEPTABLE_URI_SCHEMES is empty
    if not ACCEPTABLE_URI_SCHEMES:
        return _urljoin(base, rel or "")
    if not base:
        return rel or ""
    if not rel:
        try:
            scheme = urllib.parse.urlparse(base)[0]
        except ValueError:
            return ""
        if not scheme or scheme in ACCEPTABLE_URI_SCHEMES:
            return base
        return ""
    uri = _urljoin(base, rel)
    if uri.strip().split(":", 1)[0] not in ACCEPTABLE_URI_SCHEMES:
        return ""
    return uri


class RelativeURIResolver(BaseHTMLProcessor):
    relative_uris = {
        ("a", "href"),
        ("applet", "codebase"),
        ("area", "href"),
        ("audio", "src"),
        ("blockquote", "cite"),
        ("body", "background"),
        ("del", "cite"),
        ("form", "action"),
        ("frame", "longdesc"),
        ("frame", "src"),
        ("iframe", "longdesc"),
        ("iframe", "src"),
        ("head", "profile"),
        ("img", "longdesc"),
        ("img", "src"),
        ("img", "usemap"),
        ("input", "src"),
        ("input", "usemap"),
        ("ins", "cite"),
        ("link", "href"),
        ("object", "classid"),
        ("object", "codebase"),
        ("object", "data"),
        ("object", "usemap"),
        ("q", "cite"),
        ("script", "src"),
        ("source", "src"),
        ("video", "poster"),
        ("video", "src"),
    }

    def __init__(self, baseuri, encoding, _type):
        BaseHTMLProcessor.__init__(self, encoding, _type)
        self.baseuri = baseuri

    def resolve_uri(self, uri):
        return make_safe_absolute_uri(self.baseuri, uri.strip())

    def unknown_starttag(self, tag, attrs):
        attrs = self.normalize_attrs(attrs)
        attrs = [
            (
                key,
                ((tag, key) in self.relative_uris) and self.resolve_uri(value) or value,
            )
            for key, value in attrs
        ]
        super().unknown_starttag(tag, attrs)


def resolve_relative_uris(html_source, base_uri, encoding, type_):
    p = RelativeURIResolver(base_uri, encoding, type_)
    p.feed(html_source)
    return p.output()
