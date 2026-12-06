import datetime as dt

import pytest

from news_index import NewsIndex, PrimaryKey
from news_index.scenario import (
    LEGACY,
    MORNING,
    MORNING_CANONICAL,
    MORNING_STANDARD,
    STANDARD,
    build_base_index,
    build_scenario,
)
from news_index.store import AliasConflictError

TAG = {"term": MORNING, "scheme": STANDARD, "label": "早报"}


def _tag(term=MORNING, vocabulary=STANDARD, label="早报"):
    return {"term": term, "scheme": vocabulary, "label": label}


def _simple_index():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[_tag(MORNING, STANDARD), _tag(MORNING, LEGACY)],
    )
    return index


def test_same_display_label_stays_in_two_vocabularies():
    index = _simple_index()
    report = index.report(as_of="2026-11-24")

    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.relation_count == 2
    assert {
        (item.key.vocabulary, item.key.term, item.count) for item in row.keys
    } == {
        (STANDARD, MORNING, 1),
        (LEGACY, MORNING, 1),
    }


def test_unscoped_tag_never_merges_with_scoped_tag():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[_tag(MORNING, STANDARD), MORNING],
    )
    report = index.report(as_of="2026-11-24")
    keys = {item.key for item in report.rows[0].keys}
    assert keys == {
        PrimaryKey(STANDARD, MORNING),
        PrimaryKey(None, MORNING),
    }


def test_duplicate_tag_in_one_revision_counts_once():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[_tag(MORNING, STANDARD), _tag(MORNING, STANDARD)],
    )
    report = index.report(as_of="2026-11-24")
    row = report.rows[0]
    assert row.raw_tag_count == 2
    assert row.duplicate_tags_ignored == 1
    assert row.relation_count == 1
    assert len(row.keys) == 1


def test_same_story_reaching_one_key_from_two_routes_counts_once():
    index = NewsIndex()
    # One story arrives through two routes, both using the *same* vocabulary.
    # The two assertions resolve to one key and one relation.
    for source in ("route-1", "route-2"):
        index.add_revision(
            story_id="A",
            source=source,
            revision="r1",
            observed_at="2026-11-24",
            published="2026-11-24",
            tags=[_tag(MORNING, STANDARD)],
        )
    report = index.report(as_of="2026-11-24")
    assert report.rows[0].relation_count == 1
    assert report.rows[0].keys[0].count == 1
    assert report.rows[0].duplicate_tags_ignored == 1


def test_cross_vocabulary_aliases_never_collapse_the_primary_key():
    """Even identical canonical terms stay separate across vocabularies."""

    index = NewsIndex()
    for source, vocabulary in (("std", STANDARD), ("legacy", LEGACY)):
        index.add_revision(
            story_id="A",
            source=source,
            revision="r1",
            observed_at="2026-11-24",
            published="2026-11-24",
            tags=[_tag(MORNING, vocabulary)],
        )
    for vocabulary in (STANDARD, LEGACY):
        index.add_alias(
            vocabulary=vocabulary,
            source_term=MORNING,
            canonical_term=MORNING_STANDARD,
            valid_from="2026-11-24",
        )

    report = index.report(as_of="2026-11-24")
    assert report.rows[0].relation_count == 2
    assert {
        (item.key.vocabulary, item.key.term) for item in report.rows[0].keys
    } == {
        (STANDARD, MORNING_STANDARD),
        (LEGACY, MORNING_STANDARD),
    }


def test_alias_recorded_later_is_invisible_to_earlier_report():
    index = _simple_index()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term=MORNING_STANDARD,
        valid_from="2026-11-24",
        recorded_at="2026-12-01",
    )

    before = index.report(as_of="2026-11-30")
    assert {(item.key.vocabulary, item.key.term) for item in before.rows[0].keys} == {
        (STANDARD, MORNING),
        (LEGACY, MORNING),
    }

    after = index.report(as_of="2026-12-01")
    assert {(item.key.vocabulary, item.key.term) for item in after.rows[0].keys} == {
        (STANDARD, MORNING_STANDARD),
        (LEGACY, MORNING),
    }


def test_alias_respects_validity_window():
    index = _simple_index()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term=MORNING_STANDARD,
        valid_from="2026-11-25",
        valid_to="2026-12-01",
        recorded_at="2026-11-24",
    )
    assert index.applicable_alias(STANDARD, MORNING, dt.date(2026, 11, 24)) is None
    alias = index.applicable_alias(STANDARD, MORNING, dt.date(2026, 11, 25))
    assert alias.canonical_term == MORNING_STANDARD
    assert index.applicable_alias(STANDARD, MORNING, dt.date(2026, 12, 1)) is None


def test_alias_does_not_cross_vocabularies():
    index = _simple_index()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term=MORNING_STANDARD,
        valid_from="2026-11-24",
    )
    legacy_key = PrimaryKey(LEGACY, MORNING)
    report = index.report(as_of="2026-11-24")
    assert legacy_key in {item.key for item in report.rows[0].keys}

    # A legacy assertion with the same source term resolves to the legacy
    # vocabulary's own term, not the standard canonical term.
    legacy_assertion = next(
        tag for tag in index.revisions[("A", "wire", "r1")].tags
        if tag.vocabulary == LEGACY
    )
    resolved, links, _used = index.key_for_assertion(legacy_assertion)
    assert resolved == legacy_key
    assert links == ()


def test_alias_chain_is_transitive_and_order_independent():
    index = _simple_index()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term=MORNING_STANDARD,
        valid_from="2026-11-24",
        recorded_at="2026-12-01",
    )
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING_STANDARD,
        canonical_term=MORNING_CANONICAL,
        valid_from="2026-11-24",
        recorded_at="2026-12-07",
    )
    term, links, _used = index.resolve_term(
        STANDARD, MORNING, dt.date(2026, 11, 24), as_of=dt.date(2026, 12, 7)
    )
    assert term == MORNING_CANONICAL
    assert len(links) == 2

    # At the earlier snapshot only the first link is known.
    term, links, _used = index.resolve_term(
        STANDARD, MORNING, dt.date(2026, 11, 24), as_of=dt.date(2026, 12, 1)
    )
    assert term == MORNING_STANDARD
    assert len(links) == 1


def test_conflicting_same_day_aliases_are_rejected():
    index = NewsIndex()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term="a",
        valid_from="2026-11-24",
        recorded_at="2026-12-01",
    )
    with pytest.raises(AliasConflictError):
        index.add_alias(
            vocabulary=STANDARD,
            source_term=MORNING,
            canonical_term="b",
            valid_from="2026-11-24",
            recorded_at="2026-12-01",
        )


def test_newer_record_supersedes_older_overlap():
    index = NewsIndex()
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term="old",
        valid_from="2026-11-24",
        recorded_at="2026-12-01",
    )
    index.add_alias(
        vocabulary=STANDARD,
        source_term=MORNING,
        canonical_term="new",
        valid_from="2026-11-24",
        recorded_at="2026-12-07",
    )
    assert (
        index.applicable_alias(
            STANDARD, MORNING, dt.date(2026, 11, 24), as_of=dt.date(2026, 12, 7)
        ).canonical_term
        == "new"
    )
    assert (
        index.applicable_alias(
            STANDARD, MORNING, dt.date(2026, 11, 24), as_of=dt.date(2026, 12, 1)
        ).canonical_term
        == "old"
    )


def test_retraction_only_affects_the_named_vocabulary():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[_tag(MORNING, STANDARD), _tag(MORNING, LEGACY)],
    )
    index.retract_tag(
        story_id="A",
        source="wire",
        term=MORNING,
        vocabulary=LEGACY,
        observed_at="2026-12-03",
    )
    before = index.report(as_of="2026-12-02")
    after = index.report(as_of="2026-12-03")

    assert before.rows[0].relation_count == 2
    assert after.rows[0].relation_count == 1
    assert {item.key.vocabulary for item in after.rows[0].keys} == {STANDARD}

    # The old assertion still exists for audit, but the live revision wins.
    old = index.revisions[("A", "wire", "r1")]
    assert {tag.vocabulary for tag in old.tags} == {STANDARD, LEGACY}
    live = index.live_revision("A", "wire")
    assert {tag.vocabulary for tag in live.tags} == {STANDARD}


def test_retraction_of_unknown_tag_is_rejected():
    index = _simple_index()
    with pytest.raises(KeyError):
        index.retract_tag(
            story_id="A",
            source="wire",
            term="not-present",
            vocabulary=STANDARD,
            observed_at="2026-12-03",
        )


def test_latest_revision_supersedes_earlier_tags():
    index = _simple_index()
    index.replace_revision(
        story_id="A",
        source="wire",
        revision="r2",
        observed_at="2026-11-28",
        tags=[_tag(MORNING, STANDARD)],
    )
    report = index.report(as_of="2026-11-28")
    assert {item.key.vocabulary for item in report.rows[0].keys} == {STANDARD}
    # The historical revision remains addressable.
    assert ("A", "wire", "r1") in index.revisions
    assert index.revisions[("A", "wire", "r1")].tags != index.live_revision(
        "A", "wire"
    ).tags


def test_recalculation_plan_lists_only_changed_days():
    index = build_scenario()
    plan = index.recalculation_plan(
        previous_as_of="2026-12-03",
        as_of="2026-12-07",
    )
    assert plan.days == (
        dt.date(2026, 11, 24),
        dt.date(2026, 11, 25),
        dt.date(2026, 11, 26),
    )
    for change in plan.changes:
        assert change.keys
        for item in change.keys:
            assert item.delta != 0 or item.added_story_ids or item.removed_story_ids


def test_recalculation_plan_is_empty_when_nothing_changed():
    index = build_scenario()
    plan = index.recalculation_plan(
        previous_as_of="2026-12-07",
        as_of="2026-12-07",
    )
    assert plan.days == ()
    assert plan.changes == ()


def test_recalculation_plan_captures_retraction_day():
    index = build_base_index()
    plan = index.recalculation_plan(
        previous_as_of="2026-12-02",
        as_of="2026-12-03",
    )
    assert plan.days == (dt.date(2026, 11, 25),)


def test_report_has_actual_primary_keys_and_counts_for_each_day():
    index = build_scenario()
    report = index.report(as_of="2026-12-07", by="published")
    rendered = {
        row.day.isoformat(): {
            "relation_count": row.relation_count,
            "keys": [
                (item.key.render(), item.count) for item in row.keys
            ],
        }
        for row in report.rows
    }
    assert rendered == {
        "2026-11-24": {
            "relation_count": 2,
            "keys": [
                (f"{LEGACY} | {MORNING}", 1),
                (f"{STANDARD} | {MORNING_CANONICAL}", 1),
            ],
        },
        "2026-11-25": {
            "relation_count": 1,
            "keys": [(f"{STANDARD} | {MORNING_CANONICAL}", 1)],
        },
        "2026-11-26": {
            "relation_count": 2,
            "keys": [
                (f"{LEGACY} | {MORNING}", 1),
                (f"{STANDARD} | {MORNING_CANONICAL}", 1),
            ],
        },
    }


def test_observed_report_tracks_read_dates_not_publication_dates():
    index = build_scenario()
    report = index.report(as_of="2026-12-07", by="observed")
    rows = {row.day.isoformat(): row for row in report.rows}

    # Only live revisions contribute.  A and C still come from the 11-24 read;
    # A's standard-feed tag comes from the 11-28 rerun.  The 12-03 retraction
    # revision for B carries no tags, so it creates no observed row.
    assert set(rows) == {"2026-11-24", "2026-11-28"}
    assert rows["2026-11-24"].relation_count == 4
    assert rows["2026-11-28"].relation_count == 1


def test_reverse_trace_matches_report_counts():
    index = build_scenario()
    key = PrimaryKey(STANDARD, MORNING_CANONICAL)
    assertions = index.assertions_for_key(key, as_of="2026-12-07")
    assert {item.story_id for item in assertions} == {"A", "B", "C"}
    assert index.verify_key(key, as_of="2026-12-07")["consistent"] is True

    legacy_key = PrimaryKey(LEGACY, MORNING)
    assert {item.story_id for item in index.assertions_for_key(legacy_key)} == {
        "A",
        "C",
    }
    assert index.verify_key(legacy_key)["consistent"] is True


def test_trace_exposes_alias_chain_per_assertion():
    index = build_scenario()
    rows = index.trace(as_of="2026-12-07")
    standard_rows = [row for row in rows if row.assertion.vocabulary == STANDARD]
    legacy_rows = [row for row in rows if row.assertion.vocabulary == LEGACY]

    assert standard_rows
    assert all(len(row.alias_chain) == 2 for row in standard_rows)
    assert legacy_rows
    assert all(row.alias_chain == () for row in legacy_rows)


def test_assertion_ids_are_stable_and_unique():
    index = build_scenario()
    assertions = [
        tag
        for revision in index.revisions.values()
        for tag in revision.tags
    ]
    assert len({item.assertion_id for item in assertions}) == len(assertions)
    assert all(item.assertion_id for item in assertions)


def test_snapshot_round_trips_source_attributes():
    index = build_scenario()
    snapshot = index.snapshot()
    revision = snapshot["revisions"][0]
    assert revision["story_id"]
    assert revision["source"] in {"standard-feed", "legacy-feed"}
    assert revision["revision"]
    assert revision["observed_at"]
    assert revision["published"]
    assert revision["tags"][0]["vocabulary"]
    assert revision["tags"][0]["term"]
    assert revision["tags"][0]["observed_at"]


def test_publication_date_cannot_change_for_a_story():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[_tag()],
    )
    with pytest.raises(ValueError):
        index.add_revision(
            story_id="A",
            source="wire",
            revision="r2",
            observed_at="2026-11-24",
            published="2026-11-25",
            tags=[_tag()],
        )


def test_report_orders_keys_deterministically_with_missing_vocabulary():
    index = NewsIndex()
    index.add_revision(
        story_id="A",
        source="wire",
        revision="r1",
        observed_at="2026-11-24",
        published="2026-11-24",
        tags=[MORNING, _tag(MORNING, STANDARD)],
    )
    report = index.report(as_of="2026-11-24")
    rendered = [item.key.render() for item in report.rows[0].keys]
    assert rendered == [
        f"<unscoped> | {MORNING}",
        f"{STANDARD} | {MORNING}",
    ]
