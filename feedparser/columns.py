"""Column (category) associations built on feedparser's parsed output.

feedparser exposes categories at several levels: a feed carries categories in
``feed.tags``, each entry carries its own in ``entry.tags``, and an Atom entry
may carry ``source.tags``.  This helper keeps that level and namespace
provenance intact and separates two kinds of filing:

``explicit``
    The entry declared its own category.  Atom entries and their ``<source>``
    both surface this way.

``default``
    The entry had no category of its own and inherited the feed's category.

The catalog never invents a category feedparser did not report, and a change to
the feed's default category never moves an explicitly filed record: the
recompute list contains only records that rely on the default filing.
"""

from __future__ import annotations

import typing

from .api import parse

__all__ = (
    "Association",
    "Catalog",
    "build_catalog",
    "parse_and_catalog",
)

#: A category key is ``(scheme, term)``, both taken straight from feedparser.
#: Comparing two keys therefore compares their namespace provenance too.
CategoryKey = tuple[typing.Optional[str], typing.Optional[str]]

# Provenance levels.
FEED = "feed"
ENTRY = "entry"
SOURCE = "source"

# Association kinds.
EXPLICIT = "explicit"
DEFAULT = "default"


def _key(tag: typing.Mapping[str, typing.Any]) -> CategoryKey:
    return (tag.get("scheme"), tag.get("term"))


def _keys(container: typing.Mapping[str, typing.Any] | None) -> tuple[CategoryKey, ...]:
    if not container:
        return ()
    return tuple(dict.fromkeys(_key(tag) for tag in container.get("tags") or []))


def _record_id(entry: typing.Mapping[str, typing.Any], position: int) -> str:
    return entry.get("id") or "position:%d" % position


class Association(typing.NamedTuple):
    """One column association with the provenance feedparser reported."""

    record: str
    column: CategoryKey
    level: str
    kind: str
    revision: int

    @property
    def provenance(self) -> tuple[str, str]:
        return (self.level, self.kind)


class Catalog:
    """A revision-aware registry of column associations."""

    def __init__(self) -> None:
        self._revision = 0
        # record -> entry-level explicit columns (sticky across revisions)
        self._entry_explicit: dict[str, tuple[CategoryKey, ...]] = {}
        # record -> source-level explicit columns (sticky across revisions)
        self._source_explicit: dict[str, tuple[CategoryKey, ...]] = {}
        # record -> default columns inherited from the feed's categories
        self._defaults: dict[str, tuple[CategoryKey, ...]] = {}
        self._snapshots: list[list[Association]] = []
        self._recompute: list[tuple[str, int]] = []

    # -- ingestion ---------------------------------------------------------

    def ingest(self, parsed: typing.Mapping[str, typing.Any]) -> int:
        """Record one parsed feed as a revision and return its number."""

        self._revision += 1
        revision = self._revision
        feed_defaults = _keys(parsed.get("feed"))

        seen_entries: dict[str, set[CategoryKey]] = {}
        seen_sources: dict[str, set[CategoryKey]] = {}
        bare_records: set[str] = set()

        for position, entry in enumerate(parsed.get("entries") or []):
            record = _record_id(entry, position)

            entry_tags = _keys(entry)
            if entry_tags:
                seen_entries.setdefault(record, set()).update(entry_tags)
            else:
                bare_records.add(record)

            source_tags = _keys(entry.get("source"))
            if source_tags:
                seen_sources.setdefault(record, set()).update(source_tags)

        # Explicit filings are sticky: if a revision does not restate them the
        # earlier filing stands, so a default-map change cannot move a record
        # that was filed explicitly.  A restated filing replaces the old one.
        for record, columns in seen_entries.items():
            self._entry_explicit[record] = tuple(sorted(columns, key=_sort_key))
        for record, columns in seen_sources.items():
            self._source_explicit[record] = tuple(sorted(columns, key=_sort_key))

        # A record inherits the feed's default only when it appears without an
        # entry-level category of its own.  The inherited default is sticky
        # too, so a later revision that omits the record does not silently
        # change it.
        for record in bare_records:
            self._defaults[record] = feed_defaults

        self._snapshots.append(self._build_snapshot(revision))

        previous = self._snapshots[-2] if len(self._snapshots) > 1 else []
        previous_defaults = {
            a.record: a.column for a in previous if a.kind == DEFAULT
        }
        current_defaults = {
            a.record: a.column
            for a in self._snapshots[-1]
            if a.kind == DEFAULT
        }
        # Only records that rely on a default filing are recomputed.  A record
        # that also has an explicit entry filing keeps its explicit association
        # and is therefore excluded.
        self._recompute = sorted(
            (
                (record, revision)
                for record, column in current_defaults.items()
                if previous_defaults.get(record) != column
                and record not in self._entry_explicit
            ),
            key=lambda item: item[0],
        )

        return revision

    def _build_snapshot(self, revision: int) -> list[Association]:
        associations: list[Association] = []
        records = set(self._defaults) | set(self._entry_explicit) | set(
            self._source_explicit
        )
        for record in sorted(records):
            for column in self._entry_explicit.get(record, ()):
                associations.append(
                    Association(record, column, ENTRY, EXPLICIT, revision)
                )
            for column in self._source_explicit.get(record, ()):
                if column in self._entry_explicit.get(record, ()):
                    # The entry restates its source category; keep the
                    # entry-level association as the explicit record and
                    # avoid a duplicate row with different provenance.
                    continue
                associations.append(
                    Association(record, column, SOURCE, EXPLICIT, revision)
                )
            for column in self._defaults.get(record, ()):
                associations.append(
                    Association(record, column, FEED, DEFAULT, revision)
                )
        return associations

    # -- queries -----------------------------------------------------------

    def associations(
        self,
        record: str | None = None,
        *,
        level: str | None = None,
        kind: str | None = None,
        revision: int | None = None,
    ) -> list[Association]:
        """Return associations in a revision (the current one by default)."""

        revision = self._revision if revision is None else revision
        return [
            association
            for association in self._items(revision)
            if (record is None or association.record == record)
            and (level is None or association.level == level)
            and (kind is None or association.kind == kind)
        ]

    def recompute(self) -> list[tuple[str, int]]:
        """Records whose default filing changed in the latest revision."""

        return list(self._recompute)

    def counts(
        self, revision: int | None = None
    ) -> dict[CategoryKey, dict[str, int]]:
        """Per-column explicit/default counts for a revision.

        Earlier revisions stay queryable so a published column can be
        re-checked after later feed revisions.
        """

        revision = self._revision if revision is None else revision
        result: dict[CategoryKey, dict[str, int]] = {}
        for association in self._items(revision):
            counts = result.setdefault(association.column, {EXPLICIT: 0, DEFAULT: 0})
            counts[association.kind] += 1
        return result

    def history(
        self, column: CategoryKey | None = None
    ) -> list[tuple[int, dict[str, int] | None]]:
        """One ``(revision, counts)`` pair per revision for ``column``."""

        return [
            (revision, self.counts(revision).get(column) if column else None)
            for revision in range(1, self._revision + 1)
        ]

    def current_count(self) -> int:
        """Total associations in the current revision."""

        return len(self._items(self._revision))

    # -- internals ---------------------------------------------------------

    def _items(self, revision: int) -> list[Association]:
        if revision < 1 or revision > self._revision:
            raise ValueError("unknown revision %r" % (revision,))
        if revision == self._revision:
            return self._snapshots[-1]
        return self._snapshots[revision - 1]


def _sort_key(column: CategoryKey) -> tuple[str, str]:
    return (column[0] or "", column[1] or "")


def build_catalog(
    sources: typing.Iterable[typing.Any], **kwargs: typing.Any
) -> tuple[Catalog, list[typing.Mapping[str, typing.Any]]]:
    """Parse ``sources`` in order and ingest each as one revision."""

    catalog = Catalog()
    parsed_feeds = []
    for source in sources:
        parsed = parse(source, **kwargs)
        catalog.ingest(parsed)
        parsed_feeds.append(parsed)
    return catalog, parsed_feeds


def parse_and_catalog(
    source: typing.Any, **kwargs: typing.Any
) -> tuple[Catalog, typing.Mapping[str, typing.Any]]:
    """Parse one ``source`` and build a single-revision catalog."""

    parsed = parse(source, **kwargs)
    catalog = Catalog()
    catalog.ingest(parsed)
    return catalog, parsed
