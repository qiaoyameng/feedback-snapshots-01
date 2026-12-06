# Reopen an already-parsed feed archive against a new response base.
#
# Copyright 2026 feedparser contributors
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

"""Reopen a parsed feed archive against a new response base.

Parsing resolves references against the base that was in effect where they
were declared.  Archiving keeps the original literal, the effective base, and
where that base came from.  :func:`reopen` re-folds the recorded declarations
onto a new response base and rewrites only the references that were resolved
against the response origin.
"""

from __future__ import annotations

import copy
import typing

from .urls import (
    _urljoin,
    fold_base,
    get_response_base,
    has_relative_uri_references,
    is_absolute_uri,
    resolve_reference,
    resolve_relative_uris,
)
from .util import FeedParserDict

_DETAIL_KEYS = (
    "content_detail",
    "copyright_detail",
    "description_detail",
    "info_detail",
    "rights_detail",
    "subtitle_detail",
    "summary_detail",
    "tagline_detail",
    "title_detail",
)


def _fold_declarations(response_base, declarations):
    """Fold recorded xml:base declarations onto *response_base*."""

    flattened = []
    for literal in declarations or ():
        literal = (literal or "").strip()
        if literal:
            flattened.append((literal, "attribute"))
    if not flattened:
        if response_base:
            return response_base, "response", None, "response"
        return "", "none", None, "none"
    base, base_source, base_literal, base_origin = fold_base(
        response_base, flattened
    )
    return base, base_source, base_literal, base_origin


def _rebind_detail(detail, response_base):
    """Rebind a single content detail.  Return whether anything changed."""

    if not isinstance(detail, dict):
        return False

    if "base" not in detail and "base_literal" not in detail:
        return False

    declarations = detail.get("base_declarations")
    if declarations is None:
        # Older archives may not carry the declaration evidence.  Fall back
        # to the recorded source and literal.
        source = detail.get("base_source")
        literal = detail.get("base_literal")
        if source in ("response", "none"):
            base, base_source, base_literal, base_origin = (
                response_base,
                "response",
                response_base,
                "response",
            )
        elif source == "attribute" and literal:
            base, base_source, base_literal, base_origin = _fold_declarations(
                response_base, [literal]
            )
        else:
            base = detail.get("base") or ""
            base_source = source or "none"
            base_literal = literal or ""
            base_origin = detail.get("base_origin") or "none"
    else:
        base, base_source, base_literal, base_origin = _fold_declarations(
            response_base, declarations
        )

    detail["base"] = base or None
    detail["base_source"] = base_source
    detail["base_literal"] = base_literal or None
    detail["base_origin"] = base_origin
    detail["base_pending"] = not bool(base)

    if detail.get("src_literal") is not None:
        resolve_enabled = detail.get("src_resolve_enabled", True)
        resolved, reference_state = resolve_reference(
            base, detail["src_literal"], resolve_enabled
        )
        detail["src"] = resolved
        detail["src_source"] = reference_state
        detail["src_base"] = base or None
        detail["src_base_source"] = base_source
        detail["src_pending"] = reference_state == "pending"

    _rebind_markup(detail, base)

    if isinstance(detail.get("source"), dict):
        _rebind_mapping(detail["source"], response_base)
    return True


def _rebind_markup(detail, base):
    """Re-resolve markup references that still point at an old base."""

    content_type = detail.get("type", "text/html")
    if content_type not in ("text/html", "application/xhtml+xml"):
        detail["references_resolved"] = bool(base) and bool(
            detail.get("references_resolved", False)
        )
        return

    if not detail.get("resolve_relative_uris", True):
        detail["references_resolved"] = False
        return

    unresolved = detail.get("unresolved_value")
    was_resolved = detail.get("references_resolved")
    if detail.get("base_origin") != "absolute":
        # This value was produced against the response origin (or an
        # inherited base that itself starts at the response), so re-resolve
        # the archived original against the new response base.
        if unresolved is not None and (base or was_resolved):
            if base:
                detail["value"] = resolve_relative_uris(
                    unresolved, base, "utf-8", content_type
                )
            else:
                detail["value"] = unresolved
        detail["references_resolved"] = bool(base) and not has_relative_uri_references(
            detail["value"]
        )
        return

    # The value was resolved against an absolute or inherited base.  It
    # must continue to use that address.
    detail["references_resolved"] = bool(base) and not has_relative_uri_references(
        detail["value"]
    )


def _rebind_mapping(mapping, response_base):
    if not isinstance(mapping, dict):
        return
    for key in _DETAIL_KEYS:
        detail = mapping.get(key)
        if isinstance(detail, dict):
            _rebind_detail(detail, response_base)


def _rebind_link(link, response_base):
    """Rebind one link that was resolved against the response origin."""

    if not isinstance(link, dict):
        return
    literal = link.get("href_literal")
    if literal is None or not link.get("href_response_dependent"):
        return
    resolved, reference_state = resolve_reference(
        response_base, literal, link.get("resolve_relative_uris", True)
    )
    link["href"] = resolved
    link["href_source"] = reference_state


def _rebind_entry(entry, response_base):
    if not isinstance(entry, dict):
        return
    content = entry.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                _rebind_detail(item, response_base)
    _rebind_mapping(entry, response_base)
    _rebind_links(entry, response_base)


def _rebind_links(mapping, response_base):
    links = mapping.get("links")
    if not isinstance(links, list):
        return
    old_links = [link.get("href") for link in links if isinstance(link, dict)]
    for link in links:
        _rebind_link(link, response_base)
    scalar = mapping.get("link")
    if scalar:
        for old_href, link in zip(old_links, links):
            if scalar == old_href and link.get("href") != old_href:
                mapping["link"] = link.get("href")
                break


def reopen(
    result: FeedParserDict,
    response_headers: dict[str, str] | None = None,
    *,
    response_url: str = "",
) -> FeedParserDict:
    """Return a copy of *result* rebound to a new response base.

    :param result:
        A parsed feed result, typically returned by :func:`feedparser.parse`.
    :param response_headers:
        Response headers for the new binding.  A ``content-location`` value
        is resolved against *response_url* (or the archived ``href``).
    :param response_url:
        The response URL for the new binding.  Defaults to ``result['href']``.

    Only references that depend on the response origin change.  Entries or
    content items that declared an absolute base keep their references.

    The original archive is not modified.
    """

    response_headers = response_headers or {}
    content_location = response_headers.get("content-location", "")
    response_url = response_url or result.get("href", "") or ""
    base, base_source, base_literal, base_origin = get_response_base(
        response_url, content_location
    )

    reopened = copy.deepcopy(result)

    for entry in reopened.get("entries", []):
        _rebind_entry(entry, base)
    feed = reopened.get("feed", FeedParserDict())
    _rebind_mapping(feed, base)
    _rebind_links(feed, base)

    reopened["base"] = base or None
    reopened["base_source"] = base_source
    reopened["base_literal"] = base_literal or None
    reopened["base_origin"] = base_origin
    reopened["base_pending"] = not bool(base)
    return reopened
