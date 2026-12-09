"""Identity rules: one original occurrence -> one key; content is not identity."""

from __future__ import annotations

from fact_table.model import (
    ChangeEvent,
    fact_key_for,
    origin_key_for,
)


def test_explicit_origin_id_matches_across_stream_tokens() -> None:
    # The same underlying change delivered by two different watchers carries
    # different opaque resume tokens but the same source origin id.
    first = ChangeEvent.from_raw(
        {
            "_id": {"_data": "stream-a-token-1"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events_v2"},
            "documentKey": {"_id": 7},
            "fullDocument": {"_id": 7, "v": "x"},
            "origin_id": "original-event-42",
        },
        watcher_id="collection-watch",
    )
    second = ChangeEvent.from_raw(
        {
            "_id": {"_data": "stream-b-token-9"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events_v2"},
            "documentKey": {"_id": 7},
            "fullDocument": {"_id": 7, "v": "x"},
            "origin_id": "original-event-42",
        },
        watcher_id="database-watch",
    )
    assert origin_key_for(first) == origin_key_for(second) == "oid:original-event-42"


def test_position_tuple_matches_when_tokens_differ() -> None:
    first = ChangeEvent.from_raw(
        {
            "_id": {"_data": "tok-a"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events"},
            "documentKey": {"_id": "k1"},
            "clusterTime": {"T": 1000, "I": 3},
            "seq": 100,
            "fullDocument": {"_id": "k1"},
        }
    )
    second = ChangeEvent.from_raw(
        {
            "_id": {"_data": "tok-b"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events"},
            "documentKey": {"_id": "k1"},
            "clusterTime": {"T": 1000, "I": 3},
            "seq": 100,
            "fullDocument": {"_id": "k1"},
        }
    )
    assert origin_key_for(first) == origin_key_for(second)


def test_identical_content_in_two_generations_gets_distinct_fact_keys() -> None:
    shared_content = {"_id": "same", "body": "identical"}
    old_generation = ChangeEvent.from_raw(
        {
            "_id": {"_data": "old-token"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events_renamed"},
            "documentKey": {"_id": "same"},
            "seq": 10,
            "fullDocument": dict(shared_content),
            "origin_id": "gen-old-event",
        }
    )
    new_generation = ChangeEvent.from_raw(
        {
            "_id": {"_data": "new-token"},
            "operationType": "insert",
            "ns": {"db": "ingest", "coll": "events"},
            "documentKey": {"_id": "same"},
            "seq": 900,
            "fullDocument": dict(shared_content),
            "origin_id": "gen-new-event",
        }
    )
    old_origin = origin_key_for(old_generation)
    new_origin = origin_key_for(new_generation)
    assert old_origin != new_origin
    old_fact = fact_key_for("lineage-old", "gen-old", old_origin)
    new_fact = fact_key_for("lineage-new", "gen-new", new_origin)
    assert old_fact != new_fact


def test_fact_key_is_generation_scoped_even_if_origin_key_collides() -> None:
    # Defensive guarantee: even a reused/identical origin key cannot merge two
    # source generations inside the fact table.
    key = "oid:same-origin"
    assert fact_key_for("L1", "G1", key) != fact_key_for("L2", "G2", key)


def test_content_only_events_are_not_deduped_by_payload() -> None:
    first = ChangeEvent.from_raw(
        {"operationType": "insert", "fullDocument": {"_id": 1, "v": "same"}}
    )
    second = ChangeEvent.from_raw(
        {"operationType": "insert", "fullDocument": {"_id": 1, "v": "same"}}
    )
    # Without any source identity the raw documents are equal and produce the
    # same fallback key; generation scoping in the engine keeps them apart.
    assert origin_key_for(first) == origin_key_for(second)
    table_keys = {
        fact_key_for("L1", "G1", origin_key_for(first)),
        fact_key_for("L2", "G2", origin_key_for(second)),
    }
    assert len(table_keys) == 2
