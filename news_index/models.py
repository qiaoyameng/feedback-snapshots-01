from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Iterable, Mapping


DateLike = dt.date | dt.datetime | str


def as_date(value: DateLike | tuple | None) -> dt.date:
    """Coerce a date-like value to a ``datetime.date``.

    Dates are intentionally the only granularity used by the index.  A
    timestamp is truncated to its date; strings may be ISO-8601 dates or
    datetimes.  A feedparser-style ``time.struct_time`` tuple is accepted too.
    """
    if value is None:
        raise ValueError("a date is required")
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, tuple):
        return dt.date(*value[:3])
    text = str(value)
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date()


def clean_vocabulary(value: str | None) -> str | None:
    """Keep the exact vocabulary identifier, but treat empty as unscoped."""
    if value is None:
        return None
    value = str(value)
    return value if value.strip() else None


def key_sort_value(key: "PrimaryKey") -> tuple[bool, str, str]:
    """Order keys deterministically even when some vocabularies are missing."""

    return (key.vocabulary is not None, key.vocabulary or "", key.term)


@dataclass(frozen=True)
class PrimaryKey:
    """The key used to group stories.

    ``vocabulary`` is the source tag's actual ``scheme`` (its vocabulary
    attribute), not a display label.  ``term`` is the term after aliases have
    been applied.  A missing vocabulary is its own scope and never matches a
    named vocabulary.
    """

    vocabulary: str | None
    term: str

    @property
    def vocabulary_label(self) -> str:
        return self.vocabulary if self.vocabulary is not None else "<unscoped>"

    def render(self) -> str:
        return f"{self.vocabulary_label} | {self.term}"

    def __str__(self) -> str:
        return self.render()


@dataclass(frozen=True)
class TagAssertion:
    """A tag as it was actually read from one source revision.

    Every attribute that identifies the tag at read time is kept immutable:
    the story identity, the actual vocabulary attribute, the source term and
    display label, the route/source that supplied it, the read revision, and
    the observation date.
    """

    assertion_id: str
    story_id: str
    vocabulary: str | None
    term: str
    label: str | None
    source: str
    revision: str
    observed_at: dt.date
    ordinal: int

    def to_dict(self) -> dict:
        return {
            "assertion_id": self.assertion_id,
            "story_id": self.story_id,
            "vocabulary": self.vocabulary,
            "term": self.term,
            "label": self.label,
            "source": self.source,
            "revision": self.revision,
            "observed_at": self.observed_at.isoformat(),
            "ordinal": self.ordinal,
        }


@dataclass(frozen=True)
class StoryRevision:
    """One immutable read of one story from one source route."""

    story_id: str
    source: str
    revision: str
    observed_at: dt.date
    published: dt.date
    title: str | None
    tags: tuple[TagAssertion, ...]
    sequence: int

    @property
    def sort_key(self) -> tuple[dt.date, int]:
        return (self.observed_at, self.sequence)

    def to_dict(self) -> dict:
        return {
            "story_id": self.story_id,
            "source": self.source,
            "revision": self.revision,
            "observed_at": self.observed_at.isoformat(),
            "published": self.published.isoformat(),
            "title": self.title,
            "tags": [tag.to_dict() for tag in self.tags],
            "sequence": self.sequence,
        }


@dataclass(frozen=True)
class Alias:
    """A term alias that is valid only inside one exact vocabulary.

    ``valid_from``/``valid_to`` describe when the alias applies to source
    observations, using a half-open interval.  ``recorded_at`` is when the
    mapping became known to the index; a mapping recorded later can therefore
    retroactively change earlier reports.
    """

    alias_id: str
    vocabulary: str | None
    source_term: str
    canonical_term: str
    valid_from: dt.date
    valid_to: dt.date | None
    recorded_at: dt.date

    def covers(self, day: dt.date) -> bool:
        if day < self.valid_from:
            return False
        if self.valid_to is not None and day >= self.valid_to:
            return False
        return True

    def known_at(self, as_of: dt.date | None) -> bool:
        return as_of is None or self.recorded_at <= as_of

    def to_dict(self) -> dict:
        return {
            "alias_id": self.alias_id,
            "vocabulary": self.vocabulary,
            "source_term": self.source_term,
            "canonical_term": self.canonical_term,
            "valid_from": self.valid_from.isoformat(),
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "recorded_at": self.recorded_at.isoformat(),
        }


@dataclass(frozen=True)
class AliasLink:
    alias: Alias
    from_term: str
    to_term: str

    def to_dict(self) -> dict:
        return {
            "alias_id": self.alias.alias_id,
            "vocabulary": self.alias.vocabulary,
            "from_term": self.from_term,
            "to_term": self.to_term,
            "valid_from": self.alias.valid_from.isoformat(),
            "valid_to": self.alias.valid_to.isoformat()
            if self.alias.valid_to
            else None,
            "recorded_at": self.alias.recorded_at.isoformat(),
        }


@dataclass(frozen=True)
class KeyCount:
    key: PrimaryKey
    count: int
    story_ids: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "primary_key": self.key.render(),
            "vocabulary": self.key.vocabulary,
            "term": self.key.term,
            "count": self.count,
            "story_ids": list(self.story_ids),
        }


@dataclass(frozen=True)
class DailyRow:
    day: dt.date
    keys: tuple[KeyCount, ...]
    relation_count: int
    raw_tag_count: int
    story_ids: tuple[str, ...]
    duplicate_tags_ignored: int

    def key_count(self, key: PrimaryKey) -> int:
        for item in self.keys:
            if item.key == key:
                return item.count
        return 0

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "keys": [item.to_dict() for item in self.keys],
            "relation_count": self.relation_count,
            "raw_tag_count": self.raw_tag_count,
            "story_ids": list(self.story_ids),
            "duplicate_tags_ignored": self.duplicate_tags_ignored,
        }


@dataclass(frozen=True)
class DailyReport:
    as_of: dt.date
    by: str
    rows: tuple[DailyRow, ...]
    aliases_used: tuple[Alias, ...] = ()

    def row(self, day: dt.date) -> DailyRow:
        for item in self.rows:
            if item.day == day:
                return item
        return DailyRow(day, (), 0, 0, (), 0)

    def to_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "by": self.by,
            "rows": [row.to_dict() for row in self.rows],
            "aliases_used": [alias.to_dict() for alias in self.aliases_used],
        }


@dataclass(frozen=True)
class KeyDelta:
    key: PrimaryKey
    before_count: int
    after_count: int
    added_story_ids: tuple[str, ...]
    removed_story_ids: tuple[str, ...]

    @property
    def delta(self) -> int:
        return self.after_count - self.before_count

    def to_dict(self) -> dict:
        return {
            "primary_key": self.key.render(),
            "vocabulary": self.key.vocabulary,
            "term": self.key.term,
            "before_count": self.before_count,
            "after_count": self.after_count,
            "delta": self.delta,
            "added_story_ids": list(self.added_story_ids),
            "removed_story_ids": list(self.removed_story_ids),
        }


@dataclass(frozen=True)
class DayDelta:
    day: dt.date
    keys: tuple[KeyDelta, ...]

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat(),
            "keys": [item.to_dict() for item in self.keys],
        }


@dataclass(frozen=True)
class RecalculationPlan:
    previous_as_of: dt.date
    as_of: dt.date
    days: tuple[dt.date, ...]
    changes: tuple[DayDelta, ...]

    def to_dict(self) -> dict:
        return {
            "previous_as_of": self.previous_as_of.isoformat(),
            "as_of": self.as_of.isoformat(),
            "days": [day.isoformat() for day in self.days],
            "changes": [change.to_dict() for change in self.changes],
        }


@dataclass(frozen=True)
class TraceRow:
    assertion: TagAssertion
    primary_key: PrimaryKey
    alias_chain: tuple[AliasLink, ...]

    def to_dict(self) -> dict:
        return {
            **self.assertion.to_dict(),
            "primary_key": self.primary_key.render(),
            "resolved_term": self.primary_key.term,
            "alias_chain": [link.to_dict() for link in self.alias_chain],
        }


def tag_from_mapping(
    tag: Mapping | object,
    *,
    story_id: str,
    source: str,
    revision: str,
    observed_at: dt.date,
    ordinal: int,
) -> TagAssertion | None:
    """Convert a feedparser tag (or a plain mapping/string) without losing data.

    A string is an unscoped tag.  A mapping may use feedparser's
    ``term``/``scheme``/``label`` keys.  Missing keys stay ``None`` rather than
    being inferred from a display label.
    """
    import hashlib

    if isinstance(tag, str):
        term: str | None = tag
        vocabulary: str | None = None
        label: str | None = None
    else:
        getter = getattr(tag, "get", None)
        if getter is None:
            raise TypeError(f"unsupported tag object: {type(tag)!r}")
        term = getter("term")
        vocabulary = getter("scheme")
        label = getter("label")

    if term is None:
        return None
    if not isinstance(term, str):
        term = str(term)
    if not term.strip():
        return None
    term = term.strip()
    vocabulary = clean_vocabulary(vocabulary)
    label = None if label is None else str(label)

    material = "\x1f".join(
        (
            story_id,
            source,
            revision,
            str(ordinal),
            vocabulary or "",
            term,
            label or "",
            observed_at.isoformat(),
        )
    )
    assertion_id = hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
    return TagAssertion(
        assertion_id=assertion_id,
        story_id=story_id,
        vocabulary=vocabulary,
        term=term,
        label=label,
        source=source,
        revision=revision,
        observed_at=observed_at,
        ordinal=ordinal,
    )


def unique_story_ids(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(values)))
