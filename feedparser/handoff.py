"""Local column handoff for multi-page, multi-issue feeds.

A supplier may split one column into a front page and continuation pages.
Continuation pages often arrive without a title, and the same title or the
same entry link may appear in another column.  This module assigns pages to a
column edition using only the declared column id, the declared issue and page
number, and the feed's actual ``self`` and ``next`` relationships.  Titles and
entry links are never used as ownership evidence.

The entry point is :class:`ColumnHandoff`.  Pages are registered from the
results returned by :func:`feedparser.parse`.  A page can be replaced by a
later revision of the same position; revisions from different issues are
never combined into an edition that was never published.

Suppliers declare page metadata in a handoff namespace, either with one
aggregate element::

    <fh:handoff column="world" issue="2026-49" page="1"
                revision="1" signed="desk-a"/>

or with separate elements such as ``<fh:column>``, ``<fh:issue>``,
``<fh:page>``, ``<fh:revision>``, ``<fh:signed>``, ``<fh:replaces>``, and
``<fh:withdraw>``.  A namespace is recognized when its URI contains
``"handoff"``.  Unprefixed elements with the same names are also accepted.

A revision is an overlay on the revision it replaces.  Entries it names
replace entries with the same id, ids it withdraws are removed, and entries it
does not mention remain.  A revision may therefore omit its title and still
keep the title of the signed front page it corrects, while explicitly
withdrawing an entry.  Revisions are ordered by the supplier's revision
number; a revision that arrives after a higher revision at the same position
has already been replaced and is retained only for historical page reads.
"""

from __future__ import annotations

import dataclasses
import re
import urllib.parse
from typing import Any, Mapping, Sequence

from .util import FeedParserDict

_TRUE_VALUES = {"1", "true", "yes", "y", "on", "signed"}
_FALSE_VALUES = {
    "",
    "0",
    "false",
    "no",
    "n",
    "off",
    "unsigned",
    "none",
    "null",
}
_HANDOFF_MARKER = "handoff"

_COLUMN_FIELDS = ("column", "column_id", "columnid", "section")
_ISSUE_FIELDS = ("issue", "issue_id", "edition", "period", "issue_number")
_PAGE_FIELDS = ("page", "page_number", "page_no", "pageindex", "page_index")
_REVISION_FIELDS = ("revision", "rev", "version")
_SIGNED_FIELDS = ("signed", "signature", "signed_by", "signedby", "signoff")
_SIGNER_FIELDS = ("signed_by", "signedby", "signer", "signature_by")
_REPLACES_FIELDS = ("replaces", "replaced", "replaces_page", "supersedes")
_WITHDRAW_FIELDS = (
    "withdraw",
    "withdrawn",
    "withdrawal",
    "withdraw_entry",
    "withdraw_entries",
    "remove",
    "removed",
)
_COMPLETE_FIELDS = ("complete", "replace_all", "replace_page", "full")
_MODE_FIELDS = ("mode", "revision_mode")


@dataclasses.dataclass(frozen=True)
class Source:
    """The supplier that an entry came from."""

    id: str | None
    title: str | None
    link: str | None

    def as_dict(self) -> FeedParserDict:
        return FeedParserDict(id=self.id, title=self.title, link=self.link)


@dataclasses.dataclass(frozen=True)
class Entry:
    """One entry in a page declaration."""

    id: str
    title: str | None
    link: str | None
    source: Source | None

    def as_dict(self, page: int | None = None) -> FeedParserDict:
        result = FeedParserDict(
            id=self.id,
            title=self.title,
            link=self.link,
            source=self.source.as_dict() if self.source else None,
            page=page,
        )
        if self.source:
            result["source_id"] = self.source.id
            result["source_title"] = self.source.title
            result["source_link"] = self.source.link
        return result


@dataclasses.dataclass(frozen=True)
class Diagnostic:
    """A concrete problem found while registering or composing an edition."""

    code: str
    message: str
    column: str | None = None
    issue: str | None = None
    page: int | None = None
    revision: int | None = None
    expected: str | None = None
    actual: str | None = None

    def as_dict(self) -> FeedParserDict:
        return FeedParserDict(
            code=self.code,
            message=self.message,
            column=self.column,
            issue=self.issue,
            page=self.page,
            revision=self.revision,
            expected=self.expected,
            actual=self.actual,
        )


@dataclasses.dataclass(frozen=True)
class PageDeclaration:
    """A single page as declared by the supplier."""

    column: str
    issue: str
    page: int
    revision: int
    signed: bool
    signed_by: str | None
    self_url: str | None
    next_url: str | None
    replaces: str | None
    title: str | None
    entries: tuple[Entry, ...]
    withdrawals: tuple[str, ...]
    complete: bool
    mode: str | None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.column, self.issue, self.page

    @property
    def fingerprint(self) -> tuple[Any, ...]:
        return (
            self.column,
            self.issue,
            self.page,
            self.revision,
            self.signed,
            self.signed_by,
            _normalize_url(self.self_url),
            _normalize_url(self.next_url),
            _normalize_url(self.replaces),
            self.title,
            tuple(
                (
                    entry.id,
                    entry.title,
                    _normalize_url(entry.link),
                    entry.source.id if entry.source else None,
                    entry.source.title if entry.source else None,
                    _normalize_url(entry.source.link)
                    if entry.source
                    else None,
                )
                for entry in self.entries
            ),
            self.withdrawals,
            self.complete,
            self.mode,
        )


@dataclasses.dataclass(frozen=True)
class PageRevision:
    """A registered revision, retaining the order in which it arrived."""

    declaration: PageDeclaration
    arrival: int
    historical_only: bool = False

    @property
    def revision(self) -> int:
        return self.declaration.revision

    @property
    def page(self) -> int:
        return self.declaration.page

    @property
    def fingerprint(self) -> tuple[Any, ...]:
        return self.declaration.fingerprint


@dataclasses.dataclass(frozen=True)
class PageState:
    """The effective state of one page after applying its revisions."""

    declaration: PageDeclaration
    revision: int
    entries: tuple[Entry, ...]
    withdrawals: tuple[str, ...]
    title: str | None
    signed: bool
    signed_by: str | None
    self_url: str | None
    next_url: str | None

    @property
    def page(self) -> int:
        return self.declaration.page


@dataclasses.dataclass(frozen=True)
class EditionEntry:
    """An entry placed in a published edition."""

    id: str
    title: str | None
    link: str | None
    source: Source | None
    page: int

    def as_dict(self) -> FeedParserDict:
        result = FeedParserDict(
            id=self.id,
            title=self.title,
            link=self.link,
            source=self.source.as_dict() if self.source else None,
            page=self.page,
        )
        if self.source:
            result["source_id"] = self.source.id
            result["source_title"] = self.source.title
            result["source_link"] = self.source.link
        return result


@dataclasses.dataclass(frozen=True)
class Edition:
    """A column edition as it was published at one point in time."""

    column: str
    issue: str
    title: str | None
    entries: tuple[EditionEntry, ...]
    pages: tuple[int, ...]
    sources: tuple[Source, ...]
    complete: bool
    published: bool
    sequence: int | None
    diagnostics: tuple[Diagnostic, ...]
    historical: bool = False

    def as_dict(self) -> FeedParserDict:
        return FeedParserDict(
            column=self.column,
            issue=self.issue,
            title=self.title,
            entries=[entry.as_dict() for entry in self.entries],
            pages=list(self.pages),
            sources=[source.as_dict() for source in self.sources],
            complete=self.complete,
            published=self.published,
            sequence=self.sequence,
            diagnostics=[item.as_dict() for item in self.diagnostics],
            historical=self.historical,
        )


@dataclasses.dataclass(frozen=True)
class IngestResult:
    """The result of handing one parsed feed to :class:`ColumnHandoff`."""

    declaration: PageDeclaration | None
    accepted: bool
    superseded: bool
    changed: bool
    current: Edition | None
    diagnostics: tuple[Diagnostic, ...]

    def as_dict(self) -> FeedParserDict:
        return FeedParserDict(
            accepted=self.accepted,
            superseded=self.superseded,
            changed=self.changed,
            current=self.current.as_dict() if self.current else None,
            diagnostics=[item.as_dict() for item in self.diagnostics],
        )


def _normalize_url(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme and not parts.netloc:
        return url
    return urllib.parse.urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            parts.query,
            "",
        )
    )


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, Mapping):
        for key in ("value", "ref", "id", "name"):
            if key in value:
                return _as_text(value[key])
    if isinstance(value, (list, tuple)):
        for item in value:
            text = _as_text(item)
            if text:
                return text
    return None


def _as_int(value: Any) -> int | None:
    text = _as_text(value)
    if text is None:
        return None
    match = re.search(r"[0-9]+", text)
    if not match:
        return None
    return int(match.group(0))


def _as_bool(value: Any) -> bool | None:
    text = _as_text(value)
    if text is None:
        return None
    lowered = text.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return True


def _as_ids(value: Any) -> tuple[str, ...]:
    texts: list[str] = []
    if isinstance(value, (list, tuple, set)):
        for item in value:
            texts.extend(_as_ids(item))
    elif isinstance(value, Mapping):
        for key in ("ref", "id", "entry", "entries", "value", "ids"):
            if key in value:
                texts.extend(_as_ids(value[key]))
    else:
        text = _as_text(value)
        if text:
            texts.extend(part for part in re.split(r"[\s,]+", text) if part)
    return tuple(texts)


def _is_handoff_prefix(prefix: str, prefixes: set[str]) -> bool:
    lowered = prefix.lower()
    return (
        prefix in prefixes
        or lowered in {"fh", "handoff", "column_handoff", "columnhandoff"}
        or _HANDOFF_MARKER in lowered
    )


def _prefixed_key(key: str, field: str, prefixes: set[str]) -> bool:
    suffix = "_" + field
    if not key.endswith(suffix):
        return False
    prefix = key[: -len(suffix)]
    return bool(prefix) and _is_handoff_prefix(prefix, prefixes)


def _field(
    data: Mapping[str, Any], fields: Sequence[str], prefixes: set[str]
) -> Any:
    for field in fields:
        if field in data and data[field] not in (None, ""):
            return data[field]
    for key, value in data.items():
        if value in (None, ""):
            continue
        for field in fields:
            if _prefixed_key(key, field, prefixes):
                return value
    return None


def _merge_handoff_blocks(
    feed: Mapping[str, Any], prefixes: set[str]
) -> dict[str, Any]:
    data: dict[str, Any] = dict(feed)
    for key, value in feed.items():
        if not isinstance(value, Mapping):
            continue
        if not _prefixed_key(key, "handoff", prefixes):
            continue
        for attr, attr_value in value.items():
            data.setdefault(attr, attr_value)
    return data


def _handoff_prefixes(parsed: Mapping[str, Any]) -> set[str]:
    prefixes: set[str] = set()
    namespaces = parsed.get("namespaces") or {}
    if isinstance(namespaces, Mapping):
        for prefix, uri in namespaces.items():
            if isinstance(uri, str) and _HANDOFF_MARKER in uri.lower():
                prefixes.add(str(prefix))
    feed = parsed.get("feed") or {}
    if isinstance(feed, Mapping):
        for key in feed:
            if not isinstance(key, str) or "_" not in key:
                continue
            prefix = key.rsplit("_", 1)[0]
            if _HANDOFF_MARKER in prefix.lower() or prefix.lower() in {
                "fh",
                "handoff",
            }:
                prefixes.add(prefix)
    return prefixes


def _entry_source(raw: Mapping[str, Any]) -> Source | None:
    source = raw.get("source")
    if not isinstance(source, Mapping):
        return None
    source_id = _as_text(source.get("id"))
    source_title = _as_text(source.get("title"))
    source_link = _as_text(source.get("link"))
    if not source_link:
        links = source.get("links") or []
        for link in links:
            if isinstance(link, Mapping) and link.get("rel") == "alternate":
                source_link = _as_text(link.get("href"))
                break
    if not any((source_id, source_title, source_link)):
        return None
    return Source(id=source_id, title=source_title, link=source_link)


def _entry_link(raw: Mapping[str, Any]) -> str | None:
    link = _as_text(raw.get("link"))
    if link:
        return link
    links = raw.get("links") or []
    for item in links:
        if isinstance(item, Mapping) and item.get("rel") == "alternate":
            return _as_text(item.get("href"))
    return None


def _entry_withdrawals(raw: Mapping[str, Any]) -> tuple[str, ...]:
    ids: list[str] = []
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        local = key.rsplit("_", 1)[-1]
        if local not in _WITHDRAW_FIELDS:
            continue
        ids.extend(_as_ids(value))
    return tuple(ids)


def _entry_is_withdrawn(raw: Mapping[str, Any]) -> bool:
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        local = key.rsplit("_", 1)[-1]
        if local not in ("withdrawn", "withdraw"):
            continue
        if isinstance(value, Mapping) and (
            value.get("ref") or value.get("id")
        ):
            continue
        if _as_bool(value):
            return True
    return False


def _feed_links(
    feed: Mapping[str, Any],
) -> tuple[str | None, str | None, tuple[Diagnostic, ...]]:
    diagnostics: list[Diagnostic] = []
    self_urls: list[str] = []
    next_urls: list[str] = []
    links = feed.get("links") or []
    for item in links:
        if not isinstance(item, Mapping):
            continue
        rel = str(item.get("rel") or "").lower()
        href = _as_text(item.get("href"))
        if not href:
            continue
        if rel == "self":
            self_urls.append(href)
        elif rel == "next":
            next_urls.append(href)
    diagnostics.extend(_duplicate_link_diagnostics("self", self_urls))
    diagnostics.extend(_duplicate_link_diagnostics("next", next_urls))
    return (
        self_urls[0] if self_urls else None,
        next_urls[0] if next_urls else None,
        tuple(diagnostics),
    )


def _duplicate_link_diagnostics(
    rel: str, urls: Sequence[str]
) -> list[Diagnostic]:
    distinct = {_normalize_url(url) for url in urls}
    if len(distinct) <= 1:
        return []
    return [
        Diagnostic(
            code="duplicate_link",
            message=f"multiple distinct {rel!r} links were declared",
            expected=rel,
            actual=", ".join(sorted(url for url in distinct if url)),
        )
    ]


def _parse_entries(
    parsed: Mapping[str, Any],
) -> tuple[tuple[Entry, ...], tuple[str, ...], tuple[Diagnostic, ...]]:
    entries: list[Entry] = []
    withdrawals: list[str] = []
    diagnostics: list[Diagnostic] = []
    raw_entries = parsed.get("entries") or []
    for index, raw in enumerate(raw_entries):
        if not isinstance(raw, Mapping):
            continue
        entry_id = _as_text(raw.get("id")) or _as_text(raw.get("guid"))
        link = _entry_link(raw)
        if not entry_id:
            entry_id = link or f"entry-{index + 1}"
            diagnostics.append(
                Diagnostic(
                    code="entry_missing_id",
                    message=(
                        "an entry did not declare an id; its link was used "
                        "as a page-local key"
                    ),
                    actual=entry_id,
                )
            )
        withdrawals.extend(_entry_withdrawals(raw))
        if _entry_is_withdrawn(raw):
            withdrawals.append(entry_id)
            continue
        entries.append(
            Entry(
                id=entry_id,
                title=_as_text(raw.get("title")),
                link=link,
                source=_entry_source(raw),
            )
        )
    return tuple(entries), tuple(withdrawals), tuple(diagnostics)


def _coerce_parsed(parsed: Any) -> Mapping[str, Any]:
    if isinstance(parsed, Mapping):
        return parsed
    from .api import parse

    return parse(parsed)


def declaration_from_parsed(
    parsed: Mapping[str, Any],
) -> tuple[PageDeclaration | None, tuple[Diagnostic, ...]]:
    """Extract one page declaration from a feedparser result."""

    parsed = _coerce_parsed(parsed)
    prefixes = _handoff_prefixes(parsed)
    feed = parsed.get("feed") or {}
    if not isinstance(feed, Mapping):
        feed = {}
    data = _merge_handoff_blocks(feed, prefixes)
    diagnostics: list[Diagnostic] = []

    column = _as_text(_field(data, _COLUMN_FIELDS, prefixes))
    issue = _as_text(_field(data, _ISSUE_FIELDS, prefixes))
    page = _as_int(_field(data, _PAGE_FIELDS, prefixes))
    revision_raw = _field(data, _REVISION_FIELDS, prefixes)
    revision = _as_int(revision_raw)

    if column is None:
        diagnostics.append(
            Diagnostic(
                code="missing_column_declaration",
                message="the feed did not declare a column id",
            )
        )
    if issue is None:
        diagnostics.append(
            Diagnostic(
                code="missing_issue_declaration",
                message="the feed did not declare a publication issue",
                column=column,
            )
        )
    if page is None:
        diagnostics.append(
            Diagnostic(
                code="missing_page_declaration",
                message="the feed did not declare a page number",
                column=column,
                issue=issue,
            )
        )
    if revision is None:
        revision = 1
        if revision_raw not in (None, ""):
            diagnostics.append(
                Diagnostic(
                    code="invalid_revision",
                    message="the declared revision was not an integer",
                    column=column,
                    issue=issue,
                    page=page,
                    actual=_as_text(revision_raw),
                )
            )
    if not all((column, issue, page)):
        return None, tuple(diagnostics)

    signed_raw = _field(data, _SIGNED_FIELDS, prefixes)
    signed_by = _as_text(_field(data, _SIGNER_FIELDS, prefixes))
    if signed_by:
        signed = True
    else:
        parsed_signed = _as_bool(signed_raw)
        signed = bool(parsed_signed)
        if signed and signed_raw is not None:
            text = _as_text(signed_raw)
            if text and text.lower() not in _TRUE_VALUES:
                signed_by = text

    replaces = _as_text(_field(data, _REPLACES_FIELDS, prefixes))
    complete = bool(_as_bool(_field(data, _COMPLETE_FIELDS, prefixes)))
    mode = _as_text(_field(data, _MODE_FIELDS, prefixes))

    withdrawals = list(_as_ids(_field(data, _WITHDRAW_FIELDS, prefixes)))
    entries, entry_withdrawals, entry_diagnostics = _parse_entries(parsed)
    withdrawals.extend(entry_withdrawals)
    diagnostics.extend(entry_diagnostics)

    self_url, next_url, link_diagnostics = _feed_links(feed)
    diagnostics.extend(link_diagnostics)
    if self_url is None:
        diagnostics.append(
            Diagnostic(
                code="missing_self",
                message="the page did not declare a self link",
                column=column,
                issue=issue,
                page=page,
                revision=revision,
            )
        )

    declaration = PageDeclaration(
        column=column,
        issue=issue,
        page=page,
        revision=revision,
        signed=signed,
        signed_by=signed_by,
        self_url=self_url,
        next_url=next_url,
        replaces=replaces,
        title=_as_text(feed.get("title")),
        entries=entries,
        withdrawals=tuple(dict.fromkeys(withdrawals)),
        complete=complete,
        mode=mode,
    )
    return declaration, tuple(diagnostics)


def _revision_order(revision: PageRevision) -> tuple[int, int]:
    return revision.revision, revision.arrival


def _unique_entries(entries: Sequence[Entry]) -> list[Entry]:
    seen: set[str] = set()
    result: list[Entry] = []
    for entry in entries:
        if entry.id in seen:
            continue
        seen.add(entry.id)
        result.append(entry)
    return result


def _fold_page(revisions: Sequence[PageRevision]) -> PageState:
    ordered = sorted(revisions, key=_revision_order)
    effective: list[Entry] = []
    withdrawals: list[str] = []
    last = ordered[-1].declaration
    title: str | None = None
    signed = False
    signed_by: str | None = None
    self_url: str | None = None
    next_url: str | None = None

    for item in ordered:
        page = item.declaration
        if page.title and page.signed:
            title = page.title
        if page.signed:
            signed = True
            signed_by = page.signed_by or signed_by
        if page.signed:
            if page.self_url:
                self_url = page.self_url
            if page.next_url:
                next_url = page.next_url
        withdrawn = set(page.withdrawals)
        withdrawals.extend(page.withdrawals)
        if page.complete or (page.mode or "").lower() in {
            "replace",
            "full",
            "complete",
        }:
            effective = _unique_entries(
                entry for entry in page.entries if entry.id not in withdrawn
            )
            continue
        replaced: dict[str, Entry] = {}
        appended: list[Entry] = []
        existing_ids = {entry.id for entry in effective}
        for entry in page.entries:
            if entry.id in withdrawn:
                continue
            if entry.id in existing_ids:
                replaced[entry.id] = entry
            else:
                appended.append(entry)
        merged = [
            replaced.get(entry.id, entry)
            for entry in effective
            if entry.id not in withdrawn
        ]
        merged.extend(appended)
        effective = _unique_entries(merged)

    return PageState(
        declaration=last,
        revision=last.revision,
        entries=tuple(effective),
        withdrawals=tuple(dict.fromkeys(withdrawals)),
        title=title,
        signed=signed,
        signed_by=signed_by,
        self_url=self_url or last.self_url,
        next_url=next_url if next_url is not None else last.next_url,
    )


class ColumnHandoff:
    """Register supplier pages and read the currently published edition."""

    def __init__(self) -> None:
        self._positions: dict[tuple[str, str, int], list[PageRevision]] = {}
        self._snapshots: dict[tuple[str, str], list[Edition]] = {}
        self._compositions: dict[tuple[str, str], Edition] = {}
        self._arrivals = 0
        self._publications = 0

    @property
    def arrivals(self) -> int:
        return self._arrivals

    @property
    def publications(self) -> int:
        return self._publications

    def ingest(
        self, parsed: Any, *, advance: bool = True
    ) -> IngestResult:
        """Register one parsed page, or feed text that feedparser can parse.

        ``advance`` may be set to false to inspect an arrival without changing
        the publication history.  Registration always retains the page for
        historical reads.
        """

        parsed = _coerce_parsed(parsed)
        declaration, diagnostics = declaration_from_parsed(parsed)
        if declaration is None:
            return IngestResult(
                declaration=None,
                accepted=False,
                superseded=False,
                changed=False,
                current=None,
                diagnostics=diagnostics,
            )

        existing = self._positions.setdefault(declaration.key, [])
        duplicate = next(
            (
                item
                for item in existing
                if item.fingerprint == declaration.fingerprint
            ),
            None,
        )
        if duplicate is not None:
            superseded = duplicate.historical_only
            return IngestResult(
                declaration=declaration,
                accepted=not superseded,
                superseded=superseded,
                changed=False,
                current=self.current(declaration.column, declaration.issue),
                diagnostics=diagnostics
                + (
                    (
                        Diagnostic(
                            code="superseded_revision",
                            message=(
                                "the revision is older than a revision already "
                                "registered for this page; it is retained for "
                                "historical page reads only"
                            ),
                            column=declaration.column,
                            issue=declaration.issue,
                            page=declaration.page,
                            revision=declaration.revision,
                        ),
                    )
                    if superseded
                    else ()
                ),
            )

        arrival = self._arrivals
        if advance:
            self._arrivals += 1

        latest = self._latest_revision(declaration.key)
        superseded = (
            latest is not None and declaration.revision < latest.revision
        )

        revision = PageRevision(
            declaration=declaration,
            arrival=arrival,
            historical_only=superseded,
        )
        existing.append(revision)

        notes = list(diagnostics)
        if superseded:
            notes.append(
                Diagnostic(
                    code="superseded_revision",
                    message=(
                        "the revision is older than a revision already "
                        "registered for this page; it is retained for "
                        "historical page reads only"
                    ),
                    column=declaration.column,
                    issue=declaration.issue,
                    page=declaration.page,
                    revision=declaration.revision,
                    expected=str(latest.revision),
                )
            )

        if declaration.replaces and not superseded:
            replaced = _as_int(declaration.replaces)
            if replaced is not None and replaced != declaration.page:
                notes.append(
                    Diagnostic(
                        code="replaces_mismatch",
                        message=(
                            "the declaration names a different page as its "
                            "replacement target"
                        ),
                        column=declaration.column,
                        issue=declaration.issue,
                        page=declaration.page,
                        revision=declaration.revision,
                        expected=str(declaration.page),
                        actual=str(replaced),
                    )
                )

        edition = self._compose(declaration.column, declaration.issue)
        self._compositions[declaration.column, declaration.issue] = edition
        changed = (
            self._publish(edition) if (advance and not superseded) else False
        )
        current = self.current(declaration.column, declaration.issue)
        if current is None:
            current = edition
        return IngestResult(
            declaration=declaration,
            accepted=not superseded,
            superseded=superseded,
            changed=changed,
            current=current,
            diagnostics=tuple(notes),
        )

    def _publish(self, edition: Edition) -> bool:
        if not edition.published:
            return False
        key = edition.column, edition.issue
        snapshots = self._snapshots.setdefault(key, [])
        if snapshots and _same_snapshot(snapshots[-1], edition):
            return False
        self._publications += 1
        snapshots.append(
            dataclasses.replace(edition, sequence=self._publications)
        )
        return True

    def _latest_revision(
        self, key: tuple[str, str, int]
    ) -> PageRevision | None:
        revisions = self._positions.get(key, [])
        return max(revisions, key=_revision_order) if revisions else None

    def _resolve_page(
        self, column: str, issue: str, page: int
    ) -> tuple[PageState | None, tuple[Diagnostic, ...]]:
        revisions = [
            item
            for item in self._positions.get((column, issue, page), [])
            if not item.historical_only
        ]
        if not revisions:
            return None, ()
        latest_revision = max(item.revision for item in revisions)
        peers = [
            item
            for item in revisions
            if item.revision == latest_revision
        ]
        signed_peers = [item for item in peers if item.declaration.signed]
        if len({item.fingerprint for item in signed_peers}) > 1:
            return None, (
                Diagnostic(
                    code="conflict",
                    message=(
                        "two signed declarations carry the same revision "
                        "but different content"
                    ),
                    column=column,
                    issue=issue,
                    page=page,
                    revision=latest_revision,
                ),
            )
        applicable = [
            item for item in revisions if item.revision <= latest_revision
        ]
        if signed_peers:
            applicable = [
                item
                for item in applicable
                if item.revision < latest_revision
                or item.declaration.signed
            ]
        return _fold_page(applicable), ()

    def _compose(self, column: str, issue: str) -> Edition:
        diagnostics: list[Diagnostic] = []
        pages: dict[int, PageState] = {}
        for position in sorted(self._positions):
            candidate_column, candidate_issue, page = position
            if candidate_column != column or candidate_issue != issue:
                continue
            state, problems = self._resolve_page(column, issue, page)
            diagnostics.extend(problems)
            if state is not None:
                pages[page] = state

        page_numbers = sorted(pages)
        expected = 1
        for page in page_numbers:
            if page != expected:
                diagnostics.append(
                    Diagnostic(
                        code="missing_page",
                        message="a page is missing from the declared sequence",
                        column=column,
                        issue=issue,
                        page=expected,
                        expected=",".join(
                            str(number) for number in range(expected, page)
                        ),
                    )
                )
                break
            expected += 1

        if "conflict" not in {item.code for item in diagnostics}:
            diagnostics.extend(self._chain_diagnostics(pages, column, issue))

        signed_pages = [page for page in page_numbers if pages[page].signed]
        for page in page_numbers:
            if not pages[page].signed:
                diagnostics.append(
                    Diagnostic(
                        code="unsigned_page",
                        message=(
                            "the page is not signed by the supplier and is "
                            "withheld from the edition"
                        ),
                        column=column,
                        issue=issue,
                        page=page,
                        revision=pages[page].revision,
                    )
                )

        first = pages.get(1)
        title = first.title if first is not None and first.signed else None

        entries: list[EditionEntry] = []
        seen: set[str] = set()
        for page in signed_pages:
            state = pages[page]
            for entry in state.entries:
                if entry.id in seen:
                    diagnostics.append(
                        Diagnostic(
                            code="duplicate_entry",
                            message=(
                                "the entry id was already published by an "
                                "earlier page"
                            ),
                            column=column,
                            issue=issue,
                            page=page,
                            revision=state.revision,
                            actual=entry.id,
                        )
                    )
                    continue
                seen.add(entry.id)
                entries.append(
                    EditionEntry(
                        id=entry.id,
                        title=entry.title,
                        link=entry.link,
                        source=entry.source,
                        page=page,
                    )
                )

        sources: list[Source] = []
        for entry in entries:
            if entry.source is not None and entry.source not in sources:
                sources.append(entry.source)

        blocking = {
            "missing_page",
            "conflict",
            "chain_broken",
            "unsigned_page",
            "missing_self",
        }
        complete = not any(item.code in blocking for item in diagnostics)
        published = bool(pages) and complete
        return Edition(
            column=column,
            issue=issue,
            title=title,
            entries=tuple(entries),
            pages=tuple(signed_pages),
            sources=tuple(sources),
            complete=complete,
            published=published,
            sequence=None,
            diagnostics=tuple(diagnostics),
        )

    @staticmethod
    def _chain_diagnostics(
        pages: Mapping[int, PageState], column: str, issue: str
    ) -> list[Diagnostic]:
        diagnostics: list[Diagnostic] = []
        numbers = sorted(pages)
        pairs = [
            (current, following)
            for current, following in zip(numbers, numbers[1:])
            if following == current + 1
        ]
        for current, following in pairs:
            state = pages[current]
            following_state = pages[following]
            if not state.signed or not following_state.signed:
                continue
            expected = _normalize_url(following_state.self_url)
            actual = _normalize_url(state.next_url)
            if not state.next_url:
                diagnostics.append(
                    Diagnostic(
                        code="chain_broken",
                        message=(
                            "the page declares no next link and cannot reach "
                            "the following page"
                        ),
                        column=column,
                        issue=issue,
                        page=current,
                        revision=state.revision,
                        expected=expected,
                    )
                )
            elif actual != expected:
                diagnostics.append(
                    Diagnostic(
                        code="chain_broken",
                        message=(
                            "the page's next link does not match the "
                            "following page's self link"
                        ),
                        column=column,
                        issue=issue,
                        page=current,
                        revision=state.revision,
                        expected=expected,
                        actual=state.next_url,
                    )
                )
        numbers_in_order = sorted(pages)
        if numbers_in_order and numbers_in_order[0] != 1:
            return diagnostics
        contiguous: list[int] = []
        for page in numbers_in_order:
            if contiguous and page != contiguous[-1] + 1:
                break
            contiguous.append(page)
        numbers_in_order = contiguous
        last = numbers_in_order[-1] if numbers_in_order else None
        if last is not None:
            state = pages[last]
            if state.next_url:
                expected = _normalize_url(state.next_url)
                arrived = any(
                    _normalize_url(candidate.self_url) == expected
                    for candidate in pages.values()
                )
                if not arrived:
                    diagnostics.append(
                        Diagnostic(
                            code="missing_page",
                            message=(
                                "the page declares a next link but the "
                                "following page has not arrived"
                            ),
                            column=column,
                            issue=issue,
                            page=last + 1,
                            revision=state.revision,
                            expected=expected,
                        )
                    )
        return diagnostics

    def current(self, column: str, issue: str) -> Edition | None:
        """Return the most recently published edition of this column issue."""

        snapshots = self._snapshots.get((column, issue), [])
        return snapshots[-1] if snapshots else None

    def read(
        self,
        column: str,
        issue: str,
        *,
        sequence: int | None = None,
    ) -> Edition:
        """Read the published edition now, or as it stood at a sequence.

        When the incoming chain is incomplete or conflicted, the most recently
        published edition is returned unchanged and the current composition's
        missing-page or conflict diagnostics are attached.  If nothing has
        ever been published, the unpublished composition is returned with
        ``published`` false.
        """

        snapshots = self._snapshots.get((column, issue), [])
        composition = self._compositions.get(
            (column, issue), self._compose(column, issue)
        )
        if sequence is None:
            if not snapshots:
                return dataclasses.replace(
                    composition, published=False, sequence=None
                )
            latest = snapshots[-1]
            current_problems = tuple(
                item
                for item in composition.diagnostics
                if item.code in {"missing_page", "conflict", "chain_broken"}
            )
            stable = tuple(
                item
                for item in latest.diagnostics
                if item.code not in {"missing_page", "conflict", "chain_broken"}
            )
            return dataclasses.replace(
                latest,
                diagnostics=stable + current_problems,
                historical=False,
            )
        candidates = [item for item in snapshots if item.sequence <= sequence]
        if not candidates:
            return Edition(
                column=column,
                issue=issue,
                title=None,
                entries=(),
                pages=(),
                sources=(),
                complete=False,
                published=False,
                sequence=sequence,
                diagnostics=(
                    Diagnostic(
                        code="unknown_sequence",
                        message=(
                            "no publication was recorded at or before this "
                            "sequence"
                        ),
                        column=column,
                        issue=issue,
                    ),
                ),
                historical=True,
            )
        latest = candidates[-1]
        newest = snapshots[-1].sequence if snapshots else None
        return dataclasses.replace(
            latest,
            historical=latest.sequence != newest,
        )

    def compose(self, column: str, issue: str) -> Edition:
        """Inspect the current composition even if it is not publishable."""

        if (column, issue) in self._compositions:
            return self._compositions[column, issue]
        return self._compose(column, issue)

    def history(self, column: str, issue: str) -> list[Edition]:
        """Return every published state of an edition, oldest first."""

        return list(self._snapshots.get((column, issue), []))

    def page_revisions(
        self, column: str, issue: str, page: int
    ) -> list[PageRevision]:
        return list(self._positions.get((column, issue, page), []))

    def read_page(
        self,
        column: str,
        issue: str,
        page: int,
        *,
        revision: int | None = None,
    ) -> PageState | None:
        """Read a page state, optionally as it stood at an old revision."""

        revisions = self._positions.get((column, issue, page), [])
        if revision is not None:
            revisions = [
                item for item in revisions if item.revision <= revision
            ]
        if not revisions:
            return None
        return _fold_page(revisions)


def _same_snapshot(left: Edition, right: Edition) -> bool:
    return (
        left.column,
        left.issue,
        left.title,
        left.entries,
        left.pages,
        left.sources,
        left.complete,
        left.published,
        left.diagnostics,
    ) == (
        right.column,
        right.issue,
        right.title,
        right.entries,
        right.pages,
        right.sources,
        right.complete,
        right.published,
        right.diagnostics,
    )
