from __future__ import annotations

import json
import time

import pytest

from inventory_hierarchy import (
    Change,
    CycleDetectedError,
    GroupMembership,
    GroupRecord,
    InventoryHierarchy,
    ItemRecord,
    ParentEdge,
    UnknownEntityError,
    find_cycle,
    run_narrative_self_check,
)

OLD_DAY = "2026-12-10"
MOVE_DAY = "2026-12-11"


def seed_recovery(system: InventoryHierarchy) -> None:
    system.add_group("recovery", "回收", "wh-recycle", OLD_DAY)
    system.add_group("return_tag", "退货", "wh-recycle", OLD_DAY)
    system.add_group("inspection_tag", "待验", "wh-recycle", OLD_DAY)
    system.add_group("other_group", "无关分组", "wh-other", OLD_DAY)
    system.add_group("z_area", "无关库区", "wh-other", OLD_DAY)

    system.add_parent("return_tag", "recovery", scope_id="wh-recycle", effective_at=OLD_DAY)
    system.add_parent("inspection_tag", "recovery", scope_id="wh-recycle", effective_at=OLD_DAY)
    system.add_parent("z_area", "other_group", scope_id="wh-other", effective_at=OLD_DAY)

    system.attach_item("X", "return_tag", name="库存品 X", effective_at=OLD_DAY)
    system.attach_item("X", "inspection_tag", effective_at=OLD_DAY)
    system.attach_item("Y", "inspection_tag", name="独立品 Y", effective_at=OLD_DAY)
    system.attach_item("Z", "z_area", name="独立品 Z", effective_at=OLD_DAY)


def test_built_in_narrative_self_check_passes() -> None:
    result = run_narrative_self_check()
    assert result["passed"] is True
    assert result["scenarios"] == [
        "main_timeline",
        "aborted_transaction",
        "dag_paths",
        "cycle_batch",
        "incremental_receipt",
    ]


def test_old_report_counts_unique_goods_and_both_child_routes() -> None:
    system = InventoryHierarchy()
    seed_recovery(system)

    old_report = system.report_group("recovery", OLD_DAY)
    assert old_report["count"] == 2
    assert old_report["item_ids"] == ["X", "Y"]
    assert {tuple(route) for route in old_report["paths"]["X"]} == {
        ("return_tag", "recovery"),
        ("inspection_tag", "recovery"),
    }

    daily = system.publish_daily_report(OLD_DAY, report_id="daily-old")
    assert daily["group_reports"]["recovery"]["count"] == 2
    assert daily["group_reports"]["return_tag"]["item_ids"] == ["X"]
    assert set(daily["group_reports"]["inspection_tag"]["item_ids"]) == {"X", "Y"}


def test_committed_move_updates_current_reports_without_rewriting_daily() -> None:
    system = InventoryHierarchy()
    seed_recovery(system)
    system.publish_daily_report(OLD_DAY, report_id="daily-old")

    receipt = system.apply_changes(
        [
            Change(
                kind="add_group",
                group_id="new_recovery",
                name="新父组",
                scope_id="wh-recycle",
                effective_at=MOVE_DAY,
                order_id="WO-MOVE-001",
            ),
            Change(
                kind="move_group",
                child_id="inspection_tag",
                old_parent_id="recovery",
                new_parent_id="new_recovery",
                scope_id="wh-recycle",
                effective_at=MOVE_DAY,
                order_id="WO-MOVE-001",
            ),
        ],
        round_id="round-move",
    )

    assert receipt["status"] == "committed"
    assert system.report_group("recovery")["item_ids"] == ["X"]
    assert system.report_group("recovery")["paths"]["X"] == [["return_tag", "recovery"]]

    new_parent = system.report_group("new_recovery")
    assert new_parent["count"] == 2
    assert set(new_parent["item_ids"]) == {"X", "Y"}
    assert new_parent["paths"]["X"] == [["inspection_tag", "new_recovery"]]

    assert system.report_group("other_group")["item_ids"] == ["Z"]

    old_daily = system.get_daily_report(report_id="daily-old")
    assert old_daily["group_reports"]["recovery"]["count"] == 2
    assert set(old_daily["group_reports"]["recovery"]["item_ids"]) == {"X", "Y"}
    assert {tuple(route) for route in old_daily["group_reports"]["recovery"]["paths"]["X"]} == {
        ("return_tag", "recovery"),
        ("inspection_tag", "recovery"),
    }


def test_aborted_unpublished_move_leaves_official_hierarchy_unchanged() -> None:
    system = InventoryHierarchy()
    seed_recovery(system)
    receipt_count_before = len(system.receipts)

    transaction = system.begin_transaction("TX-ABORT")
    transaction.add(
        Change(
            kind="add_group",
            group_id="new_recovery",
            name="新父组",
            scope_id="wh-recycle",
            effective_at=MOVE_DAY,
        )
    )
    transaction.add(
        Change(
            kind="move_group",
            child_id="inspection_tag",
            old_parent_id="recovery",
            new_parent_id="new_recovery",
            scope_id="wh-recycle",
            effective_at=MOVE_DAY,
        )
    )

    preview = transaction.preview_report("recovery")
    assert preview["count"] == 1
    assert transaction.preview_report("new_recovery")["count"] == 2

    transaction.abort()

    assert transaction.status == "aborted"
    assert "new_recovery" not in system.groups
    assert system.parent_index["inspection_tag"] == {"recovery"}
    assert len(system.receipts) == receipt_count_before
    official = system.report_group("recovery")
    assert official["count"] == 2
    assert set(official["item_ids"]) == {"X", "Y"}
    assert {tuple(route) for route in official["paths"]["X"]} == {
        ("return_tag", "recovery"),
        ("inspection_tag", "recovery"),
    }


def test_dag_convergence_counts_once_and_withdrawal_keeps_remaining_path() -> None:
    system = InventoryHierarchy()
    system.add_group("area", "同一库区", "wh-dag")
    system.add_group("parent_one", "上级一", "wh-dag")
    system.add_group("parent_two", "上级二", "wh-dag")
    system.add_group("shared_group", "转交组", "wh-dag")
    system.add_parent("shared_group", "parent_one", scope_id="wh-dag")
    system.add_parent("shared_group", "parent_two", scope_id="wh-dag")
    system.add_parent("parent_one", "area", scope_id="wh-dag")
    system.add_parent("parent_two", "area", scope_id="wh-dag")
    system.attach_item("X", "shared_group")

    before = system.report_group("area")
    assert before["count"] == 1
    assert {tuple(route) for route in before["paths"]["X"]} == {
        ("shared_group", "parent_one", "area"),
        ("shared_group", "parent_two", "area"),
    }

    receipt = system.remove_parent(
        "shared_group", "parent_one", scope_id="wh-dag", effective_at=MOVE_DAY
    )
    after = system.report_group("area")

    assert after["count"] == 1
    assert system.trace_item("X", "area") == [["shared_group", "parent_two", "area"]]
    area_impact = next(impact for impact in receipt["impacts"] if impact["group_id"] == "area")
    assert area_impact["paths_changed"] is True


def test_combined_cycle_rejects_scope_and_unrelated_warehouse_commits() -> None:
    system = InventoryHierarchy()
    system.add_group("cycle_a", "循环甲组", "wh-cycle")
    system.add_group("cycle_b", "循环乙组", "wh-cycle")
    system.attach_item("X", "cycle_a")
    version_before = system.revisions.get("wh-cycle", 0)

    round_receipt = system.submit_round(
        [
            Change(
                kind="add_parent",
                change_id="CO-1",
                order_id="CO-1",
                child_id="cycle_a",
                parent_id="cycle_b",
                scope_id="wh-cycle",
            ),
            Change(
                kind="add_parent",
                change_id="CO-2",
                order_id="CO-2",
                child_id="cycle_b",
                parent_id="cycle_a",
                scope_id="wh-cycle",
            ),
            Change(
                kind="add_group",
                group_id="ok_room",
                name="无关联库房",
                scope_id="wh-ok",
            ),
            Change(
                kind="add_item",
                item_id="OK1",
                name="正常更正货物",
                warehouse_id="wh-ok",
            ),
            Change(
                kind="add_membership",
                item_id="OK1",
                group_id="ok_room",
                scope_id="wh-ok",
            ),
        ],
        round_id="ROUND-CYCLE",
    )

    assert round_receipt["status"] == "partially_committed"
    assert len(round_receipt["rejected"]) == 1
    rejection = round_receipt["rejected"][0]
    assert rejection["reason"] == "cycle_detected"
    assert rejection["cycle"][0] == rejection["cycle"][-1]

    assert system.parent_index["cycle_a"] == set()
    assert system.parent_index["cycle_b"] == set()
    assert system.report_group("cycle_a")["item_ids"] == ["X"]
    assert system.revisions.get("wh-cycle", 0) == version_before

    assert system.report_group("ok_room")["item_ids"] == ["OK1"]
    assert round_receipt["committed_receipts"][0]["scope_id"] == "wh-ok"

    with pytest.raises(CycleDetectedError) as exc_info:
        system.apply_changes(
            [
                Change(kind="add_parent", child_id="cycle_a", parent_id="cycle_b"),
                Change(kind="add_parent", child_id="cycle_b", parent_id="cycle_a"),
            ]
        )
    assert exc_info.value.cycle


def test_migration_receipt_is_targeted_and_scales_with_unrelated_labels() -> None:
    system = InventoryHierarchy()
    system.add_group("noise_root", "噪声根组", "wh-noise")
    for index in range(5000):
        group_id = f"noise-label-{index:05d}"
        item_id = f"noise-item-{index:05d}"
        system.groups[group_id] = GroupRecord(
            id=group_id, name=f"无关标签 {index}", warehouse_id="wh-noise"
        )
        system.items[item_id] = ItemRecord(id=item_id, name=f"无关货物 {index}")
        system.edges.append(
            ParentEdge(
                id=f"edge-noise-{index}",
                child_id=group_id,
                parent_id="noise_root",
                scope_id="wh-noise",
                valid_from=0,
                valid_to=None,
            )
        )
        system.memberships.append(
            GroupMembership(
                id=f"membership-noise-{index}",
                item_id=item_id,
                group_id=group_id,
                scope_id="wh-noise",
                valid_from=0,
                valid_to=None,
            )
        )
        system.parent_index[group_id] = {"noise_root"}
        system.child_index.setdefault("noise_root", set()).add(group_id)
        system.member_index[group_id] = {item_id}

    system.add_group("old_root", "旧父组", "wh-scale")
    system.add_group("new_root", "新父组", "wh-scale")
    system.add_group("migrate_tag", "迁移子组", "wh-scale")
    system.add_parent("migrate_tag", "old_root", scope_id="wh-scale")
    system.attach_item("TARGET", "migrate_tag", scope_id="wh-scale")

    started = time.perf_counter()
    receipt = system.apply_changes(
        [
            Change(
                kind="move_group",
                child_id="migrate_tag",
                old_parent_id="old_root",
                new_parent_id="new_root",
                scope_id="wh-scale",
                effective_at=MOVE_DAY,
                order_id="WO-SCALE",
            )
        ]
    )
    elapsed = time.perf_counter() - started

    assert set(receipt["affected_group_ids"]) == {
        "migrate_tag",
        "old_root",
        "new_root",
    }
    assert not any(group_id.startswith("noise") for group_id in receipt["affected_group_ids"])
    assert receipt["scan_stats"]["groups_visited"] <= 12
    assert receipt["scan_stats"]["membership_records_scanned"] <= 8
    assert receipt["issued_item_ids"] == ["TARGET"]
    assert elapsed < 2.0

    assert system.report_group("old_root")["item_ids"] == []
    assert system.report_group("new_root")["item_ids"] == ["TARGET"]
    assert system.report_group("noise_root")["count"] == 5000


def test_reports_and_receipts_are_json_serializable() -> None:
    system = InventoryHierarchy()
    seed_recovery(system)
    system.add_group("new_recovery", "新父组", "wh-recycle")
    report = system.report_group("recovery")
    receipt = system.move_subgroup(
        "inspection_tag",
        "new_recovery",
        old_parent_id="recovery",
        scope_id="wh-recycle",
        effective_at=MOVE_DAY,
    )
    assert json.dumps(report, ensure_ascii=False)
    assert json.dumps(receipt, ensure_ascii=False)


def test_historical_tag_withdrawal_invalidates_one_route_but_keeps_count() -> None:
    system = InventoryHierarchy()
    seed_recovery(system)

    withdrawal = system.apply_changes(
        [
            Change(
                kind="remove_membership",
                item_id="X",
                group_id="return_tag",
                scope_id="wh-recycle",
                effective_at=MOVE_DAY,
                order_id="TAG-RETRACT-001",
            )
        ]
    )

    current = system.report_group("recovery")
    assert current["count"] == 2
    assert set(current["item_ids"]) == {"X", "Y"}
    assert current["paths"]["X"] == [["inspection_tag", "recovery"]]
    assert system.trace_item("X", "recovery") == [["inspection_tag", "recovery"]]

    old_day_report = system.report_group("recovery", OLD_DAY)
    assert {tuple(route) for route in old_day_report["paths"]["X"]} == {
        ("return_tag", "recovery"),
        ("inspection_tag", "recovery"),
    }
    assert withdrawal["status"] == "committed"
    assert "recovery" in withdrawal["changed_group_ids"]


def test_each_cycle_order_is_valid_but_combined_batch_cycles() -> None:
    system = InventoryHierarchy()
    first_order = Change(
        kind="add_parent",
        change_id="CO-1",
        child_id="cycle_a",
        parent_id="cycle_b",
        scope_id="wh-cycle",
    )
    second_order = Change(
        kind="add_parent",
        change_id="CO-2",
        child_id="cycle_b",
        parent_id="cycle_a",
        scope_id="wh-cycle",
    )

    assert find_cycle(system._candidate_parents([first_order])) is None
    assert find_cycle(system._candidate_parents([second_order])) is None
    combined_cycle = find_cycle(system._candidate_parents([first_order, second_order]))
    assert combined_cycle is not None
    assert combined_cycle[0] == combined_cycle[-1]

    with pytest.raises(CycleDetectedError):
        system.apply_changes([first_order, second_order])

    assert system.parent_index == {} or all(not values for values in system.parent_index.values())


def test_invalid_atomic_batch_leaves_no_partial_graph_state() -> None:
    system = InventoryHierarchy()
    system.add_group("existing", "已有组", "wh-test")

    with pytest.raises(UnknownEntityError):
        system.apply_changes(
            [
                Change(
                    kind="add_parent",
                    child_id="existing",
                    parent_id="missing_parent",
                )
            ]
        )

    assert "missing_parent" not in system.groups
    assert system.parent_index["existing"] == set()
    assert system.edges == []
    assert system.receipts == []
