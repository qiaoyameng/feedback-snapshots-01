"""Archive-site collection tracker built on html5lib parsing.

An archive site may glue the tables of contents (目录) of several
volumes (册) into a single HTML page.  This module parses such pages
with html5lib, follows continuation links, and records per-volume
coverage.

Behaviour notes:

* Table rows are read as TOC entries.  A stray footnote (脚注) link
  that html5lib foster-parents out of the table is still recorded,
  flagged as out-of-table, and keeps a traceable tree position.
* Bodies (正文) are fetched at most once per absolute URL per round;
  several volumes may share a single fetch of the same body, and
  re-enqueueing the same body within a round still costs one request.
* Relative links are resolved against the TOC's own base URL, so the
  same relative address published from a different root directory is
  tracked and fetched independently; a receipt (回执) for one URL never
  counts as coverage for another.
* Coverage is recorded per volume and queryable separately.
"""

from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urljoin

import html5lib

__all__ = [
    "ArchiveCollector",
    "Confirmation",
    "DictFetcher",
    "FetchError",
    "PendingRecord",
    "Receipt",
    "RoundReport",
    "Toc",
    "TocEntry",
    "VolumeToc",
    "parse_body",
    "parse_toc",
]


class FetchError(Exception):
    """Raised when a body (正文) cannot be retrieved."""


class DictFetcher:
    """Fetcher backed by a {url: html} mapping; records every request."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.requests = []

    def fetch(self, url):
        self.requests.append(url)
        try:
            return self.pages[url]
        except KeyError:
            raise FetchError(url) from None


@dataclass(frozen=True)
class TocEntry:
    """One continuation pointer found in a TOC page."""

    volume: str
    label: str
    href: str
    url: str
    expected_page: int
    in_table: bool
    position: str


@dataclass(frozen=True)
class Toc:
    """A parsed TOC page."""

    base_url: str
    entries: tuple
    current_pages: dict


@dataclass(frozen=True)
class Receipt:
    """What a fetched body (正文) actually publishes."""

    url: str
    ok: bool
    published: frozenset  # of (volume, page)


@dataclass(frozen=True)
class Confirmation:
    """Record that a volume's expected page was confirmed in a body."""

    volume: str
    page: int
    url: str
    position: str
    in_table: bool
    round_no: int


@dataclass(frozen=True)
class PendingRecord:
    """Record that a volume's continuation is still not obtained."""

    volume: str
    expected_page: int
    url: str
    position: str
    in_table: bool
    reason: str
    round_no: int


@dataclass(frozen=True)
class RoundReport:
    round_no: int
    base_url: str
    requested: tuple
    confirmed: tuple
    pending: tuple


@dataclass(frozen=True)
class VolumeToc:
    """A submittable, unambiguous single-volume TOC."""

    volume: str
    entries: tuple
    coverage: tuple


def _text(el):
    return "".join(el.itertext()).strip()


def _walk(el, path, in_table, visit):
    visit(el, path, in_table)
    counts = defaultdict(int)
    for child in el:
        counts[child.tag] += 1
        segment = "%s[%d]" % (child.tag, counts[child.tag])
        _walk(child, path + (segment,), in_table or child.tag == "table", visit)


def _position(path):
    return "/" + "/".join(path)


def _resolve_volume(el, known_volumes):
    volume = el.get("data-volume")
    if volume:
        return volume
    text = _text(el)
    for name in known_volumes:
        if name and name in text:
            return name
    return None


def parse_toc(html, base_url):
    """Parse a (possibly multi-volume) TOC page.

    Returns a :class:`Toc`.  Links inside table rows become row entries;
    links that html5lib foster-parented out of the table (footnotes)
    become out-of-table entries whose ``position`` still pinpoints where
    they landed in the parsed tree.
    """
    doc = html5lib.parse(html, namespaceHTMLElements=False)

    items = []

    def visit(el, path, in_table):
        items.append((el, path, in_table))

    _walk(doc, ("%s[1]" % doc.tag,), False, visit)

    current_pages = {}
    row_records = []
    footnote_records = []

    for el, path, in_table in items:
        if el.tag == "tr" and in_table:
            cells = [c for c in el if c.tag in ("td", "th")]
            if not cells:
                continue
            volume = _text(cells[0])
            current = None
            if len(cells) > 1:
                try:
                    current = int(_text(cells[1]))
                except ValueError:
                    current = None
            if volume and current is not None:
                current_pages[volume] = max(current, current_pages.get(volume, 0))
            for a_el, a_path, _ in items:
                if (
                    a_el.tag == "a"
                    and a_el.get("href")
                    and len(a_path) > len(path)
                    and a_path[: len(path)] == path
                ):
                    row_records.append(
                        (volume, current, a_el.get("href"), _text(a_el), _position(a_path))
                    )
        elif el.tag == "a" and not in_table and el.get("href"):
            footnote_records.append((el, _position(path)))

    entries = []
    for volume, current, href, label, position in row_records:
        if not volume:
            continue
        expected = (current if current is not None else current_pages.get(volume, 0)) + 1
        entries.append(
            TocEntry(
                volume=volume,
                label=label,
                href=href,
                url=urljoin(base_url, href),
                expected_page=expected,
                in_table=True,
                position=position,
            )
        )
    for el, position in footnote_records:
        volume = _resolve_volume(el, current_pages)
        entries.append(
            TocEntry(
                volume=volume,
                label=_text(el),
                href=el.get("href"),
                url=urljoin(base_url, el.get("href")),
                expected_page=current_pages.get(volume, 0) + 1,
                in_table=False,
                position=position,
            )
        )

    return Toc(base_url=base_url, entries=tuple(entries), current_pages=dict(current_pages))


def parse_body(html):
    """Return the set of ``(volume, page)`` pairs a body publishes."""
    doc = html5lib.parse(html, namespaceHTMLElements=False)
    published = set()

    def visit(el, path, in_table):
        volume, page = el.get("data-volume"), el.get("data-page")
        if volume and page:
            try:
                published.add((volume, int(page)))
            except ValueError:
                pass

    _walk(doc, ("%s[1]" % doc.tag,), False, visit)
    return published


class ArchiveCollector:
    """Tracks per-volume coverage across collection rounds."""

    def __init__(self, fetcher):
        self.fetcher = fetcher
        self.receipts = {}
        self.rounds = []
        self._coverage = defaultdict(set)
        self._confirmations = []
        self._pending = []
        self._toc_entries = defaultdict(list)
        self._fetch_counts = defaultdict(int)
        self._round_no = 0

    def _fetch_body(self, url):
        receipt = self.receipts.get(url)
        if receipt is None or not receipt.ok:
            self._fetch_counts[url] += 1
            fetch = getattr(self.fetcher, "fetch", self.fetcher)
            try:
                receipt = Receipt(url, True, frozenset(parse_body(fetch(url))))
            except FetchError:
                receipt = Receipt(url, False, frozenset())
            if receipt.ok:
                self.receipts[url] = receipt
        return receipt

    def collect(self, html, base_url):
        """Run one collection round for a TOC page.

        Every distinct absolute URL enqueued during the round is fetched
        at most once, however many volumes or rows point at it.
        """
        self._round_no += 1
        toc = parse_toc(html, base_url)
        for volume, current in toc.current_pages.items():
            self._coverage[volume].update(range(1, current + 1))
        for entry in toc.entries:
            if entry.volume is not None and entry not in self._toc_entries[entry.volume]:
                self._toc_entries[entry.volume].append(entry)

        queue = {}
        for entry in toc.entries:
            if entry.volume is not None:
                queue.setdefault(entry.url, []).append(entry)

        requested, confirmed, pending = [], [], []
        for url, entries in queue.items():
            known = url in self.receipts
            receipt = self._fetch_body(url)
            if not known:
                requested.append(url)
            for entry in entries:
                if receipt.ok and (entry.volume, entry.expected_page) in receipt.published:
                    self._coverage[entry.volume].add(entry.expected_page)
                    record = Confirmation(
                        volume=entry.volume,
                        page=entry.expected_page,
                        url=url,
                        position=entry.position,
                        in_table=entry.in_table,
                        round_no=self._round_no,
                    )
                    self._confirmations.append(record)
                    confirmed.append(record)
                else:
                    record = PendingRecord(
                        volume=entry.volume,
                        expected_page=entry.expected_page,
                        url=url,
                        position=entry.position,
                        in_table=entry.in_table,
                        reason="fetch-failed" if not receipt.ok else "not-published",
                        round_no=self._round_no,
                    )
                    self._pending.append(record)
                    pending.append(record)

        report = RoundReport(
            round_no=self._round_no,
            base_url=base_url,
            requested=tuple(requested),
            confirmed=tuple(confirmed),
            pending=tuple(pending),
        )
        self.rounds.append(report)
        return report

    def coverage(self, volume):
        """Confirmed pages of one volume, independently of all others."""
        return sorted(self._coverage.get(volume, ()))

    def is_covered(self, volume, page):
        return page in self._coverage.get(volume, ())

    def confirmations(self, volume=None):
        if volume is None:
            return list(self._confirmations)
        return [c for c in self._confirmations if c.volume == volume]

    def pending(self, volume=None):
        if volume is None:
            return list(self._pending)
        return [p for p in self._pending if p.volume == volume]

    def receipt(self, url):
        return self.receipts.get(url)

    def fetch_count(self, url=None):
        if url is None:
            return sum(self._fetch_counts.values())
        return self._fetch_counts.get(url, 0)

    def submittable(self, volume):
        """A volume's TOC is submittable when every entry is an
        unambiguous table row (no foster-parented footnote pointers)."""
        entries = self._toc_entries.get(volume)
        return bool(entries) and all(e.in_table for e in entries)

    def submit_toc(self, volume):
        if not self.submittable(volume):
            raise ValueError("volume %r has no unambiguous single-volume TOC" % (volume,))
        return VolumeToc(
            volume=volume,
            entries=tuple(self._toc_entries[volume]),
            coverage=tuple(self.coverage(volume)),
        )
