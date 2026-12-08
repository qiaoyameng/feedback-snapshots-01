"""Alias chains: multi-hop resolution, deprecated/void targets and cycles."""

from __future__ import annotations

import pytest

from material_vocab import BatchSession, VocabSnapshot


def make_chain_snapshot() -> VocabSnapshot:
    return VocabSnapshot.build(
        "chains",
        [
            {"term_id": "CANON-1", "canonical": "标准密封圈", "source": "oem",
             "aliases": ["canonical-word"]},
            {"term_id": "DEAD-1", "canonical": "作废密封垫", "status": "deprecated",
             "replacement": "CANON-1", "aliases": ["dead-canonical"]},
            {"term_id": "VOID-1", "canonical": "废止件", "status": "void",
             "aliases": ["void-canonical"]},
        ],
        edges=[
            {"alias": "start-a", "target": "mid-b", "source": "common"},
            {"alias": "mid-b", "target": "标准密封圈", "source": "common"},
            {"alias": "to-dead", "target": "dead-canonical"},
            {"alias": "to-void", "target": "void-canonical"},
            {"alias": "cycle-2", "target": "cycle-3"},
            {"alias": "cycle-3", "target": "cycle-2"},
            {"alias": "cycle-4", "target": "cycle-5"},
            {"alias": "cycle-5", "target": "cycle-6"},
            {"alias": "cycle-6", "target": "cycle-4"},
            {"alias": "self-loop", "target": "self-loop"},
            {"alias": "long-0", "target": "long-1"},
            {"alias": "long-1", "target": "long-2"},
            {"alias": "long-2", "target": "canonical-word"},
        ],
    )


def test_multi_hop_chain_reaches_canonical() -> None:
    snapshot = make_chain_snapshot()
    outcome = snapshot.resolve("start-a")
    assert outcome.ok
    assert outcome.canonical_id == "CANON-1"
    assert outcome.hops == 2
    assert outcome.chain == ("start-a", "mid-b", "标准密封圈")


def test_chain_leading_to_deprecated_term_is_row_error_with_replacement() -> None:
    snapshot = make_chain_snapshot()
    outcome = snapshot.resolve("to-dead")
    assert not outcome.ok
    assert outcome.code == "term_deprecated"
    assert outcome.canonical_id == "DEAD-1"
    assert outcome.replacement == "CANON-1"
    assert outcome.chain[-1] == "作废密封垫"

    report = BatchSession(snapshot, alias_field="alias").load([{"alias": "to-dead"}])
    error = report.error_at(0)
    assert error.code == "term_deprecated"
    assert error.replacement == "CANON-1"


def test_chain_leading_to_void_term() -> None:
    outcome = make_chain_snapshot().resolve("to-void")
    assert outcome.code == "term_void"
    assert outcome.canonical_id == "VOID-1"


@pytest.mark.parametrize(
    "alias,expected_cycle",
    [
        ("cycle-2", ("cycle-2", "cycle-3", "cycle-2")),
        ("cycle-3", ("cycle-3", "cycle-2", "cycle-3")),
        ("cycle-4", ("cycle-4", "cycle-5", "cycle-6", "cycle-4")),
        ("self-loop", ("self-loop", "self-loop")),
    ],
)
def test_cycles_are_detected_with_path(alias: str, expected_cycle: tuple[str, ...]) -> None:
    outcome = make_chain_snapshot().resolve(alias)
    assert outcome.code == "alias_cycle"
    assert outcome.cycle == expected_cycle
    report = BatchSession(make_chain_snapshot(), alias_field="alias").load([{"alias": alias}])
    assert report.error_at(0).code == "alias_cycle"
    assert report.error_at(0).cycle == expected_cycle


def test_chain_length_guard() -> None:
    snapshot = make_chain_snapshot()
    outcome = snapshot.resolve("long-0", max_hops=1)
    assert outcome.code == "chain_too_long"
    assert outcome.hops > 1


def test_graph_report_classifies_all_issues() -> None:
    report = make_chain_snapshot().validate_graph()
    assert report.alias_count >= 13
    assert report.code_counts["alias_cycle"] == 6  # 2-node + 3-node + self-loop
    assert report.code_counts["term_deprecated"] == 2  # to-dead and dead-canonical
    assert report.code_counts["term_void"] == 2  # to-void and void-canonical
    cycle_aliases = {issue.alias for issue in report.cycles}
    assert {"cycle-2", "cycle-3", "cycle-4", "cycle-5", "cycle-6", "self-loop"} <= cycle_aliases
    assert {issue.alias for issue in report.deprecated} == {"to-dead", "dead-canonical"}
    assert {issue.alias for issue in report.issues if issue.code == "term_void"} == {
        "to-void",
        "void-canonical",
    }


def test_clean_graph_has_no_issues() -> None:
    snapshot = VocabSnapshot.build(
        "clean",
        [{"term_id": "T1", "canonical": "词一", "aliases": ["a1", "a2"]}],
        edges=[{"alias": "a3", "target": "a1"}],
    )
    report = snapshot.validate_graph()
    assert report.issues == []
    assert report.ok_count == 3


def test_source_preference_controls_duplicate_alias_winner() -> None:
    snapshot = VocabSnapshot.build(
        "policy",
        [
            {"term_id": "OEM", "canonical": "原厂词", "source": "oem", "aliases": ["DUP"]},
            {"term_id": "FAC", "canonical": "厂里词", "source": "factory", "aliases": ["DUP"]},
        ],
    )
    assert snapshot.resolve("DUP").canonical_id == "FAC"
    assert snapshot.resolve("DUP", source_preference=("oem", "factory")).canonical_id == "OEM"
    assert snapshot.resolve("DUP", source_preference=("common",)).canonical_id == "FAC"


def test_priority_breaks_tie_within_same_source() -> None:
    snapshot = VocabSnapshot.build(
        "prio",
        [],
        edges=[
            {"alias": "DUP", "target": "LOW", "source": "factory", "priority": 1},
            {"alias": "DUP", "target": "HIGH", "source": "factory", "priority": 9},
        ],
    )
    assert snapshot.resolve("DUP").canonical_id is None
    assert snapshot.resolve("DUP").chain[-1] == "HIGH"


def test_resolution_cache_is_version_scoped_and_policy_keyed() -> None:
    snapshot = VocabSnapshot.build(
        "cache",
        [
            {"term_id": "OEM", "canonical": "O", "source": "oem", "aliases": ["DUP"]},
            {"term_id": "FAC", "canonical": "F", "source": "factory", "aliases": ["DUP"]},
        ],
    )
    first = snapshot.resolve("DUP")
    second = snapshot.resolve("DUP")
    assert first is second
    assert snapshot.cache_info()["hits"] == 1
    oem = snapshot.resolve("DUP", source_preference=("oem",))
    assert oem.canonical_id == "OEM"
    assert snapshot.cache_info()["entries"] == 2
    assert snapshot.resolve("DUP").canonical_id == "FAC"


def test_resolution_counters_flow_into_batch_stats() -> None:
    snapshot = VocabSnapshot.build("c", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])
    batch = BatchSession(snapshot, alias_field="alias")
    first = batch.load([{"alias": "A"}, {"alias": "A"}])
    assert first.stats.cache_misses == 1
    assert first.stats.cache_hits == 1
    second = batch.load([{"alias": "A"}])
    assert second.stats.cache_hits == 1
    assert second.stats.cache_misses == 0
    assert first.stats.hops_total == 2
