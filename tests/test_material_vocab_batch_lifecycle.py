"""Crossing batches: version pinning under concurrency and independent exit."""

from __future__ import annotations

import threading

import pytest

from material_vocab import BatchSession, VocabRegistry


def make_registry() -> VocabRegistry:
    registry = VocabRegistry()
    registry.publish(
        "v1",
        [
            {"term_id": "OEM-DUP", "canonical": "原厂共用别名词", "source": "oem",
             "aliases": ["DUP", "OEM-ONLY"]},
            {"term_id": "A", "canonical": "甲", "source": "common", "aliases": ["A1"]},
            {"term_id": "B", "canonical": "乙", "source": "common", "aliases": ["B1"]},
        ],
    )
    registry.publish_errata(
        "v2",
        [
            {"term_id": "FAC-DUP", "canonical": "厂里覆盖词", "source": "factory",
             "aliases": ["DUP", "FAC-ONLY"]},
            {"term_id": "C", "canonical": "勘误新增", "source": "common", "aliases": ["C1"]},
        ],
        base_version_id="v1",
    )
    return registry


def test_two_batches_cross_versions_without_interference() -> None:
    registry = make_registry()
    batch_v1 = registry.create_batch(version_id="v1", batch_id="A", alias_field="alias")
    batch_v2 = registry.create_batch(version_id="v2", batch_id="B", alias_field="alias")

    rows_v1 = [{"alias": "DUP"}, {"alias": "A1"}, {"alias": "OEM-ONLY"}]
    rows_v2 = [{"alias": "DUP"}, {"alias": "C1"}, {"alias": "FAC-ONLY"}]

    report_v1 = batch_v1.load(rows_v1)
    report_v2 = batch_v2.load(rows_v2)

    assert report_v1.version_id == "v1"
    assert [r.canonical_id for r in report_v1.results] == ["OEM-DUP", "A", "OEM-DUP"]
    assert report_v2.version_id == "v2"
    assert [r.canonical_id for r in report_v2.results] == ["FAC-DUP", "C", "FAC-DUP"]


def test_one_batch_cancelled_while_other_completes_correctly() -> None:
    registry = make_registry()
    slow_batch = registry.create_batch(version_id="v1", batch_id="slow-A", alias_field="alias")
    fast_batch = registry.create_batch(version_id="v2", batch_id="fast-B", alias_field="alias")

    release_row = threading.Event()
    entered_hook = threading.Event()

    def blocking_hook(row_context, result):
        if row_context.row_index == 1:
            entered_hook.set()
            release_row.wait(timeout=5)

    slow_rows = [{"alias": "A1"}, {"alias": "DUP"}, {"alias": "B1"}, {"alias": "OEM-ONLY"}]
    slow_report_holder: dict[str, object] = {}

    def run_slow() -> None:
        slow_report_holder["report"] = slow_batch.load(slow_rows, callbacks=[blocking_hook])

    thread = threading.Thread(target=run_slow, daemon=True)
    thread.start()
    assert entered_hook.wait(timeout=5)

    # While A is mid-processing on v1, the registry head is already v2 and B runs.
    fast_report = fast_batch.load([{"alias": "DUP"}, {"alias": "C1"}])
    assert fast_report.version_id == "v2"
    assert fast_report.result_at(0).canonical_id == "FAC-DUP"
    assert fast_report.succeeded == 2

    # A exits (cancel) and is released; B's result is untouched.
    slow_batch.cancel()
    release_row.set()
    thread.join(timeout=5)
    assert not thread.is_alive()

    slow_report = slow_report_holder["report"]
    assert slow_report.cancelled is True
    assert slow_report.version_id == "v1"
    # Rows processed before/during the blocked row all followed v1 semantics.
    processed = slow_report.results
    assert len(processed) >= 2
    for result in processed:
        if result.alias == "DUP":
            assert result.canonical_id == "OEM-DUP"
    assert slow_report.stats.cancelled is True
    assert fast_report.result_at(0).canonical_id == "FAC-DUP"


def test_cancel_before_start_yields_empty_cancelled_report() -> None:
    batch = BatchSession(
        make_registry().get("v1"), batch_id="idle", alias_field="alias"
    )
    batch.cancel()
    report = batch.load([{"alias": "A1"}, {"alias": "B1"}])
    assert report.cancelled
    assert report.total == 0
    assert report.stats.rows_seen == 0


def test_close_prevents_further_loads() -> None:
    batch = BatchSession(make_registry().get("v1"), alias_field="alias")
    batch.close()
    with pytest.raises(Exception):
        batch.load([{"alias": "A1"}])


def test_cancel_from_row_callback_stops_after_current_row() -> None:
    registry = make_registry()
    batch = registry.create_batch(version_id="v1", alias_field="alias")

    def cancel_after_second(row_context, result):
        if row_context.row_index == 1:
            batch.cancel()

    report = batch.load(
        [{"alias": "A1"}, {"alias": "B1"}, {"alias": "DUP"}, {"alias": "OEM-ONLY"}],
        callbacks=[cancel_after_second],
    )
    assert report.cancelled
    assert report.total == 2
    assert [result.row_index for result in report.results] == [0, 1]
    assert report.result_at(1).canonical_id == "B"


def test_concurrent_batches_on_many_versions_are_consistent() -> None:
    registry = VocabRegistry()
    entries = [
        {"term_id": f"T{i}", "canonical": f"词{i}", "source": "common", "aliases": [f"AL{i}"]}
        for i in range(200)
    ]
    registry.publish("v0", entries)
    for version in range(1, 8):
        changed = [dict(entries[version], canonical=f"词{version}-勘误")]
        registry.publish_errata(f"v{version}", changed, base_version_id=f"v{version - 1}")

    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(version_id: str) -> None:
        try:
            barrier.wait(timeout=5)
            batch = registry.create_batch(version_id=version_id, alias_field="alias")
            rows = [{"alias": f"AL{i}"} for i in range(0, 200, 7)]
            report = batch.load(rows)
            assert report.version_id == version_id
            for row in report.results:
                index = int(row.alias[2:])
                expected_term = f"T{index}"
                assert row.canonical_id == expected_term
        except BaseException as exc:  # noqa: BLE001 - collect across threads
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"v{i}",)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == [], errors
    assert all(not thread.is_alive() for thread in threads)


def test_streaming_load_is_memory_bounded_and_honors_cancel() -> None:
    registry = make_registry()
    batch = registry.create_batch(version_id="v1", alias_field="alias")
    rows = ({"alias": "A1" if index % 2 else "B1"} for index in range(50))
    seen = 0
    for result in batch.iter_load(rows):
        seen += 1
        if seen == 10:
            batch.cancel()
    assert seen == 10
    assert batch.stats is not None
    assert batch.stats.rows_seen == 10
    assert batch.stats.cancelled is True
