from __future__ import annotations

import datetime as dt
import hashlib
from collections import defaultdict

from .models import (
    Alias,
    AliasLink,
    DailyReport,
    DailyRow,
    DateLike,
    DayDelta,
    KeyCount,
    KeyDelta,
    PrimaryKey,
    RecalculationPlan,
    StoryRevision,
    TagAssertion,
    TraceRow,
    as_date,
    clean_vocabulary,
    key_sort_value,
    tag_from_mapping,
    unique_story_ids,
)

_REVISION_SEPARATOR = "\x1f"


class AliasConflictError(ValueError):
    """Two aliases are active for the same vocabulary and term on one day."""


class NewsIndex:
    """A revision-aware index of story tags.

    Source assertions are immutable.  Reports resolve each assertion through
    aliases scoped to the assertion's exact vocabulary and evaluate aliases
    against the assertion's read date.  A report's ``as_of`` controls which
    revisions and aliases were known at that time.
    """

    def __init__(self, *, alias_chain_limit: int = 16):
        self.revisions: dict[tuple[str, str, str], StoryRevision] = {}
        self.aliases: dict[str, Alias] = {}
        self.story_published: dict[str, dt.date] = {}
        self.story_title: dict[str, str | None] = {}
        self._sequence = 0
        self._alias_chain_limit = alias_chain_limit

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------
    def add_revision(
        self,
        *,
        story_id: str,
        source: str,
        revision: str,
        observed_at: DateLike,
        published: DateLike | None,
        tags,
        title: str | None = None,
    ) -> StoryRevision:
        """Record one complete read of a story from one source.

        ``tags`` may be feedparser tag mappings, strings, or any mix.  The
        complete tag list is stored; a later revision of the same story and
        source supersedes this one for live counts, while the old revision is
        retained for audit and historical reports.
        """

        story_id = str(story_id)
        if not story_id.strip():
            raise ValueError("story_id is required")
        source = str(source)
        revision = str(revision)

        observed = as_date(observed_at)
        previous_day = self.story_published.get(story_id)
        if published is None:
            published_date = previous_day or observed
        else:
            published_date = as_date(published)
            if previous_day is not None and previous_day != published_date:
                raise ValueError(
                    "story publication date changed "
                    f"from {previous_day.isoformat()} to "
                    f"{published_date.isoformat()}: {story_id}"
                )

        key = (story_id, source, revision)
        if key in self.revisions:
            existing = self.revisions[key]
            if existing.tags != self._coerce_tags(
                tags, story_id, source, revision, observed
            ):
                raise ValueError(
                    "revision already exists with different tags: "
                    f"{story_id}/{source}/{revision}"
                )
            return existing

        self._sequence += 1
        revision_obj = StoryRevision(
            story_id=story_id,
            source=source,
            revision=revision,
            observed_at=observed,
            published=published_date,
            title=title,
            tags=self._coerce_tags(tags, story_id, source, revision, observed),
            sequence=self._sequence,
        )
        self.revisions[key] = revision_obj

        # Publication date is story-level: every route and every revision must
        # agree, otherwise a story would move between report days silently.
        self.story_published[story_id] = published_date
        if title is not None:
            self.story_title[story_id] = title

        return revision_obj

    def _coerce_tags(
        self,
        tags,
        story_id: str,
        source: str,
        revision: str,
        observed: dt.date,
    ) -> tuple[TagAssertion, ...]:
        if tags is None:
            tags = ()
        elif isinstance(tags, (str, bytes)) or (
            hasattr(tags, "get") and not isinstance(tags, (list, tuple))
        ):
            # A single feedparser tag mapping, not a sequence of tags.
            tags = (tags,)
        elif not hasattr(tags, "__iter__"):
            tags = (tags,)
        result = []
        for ordinal, tag in enumerate(tags):
            assertion = tag_from_mapping(
                tag,
                story_id=story_id,
                source=source,
                revision=revision,
                observed_at=observed,
                ordinal=ordinal,
            )
            if assertion is not None:
                result.append(assertion)
        return tuple(result)

    def replace_revision(
        self,
        *,
        story_id: str,
        source: str,
        revision: str,
        observed_at: DateLike,
        tags,
        published: DateLike | None = None,
        title: str | None = None,
    ) -> StoryRevision:
        """Add a new revision, reusing the story's existing publication date."""

        if published is None:
            published = self.published_for(story_id)
        return self.add_revision(
            story_id=story_id,
            source=source,
            revision=revision,
            observed_at=observed_at,
            published=published,
            tags=tags,
            title=title,
        )

    def retract_tag(
        self,
        *,
        story_id: str,
        source: str,
        term: str,
        vocabulary: str | None = None,
        observed_at: DateLike,
        revision: str | None = None,
    ) -> StoryRevision:
        """Write a new revision that omits one tag from the live revision.

        The retracted assertion remains stored in the old revision.  Only the
        new live revision contributes to reports dated on/after its read date.
        """

        live = self.live_revision(story_id, source)
        if live is None:
            raise KeyError(f"no revision for {story_id}/{source}")

        vocabulary = clean_vocabulary(vocabulary)
        matches = [
            tag
            for tag in live.tags
            if tag.term == term and tag.vocabulary == vocabulary
        ]
        if not matches:
            raise KeyError(
                f"tag not present on {story_id}/{source}: "
                f"{vocabulary or '<unscoped>'}|{term}"
            )

        remaining = [
            {
                "term": tag.term,
                "scheme": tag.vocabulary,
                "label": tag.label,
            }
            for tag in live.tags
            if not (tag.term == term and tag.vocabulary == vocabulary)
        ]
        observed = as_date(observed_at)
        revision = revision or f"retract-{observed.isoformat()}-{len(matches)}"
        return self.add_revision(
            story_id=story_id,
            source=source,
            revision=revision,
            observed_at=observed,
            published=self.published_for(story_id),
            tags=remaining,
            title=self.story_title.get(story_id),
        )

    def ingest_entry(
        self,
        entry,
        *,
        source: str,
        revision: str,
        observed_at: DateLike,
        published: DateLike | None = None,
        story_id: str | None = None,
    ) -> StoryRevision:
        """Ingest one feedparser entry, using its stable id/link identity."""

        if story_id is None:
            story_id = (
                entry.get("id")
                or entry.get("guid")
                or entry.get("link")
                or entry.get("title")
            )
            if story_id is None:
                raise ValueError("entry has no stable identity")
            story_id = str(story_id)

        if published is None:
            published = _entry_day(entry)

        return self.add_revision(
            story_id=story_id,
            source=source,
            revision=revision,
            observed_at=observed_at,
            published=published,
            tags=entry.get("tags") or (),
            title=entry.get("title"),
        )

    def ingest_entries(
        self,
        entries,
        *,
        source: str,
        revision: str,
        observed_at: DateLike,
    ):
        return [
            self.ingest_entry(
                entry,
                source=source,
                revision=revision,
                observed_at=observed_at,
            )
            for entry in entries
        ]

    # ------------------------------------------------------------------
    # Alias management
    # ------------------------------------------------------------------
    def add_alias(
        self,
        *,
        vocabulary: str | None,
        source_term: str,
        canonical_term: str,
        valid_from: DateLike,
        valid_to: DateLike | None = None,
        recorded_at: DateLike | None = None,
        alias_id: str | None = None,
    ) -> Alias:
        """Add a term alias inside one *exact* vocabulary.

        The alias never crosses vocabularies.  ``valid_from`` is inclusive and
        ``valid_to`` is exclusive; either may be ``None`` for no bound.
        ``recorded_at`` defaults to ``valid_from`` but should be set to the day
        the mapping actually arrived when it differs from the validity start.
        """

        vocabulary = clean_vocabulary(vocabulary)
        source_term = str(source_term).strip()
        canonical_term = str(canonical_term).strip()
        if not source_term or not canonical_term:
            raise ValueError("alias terms must not be empty")

        start = as_date(valid_from)
        end = None if valid_to is None else as_date(valid_to)
        if end is not None and end < start:
            raise ValueError("valid_to must not precede valid_from")
        recorded = start if recorded_at is None else as_date(recorded_at)

        if alias_id is None:
            material = _REVISION_SEPARATOR.join(
                (
                    vocabulary or "",
                    source_term,
                    canonical_term,
                    start.isoformat(),
                    end.isoformat() if end else "",
                    recorded.isoformat(),
                )
            )
            alias_id = "alias-" + hashlib.sha256(
                material.encode("utf-8")
            ).hexdigest()[:16]

        alias = Alias(
            alias_id=alias_id,
            vocabulary=vocabulary,
            source_term=source_term,
            canonical_term=canonical_term,
            valid_from=start,
            valid_to=end,
            recorded_at=recorded,
        )
        existing = self.aliases.get(alias.alias_id)
        if existing is not None:
            if existing != alias:
                raise ValueError(f"alias_id already in use: {alias_id}")
            return existing

        # Overlapping aliases are allowed: a newer record deliberately
        # supersedes an older one.  Only aliases recorded on the same day are
        # ambiguous, because there is no "later correction" to prefer.
        for existing in self.aliases.values():
            if (
                existing.vocabulary == alias.vocabulary
                and existing.source_term == alias.source_term
                and existing.canonical_term != alias.canonical_term
                and existing.recorded_at == alias.recorded_at
                and _overlaps(existing, alias)
            ):
                raise AliasConflictError(
                    "ambiguous aliases recorded on the same day: "
                    f"{existing.alias_id} and {alias.alias_id}"
                )

        self.aliases[alias.alias_id] = alias
        return alias

    def _alias_sort_key(self, alias: Alias):
        return (
            alias.recorded_at,
            alias.valid_from,
            alias.alias_id,
        )

    def applicable_alias(
        self,
        vocabulary: str | None,
        term: str,
        day: dt.date,
        as_of: dt.date | None = None,
    ) -> Alias | None:
        """Return the effective alias for a term on a read date.

        Scope matching is exact, including ``None`` for unscoped tags.  Aliases
        recorded after ``as_of`` are invisible to that report.
        """

        vocabulary = clean_vocabulary(vocabulary)
        candidates = [
            alias
            for alias in self.aliases.values()
            if alias.vocabulary == vocabulary
            and alias.source_term == term
            and alias.covers(day)
            and alias.known_at(as_of)
        ]
        if not candidates:
            return None
        return max(candidates, key=self._alias_sort_key)

    def resolve_term(
        self,
        vocabulary: str | None,
        term: str,
        day: dt.date,
        as_of: dt.date | None = None,
    ) -> tuple[str, tuple[AliasLink, ...], tuple[Alias, ...]]:
        """Resolve aliases transitively inside one vocabulary."""

        vocabulary = clean_vocabulary(vocabulary)
        current = term
        links: list[AliasLink] = []
        used: list[Alias] = []
        seen = {term}
        for _ in range(self._alias_chain_limit):
            alias = self.applicable_alias(vocabulary, current, day, as_of)
            if alias is None:
                break
            if alias.canonical_term == current:
                break
            if alias.canonical_term in seen:
                raise AliasConflictError(
                    "alias cycle in vocabulary "
                    f"{vocabulary or '<unscoped>'}: {alias.canonical_term}"
                )
            links.append(
                AliasLink(
                    alias=alias,
                    from_term=current,
                    to_term=alias.canonical_term,
                )
            )
            used.append(alias)
            seen.add(alias.canonical_term)
            current = alias.canonical_term
        else:
            raise AliasConflictError("alias chain is too long")
        return current, tuple(links), tuple(used)

    def key_for_assertion(
        self,
        assertion: TagAssertion,
        as_of: dt.date | None = None,
        allowed_aliases: set[str] | None = None,
    ) -> tuple[PrimaryKey, tuple[AliasLink, ...], tuple[Alias, ...]]:
        """Resolve one assertion to its primary key and alias chain.

        ``allowed_aliases`` lets a caller restrict resolution to a previously
        captured alias set, which is useful for reproducible reports.
        """

        if allowed_aliases is None:
            term, links, used = self.resolve_term(
                assertion.vocabulary,
                assertion.term,
                assertion.observed_at,
                as_of,
            )
        else:
            term, links, used = self._resolve_with_allowed(
                assertion.vocabulary,
                assertion.term,
                assertion.observed_at,
                as_of,
                allowed_aliases,
            )
        key = PrimaryKey(vocabulary=assertion.vocabulary, term=term)
        return key, links, used

    def _resolve_with_allowed(
        self,
        vocabulary: str | None,
        term: str,
        day: dt.date,
        as_of: dt.date | None,
        allowed_aliases: set[str],
    ) -> tuple[str, tuple[AliasLink, ...], tuple[Alias, ...]]:
        vocabulary = clean_vocabulary(vocabulary)
        current = term
        links: list[AliasLink] = []
        used: list[Alias] = []
        seen = {term}
        for _ in range(self._alias_chain_limit):
            candidates = [
                alias
                for alias in self.aliases.values()
                if alias.alias_id in allowed_aliases
                and alias.vocabulary == vocabulary
                and alias.source_term == current
                and alias.covers(day)
                and alias.known_at(as_of)
            ]
            if not candidates:
                break
            alias = max(candidates, key=self._alias_sort_key)
            if alias.canonical_term == current:
                break
            if alias.canonical_term in seen:
                raise AliasConflictError(
                    "alias cycle in vocabulary "
                    f"{vocabulary or '<unscoped>'}: {alias.canonical_term}"
                )
            links.append(
                AliasLink(alias=alias, from_term=current, to_term=alias.canonical_term)
            )
            used.append(alias)
            seen.add(alias.canonical_term)
            current = alias.canonical_term
        else:
            raise AliasConflictError("alias chain is too long")
        return current, tuple(links), tuple(used)

    # ------------------------------------------------------------------
    # Revisions and stories
    # ------------------------------------------------------------------
    def published_for(self, story_id: str) -> dt.date:
        try:
            return self.story_published[story_id]
        except KeyError:
            raise KeyError(f"unknown story: {story_id}") from None

    def revisions_known_at(self, as_of: dt.date | None = None):
        for revision in self.revisions.values():
            if as_of is None or revision.observed_at <= as_of:
                yield revision

    def live_revision(
        self,
        story_id: str,
        source: str,
        as_of: dt.date | None = None,
    ) -> StoryRevision | None:
        candidates = [
            revision
            for revision in self.revisions_known_at(as_of)
            if revision.story_id == story_id and revision.source == source
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: (item.observed_at, item.sequence))

    def live_revisions(self, as_of: dt.date | None = None):
        """Latest known read for every (story, source) pair."""

        latest: dict[tuple[str, str], StoryRevision] = {}
        for revision in self.revisions_known_at(as_of):
            key = (revision.story_id, revision.source)
            existing = latest.get(key)
            if existing is None or (
                revision.observed_at,
                revision.sequence,
            ) > (existing.observed_at, existing.sequence):
                latest[key] = revision
        return latest

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def report(
        self,
        *,
        as_of: DateLike | None = None,
        by: str = "published",
    ) -> DailyReport:
        """Build daily primary-key and relation counts.

        ``by='published'`` groups stories by their publication day (the report
        a desk would publish).  ``by='observed'`` groups each known tag by the
        day it was read (the ingestion ledger).
        """

        as_of_date = None if as_of is None else as_date(as_of)
        if by not in ("published", "observed"):
            raise ValueError("by must be 'published' or 'observed'")

        buckets: dict[dt.date, dict[PrimaryKey, dict[str, list[str]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(list))
        )
        stories_by_day: dict[dt.date, list[str]] = defaultdict(list)
        raw_counts: dict[dt.date, int] = defaultdict(int)
        alias_use: dict[str, Alias] = {}

        for revision in self.live_revisions(as_of_date).values():
            for assertion in revision.tags:
                key, _links, used = self.key_for_assertion(assertion, as_of_date)
                for alias in used:
                    alias_use[alias.alias_id] = alias

                if by == "published":
                    day = revision.published
                else:
                    day = assertion.observed_at

                # A story can reach the same key through two routes (for
                # example both vocabularies after aliasing).  Keep one
                # relation per (day, key, story), no matter how many source
                # assertions or duplicate tags produced it.
                buckets[day][key][assertion.story_id].append(
                    assertion.assertion_id
                )
                raw_counts[day] += 1
                stories_by_day[day].append(assertion.story_id)

        rows = []
        for day in sorted(buckets):
            keys = buckets[day]
            items = []
            duplicates = 0
            relation_count = 0
            for key in sorted(keys, key=key_sort_value):
                story_map = keys[key]
                duplicates += sum(len(ids) - 1 for ids in story_map.values())
                story_ids = unique_story_ids(story_map)
                relation_count += len(story_ids)
                items.append(
                    KeyCount(
                        key=key,
                        count=len(story_ids),
                        story_ids=story_ids,
                    )
                )
            rows.append(
                DailyRow(
                    day=day,
                    keys=tuple(items),
                    relation_count=relation_count,
                    raw_tag_count=raw_counts[day],
                    story_ids=unique_story_ids(stories_by_day[day]),
                    duplicate_tags_ignored=duplicates,
                )
            )

        return DailyReport(
            as_of=as_of_date or dt.date.max,
            by=by,
            rows=tuple(rows),
            aliases_used=tuple(
                sorted(alias_use.values(), key=lambda item: item.alias_id)
            ),
        )

    def recalculation_plan(
        self,
        *,
        previous_as_of: DateLike,
        as_of: DateLike | None = None,
        by: str = "published",
    ) -> RecalculationPlan:
        """List days whose key counts changed between two report snapshots.

        A newly recorded alias or a newer source revision can change earlier
        days, so the returned list is exactly the backfill set.
        """

        previous_date = as_date(previous_as_of)
        current_date = None if as_of is None else as_date(as_of)
        before = self.report(as_of=previous_date, by=by)
        after = self.report(as_of=current_date, by=by)

        days = sorted(
            set(row.day for row in before.rows) | set(row.day for row in after.rows)
        )
        changes = []
        for day in days:
            old = before.row(day)
            new = after.row(day)
            old_keys = {item.key: item for item in old.keys}
            new_keys = {item.key: item for item in new.keys}
            deltas = []
            for key in sorted(
                set(old_keys) | set(new_keys), key=key_sort_value
            ):
                old_item = old_keys.get(key)
                new_item = new_keys.get(key)
                old_ids = set(old_item.story_ids if old_item else ())
                new_ids = set(new_item.story_ids if new_item else ())
                old_count = len(old_ids)
                new_count = len(new_ids)
                if old_count == new_count and old_ids == new_ids:
                    continue
                deltas.append(
                    KeyDelta(
                        key=key,
                        before_count=old_count,
                        after_count=new_count,
                        added_story_ids=tuple(sorted(new_ids - old_ids)),
                        removed_story_ids=tuple(sorted(old_ids - new_ids)),
                    )
                )
            if deltas:
                changes.append(DayDelta(day=day, keys=tuple(deltas)))

        return RecalculationPlan(
            previous_as_of=previous_date,
            as_of=current_date or dt.date.max,
            days=tuple(change.day for change in changes),
            changes=tuple(changes),
        )

    # ------------------------------------------------------------------
    # Reverse checks
    # ------------------------------------------------------------------
    def trace(
        self,
        *,
        as_of: DateLike | None = None,
        assertion_id: str | None = None,
        by: str = "published",
    ) -> tuple[TraceRow, ...]:
        """Return source assertions and the exact alias chain used for them."""

        if by not in ("published", "observed"):
            raise ValueError("by must be 'published' or 'observed'")
        as_of_date = None if as_of is None else as_date(as_of)
        rows = []
        for revision in self.live_revisions(as_of_date).values():
            for assertion in revision.tags:
                if assertion_id is not None and assertion.assertion_id != assertion_id:
                    continue
                key, links, _used = self.key_for_assertion(assertion, as_of_date)
                rows.append(
                    TraceRow(
                        assertion=assertion,
                        primary_key=key,
                        alias_chain=links,
                    )
                )
        return tuple(sorted(rows, key=lambda row: row.assertion.assertion_id))

    def assertions_for_key(
        self,
        key: PrimaryKey,
        *,
        as_of: DateLike | None = None,
    ) -> tuple[TagAssertion, ...]:
        """Reverse lookup: which source assertions currently map to a key."""

        as_of_date = None if as_of is None else as_date(as_of)
        result = []
        for row in self.trace(as_of=as_of_date):
            if row.primary_key == key:
                result.append(row.assertion)
        return tuple(result)

    def history_for_key(
        self,
        key: PrimaryKey,
        *,
        as_of: DateLike | None = None,
    ) -> tuple[StoryRevision, ...]:
        """All known revisions (including superseded) that touch a key."""

        as_of_date = None if as_of is None else as_date(as_of)
        result = []
        for revision in self.revisions_known_at(as_of_date):
            for assertion in revision.tags:
                resolved, _links, _used = self.key_for_assertion(
                    assertion, as_of_date
                )
                if resolved == key:
                    result.append(revision)
                    break
        return tuple(sorted(result, key=lambda item: item.sequence))

    def verify_key(self, key: PrimaryKey, *, as_of: DateLike | None = None):
        """Check that the key's source assertions and relations agree.

        Returns a small diagnostic dict rather than raising; callers can assert
        on ``consistent``.  This is the reverse check available after a late
        alias is added.
        """

        as_of_date = None if as_of is None else as_date(as_of)
        assertions = self.assertions_for_key(key, as_of=as_of_date)
        story_ids = unique_story_ids(item.story_id for item in assertions)
        # Every assertion returned for this key must resolve back to it under
        # the same alias set; otherwise the reverse lookup would be lossy.
        mismatched = []
        for assertion in assertions:
            resolved, _links, _used = self.key_for_assertion(assertion, as_of_date)
            if resolved != key:
                mismatched.append(assertion.assertion_id)
        duplicate_assertion_ids = sorted(
            {
                assertion_id
                for assertion_id in (item.assertion_id for item in assertions)
                if sum(
                    1 for item in assertions if item.assertion_id == assertion_id
                )
                > 1
            }
        )
        return {
            "primary_key": key.render(),
            "consistent": not mismatched and not duplicate_assertion_ids,
            "assertion_count": len(assertions),
            "relation_count": len(story_ids),
            "story_ids": list(story_ids),
            "assertion_ids": [item.assertion_id for item in assertions],
            "unexpected_assertion_ids": mismatched,
            "duplicate_assertion_ids": duplicate_assertion_ids,
        }

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        return {
            "stories": [
                {
                    "story_id": story_id,
                    "published": day.isoformat(),
                    "title": self.story_title.get(story_id),
                }
                for story_id, day in sorted(self.story_published.items())
            ],
            "revisions": [
                revision.to_dict()
                for revision in sorted(
                    self.revisions.values(), key=lambda item: item.sequence
                )
            ],
            "aliases": [
                alias.to_dict()
                for alias in sorted(self.aliases.values(), key=lambda item: item.alias_id)
            ],
        }


def _overlaps(left: Alias, right: Alias) -> bool:
    left_to = left.valid_to or dt.date.max
    right_to = right.valid_to or dt.date.max
    return left.valid_from <= right_to and right.valid_from <= left_to


def _entry_day(entry) -> dt.date | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            return as_date(value)
    return None
