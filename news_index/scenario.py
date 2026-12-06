"""End-to-end reproduction of the two-vocabulary "早报" report problem.

Sequence requested by the desk:

1. Ingest two routes carrying the same display label from different
   vocabularies.
2. Add an alias to only one of those vocabularies.
3. Retract one story's tag.

The late mapping at 12-07 shows why reports must be recalculable.
"""

from __future__ import annotations

import datetime as dt

from .store import NewsIndex


STANDARD = "https://standards.example/vocabulary/sections"
LEGACY = "https://legacy.example/vocabulary/columns"
MORNING = "早报"
MORNING_STANDARD = "morning-briefing"
MORNING_CANONICAL = "早报晨刊"

STANDARD_FEED = "standard-feed"
LEGACY_FEED = "legacy-feed"


def _tag(term: str, vocabulary: str, label: str = MORNING) -> dict:
    return {"term": term, "scheme": vocabulary, "label": label}


def build_base_index() -> NewsIndex:
    """Index through 2026-12-03, before the late mapping arrives.

    Timeline:
        11-24  the two feeds are read; each story carries both tags
        11-28  the standard feed is read again for A with a duplicate tag
        12-01  an alias is recorded for *only* the standard vocabulary
        12-03  B's legacy tag is retracted
    """

    index = NewsIndex()

    # Two routes, same display label, different actual vocabularies.
    index.add_revision(
        story_id="A",
        source=STANDARD_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        title="Story A",
        tags=[_tag(MORNING, STANDARD)],
    )
    index.add_revision(
        story_id="A",
        source=LEGACY_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        title="Story A",
        tags=[_tag(MORNING, LEGACY)],
    )
    index.add_revision(
        story_id="B",
        source=STANDARD_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-25",
        title="Story B",
        tags=[_tag(MORNING, STANDARD)],
    )
    index.add_revision(
        story_id="B",
        source=LEGACY_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-25",
        title="Story B",
        tags=[_tag(MORNING, LEGACY)],
    )
    index.add_revision(
        story_id="C",
        source=STANDARD_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-26",
        title="Story C",
        tags=[_tag(MORNING, STANDARD)],
    )
    index.add_revision(
        story_id="C",
        source=LEGACY_FEED,
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-26",
        title="Story C",
        tags=[_tag(MORNING, LEGACY)],
    )

    # A later read repeats the same tag twice.  It is one relation, not two.
    index.replace_revision(
        story_id="A",
        source=STANDARD_FEED,
        revision="r2",
        observed_at="2026-11-28",
        tags=[_tag(MORNING, STANDARD), _tag(MORNING, STANDARD)],
    )

    # Vocabulary management supplies an alias for only the standard
    # vocabulary.  The legacy vocabulary stays untouched.
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term=MORNING_STANDARD,
        valid_from="2026-11-24",
        recorded_at="2026-12-01",
    )

    # B loses its legacy tag.  The standard-feed tag survives, and A/C keep
    # both routes.
    index.retract_tag(
        story_id="B",
        source=LEGACY_FEED,
        term=MORNING,
        vocabulary=LEGACY,
        observed_at="2026-12-03",
    )

    return index


def build_scenario() -> NewsIndex:
    """The base index plus the mapping that arrived a week late."""

    index = build_base_index()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING_STANDARD,
        canonical_term=MORNING_CANONICAL,
        valid_from="2026-11-24",
        recorded_at="2026-12-07",
    )
    return index


SCENARIO_DATES = {
    "first_read": dt.date(2026, 11, 24),
    "rerun": dt.date(2026, 11, 28),
    "alias_recorded": dt.date(2026, 12, 1),
    "retraction": dt.date(2026, 12, 3),
    "late_mapping": dt.date(2026, 12, 7),
}
