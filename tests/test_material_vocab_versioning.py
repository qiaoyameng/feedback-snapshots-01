"""Version pinning, errata isolation and original-row error positions."""

from __future__ import annotations

import pytest

from material_vocab import (
    BatchSession,
    Errata,
    VocabRegistry,
    VocabSnapshot,
    VocabVersionNotFound,
)

DISPUTED_ALIAS = "SHARED-ALIAS"


def build_registry_with_versions() -> VocabRegistry:
    registry = VocabRegistry()
    v1_entries = [
        {
            "term_id": "OEM-SEAL-001",
            "canonical": "原厂油封",
            "source": "oem",
            "category": "seal",
            "aliases": [DISPUTED_ALIAS, "SEAL-OEM-1"],
        },
        {
            "term_id": "F-SEAL-009",
            "canonical": "厂里油封",
            "source": "factory",
            "category": "seal",
            "aliases": ["FSEAL-9"],
        },
        {
            "term_id": "OLD-GASKET",
            "canonical": "旧垫片",
            "status": "deprecated",
            "replacement": "NEW-GASKET",
            "source": "common",
            "aliases": ["DEAD-GASKET"],
        },
    ]
    registry.publish("v1", v1_entries)
    errata = [
        {
            "term_id": "F-SEAL-009",
            "canonical": "厂里油封(覆盖版)",
            "source": "factory",
            "category": "seal",
            "aliases": ["FSEAL-9", DISPUTED_ALIAS],
        },
        {
            "term_id": "MAT-OTHER-2",
            "canonical": "另一项勘误词条",
            "source": "common",
            "aliases": ["OTHER-2"],
        },
    ]
    registry.publish_errata("v2", errata, base_version_id="v1")
    return registry


def test_same_alias_interprets_per_batch_version() -> None:
    registry = build_registry_with_versions()
    old_batch = registry.create_batch(version_id="v1", batch_id="old", alias_field="alias")
    new_batch = registry.create_batch(version_id="v2", batch_id="new", alias_field="alias")

    old_report = old_batch.load([{"alias": DISPUTED_ALIAS}])
    new_report = new_batch.load([{"alias": DISPUTED_ALIAS}])

    assert old_report.version_id == "v1"
    assert old_report.result_at(0).canonical_id == "OEM-SEAL-001"
    assert old_report.result_at(0).outcome.source == "oem"
    assert new_report.version_id == "v2"
    assert new_report.result_at(0).canonical_id == "F-SEAL-009"
    assert new_report.result_at(0).outcome.source == "factory"


def test_source_policy_can_select_oem_inside_new_version() -> None:
    registry = build_registry_with_versions()
    oem_first = registry.create_batch(
        version_id="v2", alias_field="alias", source_preference=("oem", "factory", "common")
    )
    report = oem_first.load([{"alias": DISPUTED_ALIAS}])
    assert report.result_at(0).canonical_id == "OEM-SEAL-001"


def test_old_batch_keeps_mapping_after_later_errata_and_reloads() -> None:
    registry = build_registry_with_versions()
    old_batch = registry.create_batch(version_id="v1", alias_field="alias")
    rows = [{"alias": DISPUTED_ALIAS}, {"alias": "FSEAL-9"}, {"alias": "OTHER-2"}]

    first = old_batch.load(rows)
    registry.publish_errata(
        "v3",
        [{"term_id": "OEM-SEAL-001", "canonical": "原厂油封(v3)", "source": "oem",
          "aliases": [DISPUTED_ALIAS, "SEAL-OEM-1"]}],
        base_version_id="v2",
    )
    second = old_batch.load(rows)

    for report in (first, second):
        assert report.version_id == "v1"
        assert report.result_at(0).canonical_id == "OEM-SEAL-001"
        assert report.result_at(1).canonical_id == "F-SEAL-009"
        assert report.result_at(2) is not None and not report.result_at(2).ok
    assert second.error_at(2).code == "alias_not_found"


def test_errata_does_not_mutate_base_snapshot() -> None:
    registry = build_registry_with_versions()
    v1 = registry.get("v1")
    before = v1.resolve(DISPUTED_ALIAS)
    registry.publish_errata("v3", [{"term_id": "OEM-SEAL-001", "canonical": "x",
                                    "aliases": [DISPUTED_ALIAS]}], base_version_id="v1")
    after = v1.resolve(DISPUTED_ALIAS)
    assert before.canonical_id == after.canonical_id == "OEM-SEAL-001"
    assert v1.version_id == "v1"


def test_error_positions_stay_anchored_to_original_rows() -> None:
    registry = build_registry_with_versions()
    old_batch = registry.create_batch(version_id="v1", alias_field="alias")
    rows = [
        {"row_ref": "r0", "alias": DISPUTED_ALIAS},
        {"row_ref": "r1", "alias": "DEAD-GASKET"},
        {"row_ref": "r2", "alias": "NO-SUCH-ALIAS"},
        {"row_ref": "r3", "alias": "FSEAL-9"},
    ]
    report = old_batch.load(rows)

    assert [error.row_index for error in report.errors] == [1, 2]
    assert [error.position for error in report.errors] == [2, 3]
    assert report.error_at(1).code == "term_deprecated"
    assert report.error_at(1).canonical_id == "OLD-GASKET"
    assert report.error_at(1).replacement == "NEW-GASKET"
    assert report.error_at(2).code == "alias_not_found"
    assert report.result_at(0).raw["row_ref"] == "r0"
    assert report.result_at(3).raw["row_ref"] == "r3"
    assert report.total == 4
    assert report.succeeded == 2
    assert report.failed == 2


def test_alias_missing_row_is_reported_at_its_position() -> None:
    snapshot = VocabSnapshot.build("v", [{"term_id": "T1", "canonical": "词1", "aliases": ["A1"]}])
    batch = registry_create(snapshot)
    report = batch.load([{"alias": "A1"}, {"other": "x"}, {"alias": ""}])
    assert [error.row_index for error in report.errors] == [1, 2]
    assert report.error_at(1).code == "alias_missing"
    assert report.error_at(2).code == "alias_missing"


def test_batch_pins_head_version_at_creation_time() -> None:
    registry = VocabRegistry()
    registry.publish("v1", [{"term_id": "T1", "canonical": "旧", "aliases": ["A"]}])
    batch = registry.create_batch(alias_field="alias")
    assert batch.version_id == "v1"
    registry.publish_errata(
        "v2",
        [{"term_id": "T1", "canonical": "新", "aliases": ["A"]}],
        base_version_id="v1",
    )
    report = batch.load([{"alias": "A"}])
    assert report.version_id == "v1"
    assert report.result_at(0).canonical.canonical == "旧"
    new_batch = registry.create_batch(alias_field="alias")
    assert new_batch.version_id == "v2"


def test_unknown_version_raises_version_not_found() -> None:
    registry = VocabRegistry()
    with pytest.raises(VocabVersionNotFound):
        registry.get("does-not-exist")
    with pytest.raises(VocabVersionNotFound):
        registry.create_batch(version_id="nope")
    with pytest.raises(KeyError):
        registry.get("does-not-exist")


def test_chinese_status_and_source_values_are_coerced() -> None:
    snapshot = VocabSnapshot.build(
        "cn",
        [
            {"term_id": "T-CN-1", "canonical": "国产词", "来源": "原厂", "状态": "已作废",
             "替代": "T-CN-2", "别名": ["中文别名"]},
            {"term_id": "T-CN-2", "canonical": "新国产词", "来源": "厂里", "别名": ["新中文别名"]},
        ],
    )
    deprecated = snapshot.resolve("中文别名")
    assert deprecated.code == "term_deprecated"
    assert deprecated.term.source == "oem"
    assert deprecated.replacement == "T-CN-2"
    factory = snapshot.resolve("新中文别名")
    assert factory.ok and factory.term.source == "factory"


def test_auto_detect_chinese_alias_field() -> None:
    snapshot = VocabSnapshot.build(
        "cn2", [{"term_id": "T1", "canonical": "标准词", "aliases": ["物料别名X"]}]
    )
    batch = BatchSession(snapshot)
    report = batch.load([{"物料名称": "物料别名X"}])
    assert report.result_at(0).ok
    assert report.result_at(0).alias_field == "物料名称"


def test_callable_alias_extractor() -> None:
    snapshot = VocabSnapshot.build("v", [{"term_id": "T1", "canonical": "词", "aliases": ["A"]}])
    batch = registry_create(snapshot)
    report = batch.load([{"payload": {"code": "A"}}], alias_field=lambda row: row["payload"]["code"])
    assert report.result_at(0).ok


def test_errata_object_removes_term_and_aliases() -> None:
    registry = VocabRegistry()
    registry.publish("v1", [
        {"term_id": "T1", "canonical": "词1", "aliases": ["A1", "A2"]},
        {"term_id": "T2", "canonical": "词2", "aliases": ["B1"]},
    ])
    registry.publish_errata(
        "v2",
        Errata(remove_term_ids=["T2"], remove_aliases=["A2"]),
        base_version_id="v1",
    )
    v2 = registry.get("v2")
    assert v2.resolve("B1").code == "alias_not_found"
    assert v2.resolve("A2").code == "alias_not_found"
    assert v2.resolve("A1").canonical_id == "T1"
    assert registry.get("v1").resolve("B1").canonical_id == "T2"


def test_report_serializes_to_plain_dict() -> None:
    registry = build_registry_with_versions()
    report = registry.create_batch(version_id="v1", alias_field="alias").load(
        [{"alias": DISPUTED_ALIAS}, {"alias": "DEAD-GASKET"}]
    )
    payload = report.to_dict()
    assert payload["version_id"] == "v1"
    assert payload["total"] == 2
    assert payload["failed"] == 1
    assert payload["errors"][0]["row_index"] == 1
    assert payload["stats"]["rows_seen"] == 2


def registry_create(snapshot: VocabSnapshot, **kwargs):
    from material_vocab import BatchSession

    return BatchSession(snapshot, alias_field="alias", **kwargs)
