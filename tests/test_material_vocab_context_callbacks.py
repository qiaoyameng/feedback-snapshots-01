"""Version-aware callback semantics and per-row context checks.

The alias resolution cache is version-global; checks that depend on the current
row's context must execute for every row and must never be short-circuited by a
cached resolution.
"""

from __future__ import annotations

from material_vocab import (
    BatchSession,
    VocabRegistry,
    VocabSnapshot,
    category_context_rule,
    required_fields_rule,
)


def make_registry() -> VocabRegistry:
    registry = VocabRegistry()
    registry.publish(
        "v1",
        [
            {"term_id": "OEM-SEAL", "canonical": "原厂油封", "source": "oem",
             "category": "seal", "aliases": ["DUP"]},
            {"term_id": "PUMP", "canonical": "泵", "source": "common",
             "category": "pump", "aliases": ["PUMP-ALIAS"]},
        ],
    )
    registry.publish_errata(
        "v2",
        [{"term_id": "FAC-SEAL", "canonical": "厂里油封", "source": "factory",
          "category": "seal", "aliases": ["DUP"]}],
        base_version_id="v1",
    )
    return registry


class RecordingCallback:
    def __init__(self) -> None:
        self.start_versions: list[str] = []
        self.row_observations: list[tuple[int, str | None, str]] = []
        self.finish_versions: list[str] = []
        self.cancel_reports: list[bool] = []
        self.resolved_via_context: list[str] = []

    def on_batch_start(self, context) -> None:
        self.start_versions.append(context.version_id)

    def on_row(self, row_context, result) -> None:
        resolved = row_context.batch.resolve(row_context.alias)
        self.resolved_via_context.append(resolved.canonical_id or resolved.code)
        self.row_observations.append(
            (row_context.row_index, row_context.alias, row_context.batch.version_id)
        )

    def on_batch_finish(self, report) -> None:
        self.finish_versions.append(report.version_id)

    def on_batch_cancel(self, report) -> None:
        self.cancel_reports.append(report.cancelled)


def test_callback_observes_the_batch_pinned_version() -> None:
    registry = make_registry()
    recorder = RecordingCallback()
    old_batch = registry.create_batch(version_id="v1", batch_id="old", alias_field="alias",
                                      callbacks=[recorder])
    report = old_batch.load([{"alias": "DUP"}])

    assert report.version_id == "v1"
    assert recorder.start_versions == ["v1"]
    assert recorder.finish_versions == ["v1"]
    assert recorder.row_observations == [(0, "DUP", "v1")]
    assert recorder.resolved_via_context == ["OEM-SEAL"]
    assert recorder.cancel_reports == []


def test_callback_on_new_batch_sees_new_version_even_sharing_registry() -> None:
    registry = make_registry()
    recorder = RecordingCallback()
    new_batch = registry.create_batch(version_id="v2", alias_field="alias", callbacks=[recorder])
    report = new_batch.load([{"alias": "DUP"}])
    assert report.result_at(0).canonical_id == "FAC-SEAL"
    assert recorder.resolved_via_context == ["FAC-SEAL"]
    assert recorder.row_observations[0][2] == "v2"


def test_callback_exception_is_isolated_to_its_row() -> None:
    snapshot = VocabSnapshot.build("v", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])

    def flaky(row_context, result):
        if row_context.row_index == 1:
            raise RuntimeError("boom in callback")

    batch = BatchSession(snapshot, alias_field="alias")
    report = batch.load([{"alias": "A"}, {"alias": "A"}, {"alias": "A"}], callbacks=[flaky])

    assert report.succeeded == 2
    assert report.failed == 1
    error = report.error_at(1)
    assert error.code == "callback_error"
    assert "boom in callback" in error.message
    assert report.stats.callback_errors == 1
    assert report.stats.callback_calls == 3


def test_category_context_rule_varies_per_row_with_same_alias() -> None:
    snapshot = VocabSnapshot.build(
        "ctx",
        [{"term_id": "SEAL", "canonical": "油封", "category": "seal", "aliases": ["DUP"]}],
    )
    validator = category_context_rule(category_key="category")
    batch = BatchSession(snapshot, alias_field="alias", validators=[validator])
    rows = [
        {"alias": "DUP", "category": "seal"},
        {"alias": "DUP", "category": "pump"},
        {"alias": "DUP", "category": "seal"},
    ]
    report = batch.load(rows)

    assert [result.ok for result in report.results] == [True, False, True]
    violation = report.error_at(1)
    assert violation.code == "context_category_mismatch"
    assert violation.rule == "category_context"
    assert report.stats.context_checks == 3
    assert report.stats.context_violations == 1
    assert snapshot.cache_info()["entries"] == 1  # one global resolution cached


def test_context_validator_runs_every_row_despite_warm_cache() -> None:
    snapshot = VocabSnapshot.build(
        "ctx2",
        [{"term_id": "PUMP", "canonical": "泵", "category": "pump", "aliases": ["PUMP"]}],
    )
    snapshot.resolve("PUMP")  # pre-warm the version-global cache
    assert snapshot.cache_info()["hits"] == 0

    calls: list[int] = []

    def counting_validator(row_context, result):
        calls.append(row_context.row_index)
        return category_context_rule(category_key="category")(row_context, result)

    batch = BatchSession(snapshot, alias_field="alias")
    rows = [{"alias": "PUMP", "category": "pump"} for _ in range(20)]
    rows[7]["category"] = "seal"
    report = batch.load(rows, validators=[counting_validator])

    assert calls == list(range(20))  # never skipped or memoized by the alias cache
    assert report.stats.context_checks == 20
    assert report.stats.context_violations == 1
    assert report.error_at(7).code == "context_category_mismatch"
    # All rows shared the single pre-warmed global resolution cache.
    assert snapshot.cache_info()["entries"] == 1
    assert report.stats.cache_hits == 20
    assert report.stats.cache_misses == 0


def test_required_fields_context_rule() -> None:
    snapshot = VocabSnapshot.build("req", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])
    batch = BatchSession(snapshot, alias_field="alias",
                         validators=[required_fields_rule("unit", "supplier")])
    report = batch.load([
        {"alias": "A", "unit": "个", "supplier": "厂"},
        {"alias": "A", "unit": "个"},
    ])
    assert report.result_at(0).ok
    assert not report.result_at(1).ok
    assert report.error_at(1).code == "context_missing_field"


def test_context_validator_exception_becomes_row_error() -> None:
    snapshot = VocabSnapshot.build("v", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])

    def broken_validator(row_context, result):
        raise ValueError("validator down")

    batch = BatchSession(snapshot, alias_field="alias")
    report = batch.load([{"alias": "A"}], validators=[broken_validator])
    assert report.failed == 1
    assert report.error_at(0).code == "context_validator_error"
    assert "validator down" in report.error_at(0).message


def test_callback_context_resolve_is_bound_to_pinned_snapshot() -> None:
    registry = make_registry()
    seen: list[tuple[str, str]] = []

    def callback(row_context, result):
        outcome = row_context.batch.resolve("DUP")
        seen.append((row_context.batch.version_id, outcome.canonical_id))

    old = registry.create_batch(version_id="v1", alias_field="alias", callbacks=[callback])
    old.load([{"alias": "DUP"}])
    # Move the head after the old batch's load; a second load must stay on v1.
    registry.publish_errata(
        "v3",
        [{"term_id": "V3", "canonical": "v3词", "source": "factory", "aliases": ["DUP"]}],
        base_version_id="v2",
    )
    old.load([{"alias": "DUP"}])
    assert seen == [("v1", "OEM-SEAL"), ("v1", "OEM-SEAL")]
