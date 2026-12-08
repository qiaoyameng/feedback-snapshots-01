"""
Persistent read amplification for small supplement batches.

The acceptance bound is that refreshing business dates for a small set of
supplemented identities reads no more than one tenth of the bytes/rows that
a full historical recomputation requires.
"""

from cloudevents.migration.review import HistoricalReview
from cloudevents.migration.scenario import generate_mixed_batch
from cloudevents.migration.signing import issue_supplement


def test_incremental_supplement_reads_are_below_one_tenth(tmp_path, registry) -> None:
    from cloudevents.migration.gateway import MigrationGateway
    from cloudevents.migration.legacy import LegacyEntryLedger

    gateway = MigrationGateway(
        str(tmp_path / "amp-gw.sqlite3"),
        legacy=LegacyEntryLedger(str(tmp_path / "amp-legacy.sqlite3")),
        registry=registry,
    )
    batch = generate_mixed_batch(4000, seed=701, cross_replicas=0, missing_ratio=0.2)
    gateway.receive_many(batch.wires, workers=8)

    pending_keys = [fact.event_key for fact in gateway.get_time_facts() if fact.pending]
    supplement_keys = pending_keys[:40]
    assert len(supplement_keys) == 40

    for index, key in enumerate(supplement_keys):
        source, event_id = key.split("#", 1)
        gateway.submit_supplement(
            issue_supplement(
                registry.get("test-authority", "key-1"),
                source,
                event_id,
                f"2026-12-09T11:{index % 60:02d}:00+08:00",
                business_date="2026-12-09",
            )
        )

    review = HistoricalReview(gateway)
    amplification = review.amplification(supplement_keys)

    assert amplification["full"]["event_count"] == 4000
    assert amplification["incremental"]["event_count"] == 40
    assert amplification["byte_read_ratio"] <= 0.1
    assert amplification["row_read_ratio"] <= 0.1
    assert amplification["within_one_tenth_bytes"] is True
    assert amplification["within_one_tenth_rows"] is True

    incremental = review.refresh_keys(supplement_keys)
    assert all(fact.status == "supplemented" for fact in incremental.facts)
    gateway.close()


def test_full_recompute_and_incremental_agree_on_dates(tmp_path, registry) -> None:
    from cloudevents.migration.gateway import MigrationGateway
    from cloudevents.migration.legacy import LegacyEntryLedger

    gateway = MigrationGateway(
        str(tmp_path / "agree-gw.sqlite3"),
        legacy=LegacyEntryLedger(str(tmp_path / "agree-legacy.sqlite3")),
        registry=registry,
    )
    batch = generate_mixed_batch(1000, seed=702, cross_replicas=0, missing_ratio=0.25)
    gateway.receive_many(batch.wires)
    pending = [fact.event_key for fact in gateway.get_time_facts() if fact.pending][:15]
    key = registry.get("test-authority", "key-1")
    for index, event_key in enumerate(pending):
        source, event_id = event_key.split("#", 1)
        gateway.submit_supplement(
            issue_supplement(
                key,
                source,
                event_id,
                "2026-12-01T08:00:00+08:00",
                business_date="2026-12-01",
            )
        )

    review = HistoricalReview(gateway)
    full = review.full_recompute()
    incremental = review.refresh_keys(pending)
    full_dates = {fact.event_key: fact.business_date for fact in full.facts}
    for fact in incremental.facts:
        assert fact.business_date == full_dates[fact.event_key]
        assert fact.status == "supplemented"
    gateway.close()
