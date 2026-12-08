"""Observable throughput and vocabulary-processing metrics."""

from __future__ import annotations

from material_vocab import (
    VocabRegistry,
    build_corpus,
)


def test_batch_stats_expose_throughput_and_counters() -> None:
    registry = VocabRegistry()
    registry.publish("v1", [
        {"term_id": "T1", "canonical": "词一", "aliases": ["A1"]},
        {"term_id": "T2", "canonical": "词二", "aliases": ["A2"]},
    ])
    batch = registry.create_batch(version_id="v1", alias_field="alias", batch_id="metrics-batch")
    report = batch.load([{"alias": "A1"}, {"alias": "A2"}, {"alias": "X"}])

    stats = report.stats
    assert stats.batch_id == "metrics-batch"
    assert stats.version_id == "v1"
    assert stats.rows_seen == 3
    assert stats.rows_succeeded == 2
    assert stats.rows_failed == 1
    assert stats.resolutions_ok == 2
    assert stats.hops_total == 2
    assert stats.cache_misses == 3
    assert stats.cache_hits == 0
    assert stats.elapsed_seconds >= 0
    assert stats.throughput_rows_per_second >= 0
    payload = stats.as_dict()
    assert payload["throughput_rows_per_second"] >= 0
    assert payload["cache_hit_ratio"] == 0.0


def test_repeated_loads_show_cache_hit_ratio() -> None:
    registry = VocabRegistry()
    registry.publish("v1", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])
    batch = registry.create_batch(alias_field="alias")
    batch.load([{"alias": "A"}] * 10)
    report = batch.load([{"alias": "A"}] * 10)
    assert report.stats.cache_hits == 10
    assert report.stats.cache_misses == 0
    assert report.stats.cache_hit_ratio == 1.0


def test_registry_metrics_count_processing_volume() -> None:
    registry = VocabRegistry()
    entries = build_corpus(entry_count=1000)
    registry.publish("v1", entries)
    registry.create_batch(version_id="v1", alias_field="material_alias")
    registry.publish_errata(
        "v2",
        [dict(entries[0], canonical="勘误", aliases=entries[0]["aliases"] + ["FIX"])],
        base_version_id="v1",
    )
    registry.create_batch(version_id="v2", alias_field="material_alias")

    metrics = registry.metrics.as_dict()
    assert metrics["versions_published"] == 2
    assert metrics["full_builds"] == 1
    assert metrics["entries_in_full_builds"] == 1000
    assert metrics["errata_publishes"] == 1
    assert metrics["errata_entries_applied"] == 1
    assert metrics["batches_created"] == 2
    assert metrics["history_versions"] == 2

    report = registry.throughput_report()
    assert report["head_version"] == "v2"
    assert {item["version_id"] for item in report["versions"]} == {"v1", "v2"}
    v2_info = next(item for item in report["versions"] if item["version_id"] == "v2")
    assert v2_info["alias_keys"] >= 2000


def test_processing_stats_accumulate_context_and_callback_counters() -> None:
    registry = VocabRegistry()
    registry.publish("v1", [{"term_id": "T1", "canonical": "词", "category": "c1",
                             "aliases": ["A"]}])
    from material_vocab import category_context_rule

    def hook(row_context, result):
        return None

    batch = registry.create_batch(
        alias_field="alias",
        validators=[category_context_rule(category_key="category")],
        callbacks=[hook],
    )
    report = batch.load([
        {"alias": "A", "category": "c1"},
        {"alias": "A", "category": "other"},
    ])
    assert report.stats.context_checks == 2
    assert report.stats.context_violations == 1
    assert report.stats.callback_calls == 2
    assert report.stats.callback_errors == 0
    assert report.succeeded == 1
