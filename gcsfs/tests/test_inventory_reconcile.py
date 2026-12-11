import json

import pytest

from gcsfs.inventory_reconcile import (
    ACTIVE,
    RETIRED,
    DeliveryReconciler,
    IncompleteManifestError,
    InventoryPage,
    ManifestConflict,
    SimulatedCrash,
)


@pytest.fixture
def ledger(tmp_path):
    with DeliveryReconciler(tmp_path / "delivery.sqlite3") as rec:
        yield rec


def _seed_old(rec):
    for item in ("old/A1", "old/A2", "old/A3", "old/A5"):
        rec.register_item(item, location="old/")


def _complete_full(rec, manifest_id="full", through=41):
    rec.begin_manifest(manifest_id, scope_prefix="old/", covers_through=through)
    rec.add_page(
        manifest_id,
        InventoryPage(1, ["current/A1"], next_page_token="page-2"),
    )
    rec.add_page(manifest_id, InventoryPage(2, ["old/A3"], is_last=True))
    return rec.manifest_status(manifest_id)


def test_cached_first_page_never_proves_absence(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("cached", scope_prefix="old/")
    ledger.add_page(
        "cached",
        InventoryPage(1, ["current/A1"], next_page_token="page-2"),
    )

    status = ledger.manifest_status("cached")
    assert status["pages_seen"] == [1]
    assert status["last_page"] is None
    assert not status["coverage_declared"]
    assert ledger.resolve("old/A3")["status"] == ACTIVE

    with pytest.raises(IncompleteManifestError):
        ledger.finalize_manifest("cached")


def test_missing_page_and_missing_coverage_both_block_retirement(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("m", scope_prefix="old/")
    ledger.add_page("m", InventoryPage(1, ["current/A1"], next_page_token="p2"))
    ledger.add_page("m", InventoryPage(3, ["old/A3"], is_last=True))

    with pytest.raises(IncompleteManifestError, match="missing pages"):
        ledger.finalize_manifest("m")
    assert ledger.resolve("old/A3")["status"] == ACTIVE

    rec = DeliveryReconciler(ledger.path)
    rec.begin_manifest("n", scope_prefix="old/")
    rec.add_page("n", InventoryPage(1, ["current/A1"], is_last=True))
    with pytest.raises(IncompleteManifestError, match="coverage"):
        rec.finalize_manifest("n")
    assert rec.resolve("old/A3")["status"] == ACTIVE


def test_complete_inventory_retires_absent_old_prefix_only(ledger):
    _seed_old(ledger)
    _complete_full(ledger)

    assert ledger.resolve("old/A5")["status"] == RETIRED
    assert ledger.resolve("old/A5")["reason"] == "absent"
    # A3 was on the final page, so it stays available.
    assert ledger.resolve("old/A3")["status"] == ACTIVE
    # The current prefix is outside the old/ coverage declaration.
    assert ledger.resolve("current/A1")["status"] == ACTIVE


def test_migration_counts_once_under_the_new_directory(ledger):
    _seed_old(ledger)
    ledger.declare_identity(
        "old/A1",
        "current/A1",
        alias_location="old/",
        canonical_location="current/",
    )

    old = ledger.resolve("old/A1")
    new = ledger.resolve("current/A1")
    assert old["canonical_id"] == new["canonical_id"] == "current/A1"
    assert not old["counted"]
    assert new["counted"]
    assert new["location"] == "current/"
    assert [item["item_id"] for item in ledger.list_items()].count("current/A1") == 1


def test_explicit_withdrawal_applies_during_incomplete_pages(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("cached", scope_prefix="old/")
    ledger.add_page(
        "cached",
        InventoryPage(1, ["current/A1"], next_page_token="page-2"),
    )

    result = ledger.apply_notification(
        "A2", kind="withdraw", item_id="old/A2", sequence=40, source_dir="old/"
    )
    assert result["effective"]
    assert ledger.resolve("old/A2")["status"] == RETIRED
    assert ledger.resolve("old/A3")["status"] == ACTIVE


def test_covered_old_replay_and_effective_new_notification(ledger):
    _seed_old(ledger)
    ledger.declare_identity(
        "old/A1",
        "current/A1",
        alias_location="old/",
        canonical_location="current/",
    )
    ledger.apply_notification(
        "A2", kind="withdraw", item_id="old/A2", sequence=40, source_dir="old/"
    )
    _complete_full(ledger, through=41)

    replayed = ledger.apply_notification(
        "41", kind="withdraw", item_id="old/A3", sequence=41, source_dir="old/"
    )
    assert replayed["disposition"] == "covered_by_full_manifest"
    assert not replayed["effective"]
    assert ledger.resolve("old/A3")["status"] == ACTIVE

    # Coverage only supersedes conflicting notifications; the separate A2
    # withdrawal remains genuinely effective.
    assert ledger.receipt("A2")["disposition"] == "effective"

    new = ledger.apply_notification(
        "42", kind="add", item_id="A4", sequence=42, source_dir="current/"
    )
    assert new["effective"]
    assert ledger.resolve("A4")["status"] == ACTIVE
    assert "A4" in [item["item_id"] for item in ledger.list_items()]

    old_receipt = ledger.receipt("41")
    new_receipt = ledger.receipt("42")
    assert old_receipt["manifest_id"] == "full"
    assert new_receipt["manifest_id"] is None
    assert old_receipt["disposition"] != new_receipt["disposition"]
    assert "covered" in old_receipt["detail"]


def test_operator_view_reports_ownership_coverage_and_receipts(ledger):
    _seed_old(ledger)
    ledger.declare_identity(
        "old/A1",
        "current/A1",
        alias_location="old/",
        canonical_location="current/",
    )
    ledger.apply_notification(
        "A2", kind="withdraw", item_id="old/A2", sequence=40, source_dir="old/"
    )
    _complete_full(ledger, through=41)
    ledger.apply_notification(
        "42", kind="add", item_id="A4", sequence=42, source_dir="current/"
    )

    view = ledger.status()
    ownership = {row["item_id"]: row for row in view["items"]}
    assert ownership["old/A1"]["canonical_id"] == "current/A1"
    assert ownership["old/A5"]["reason"] == "absent"
    assert view["coverage"] == [
        {
            "manifest_id": "full",
            "prefix": "old/",
            "covers_through": 41,
            "state": "complete",
            "completed_at": view["coverage"][0]["completed_at"],
            "covers_from": None,
            "covered_by_full_manifest": True,
        }
    ]
    assert view["watermark"] == 41
    notifications = {n["notification_id"]: n for n in view["notifications"]}
    assert set(notifications) == {"A2", "42"}
    assert notifications["A2"]["disposition"] == "effective"
    assert notifications["42"]["disposition"] == "effective"


def test_crash_after_read_redelivers_once_and_keeps_earlier_withdrawal(ledger):
    ledger.register_item("old/A5", location="old/")
    notifications = [
        {
            "notification_id": "41",
            "kind": "withdraw",
            "item_id": "old/A5",
            "sequence": 41,
            "source_dir": "old/",
        },
        {
            "notification_id": "42",
            "kind": "add",
            "item_id": "A4",
            "sequence": 42,
            "source_dir": "current/",
        },
    ]

    with pytest.raises(SimulatedCrash):
        ledger.ingest("catalog", notifications, crash_before_commit_at=42)

    assert ledger.cursor("catalog") == 41
    assert ledger.resolve("old/A5")["status"] == RETIRED
    with pytest.raises(KeyError):
        ledger.resolve("A4")

    ledger.close()
    with DeliveryReconciler(ledger.path) as reopened:
        assert reopened.cursor("catalog") == 41
        applied = reopened.ingest("catalog", notifications)
        assert [a["notification_id"] for a in applied] == ["42"]
        assert reopened.cursor("catalog") == 42
        assert reopened.resolve("A4")["status"] == ACTIVE
        assert reopened.resolve("old/A5")["status"] == RETIRED

        # A third pass and an explicit duplicate notification change nothing.
        assert reopened.ingest("catalog", notifications) == []
        replay = reopened.apply_notification(
            "41", kind="withdraw", item_id="old/A5", sequence=41, source_dir="old/"
        )
        assert replay["duplicate"]
        assert reopened.resolve("old/A5")["status"] == RETIRED
        assert reopened.resolve("old/A5")["generation"] == 2


def test_manifest_replay_is_idempotent_but_conflicts_are_rejected(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("m", scope_prefix="old/", covers_through=41)
    page = InventoryPage(1, ["old/A3"], is_last=True)
    ledger.add_page("m", page)
    ledger.add_page("m", page)
    assert ledger.manifest_status("m")["complete"]

    with pytest.raises(ManifestConflict):
        ledger.add_page("m", InventoryPage(1, ["old/A3", "old/A5"], is_last=True))


def test_status_is_json_serialisable(ledger):
    _seed_old(ledger)
    _complete_full(ledger)
    json.dumps(ledger.status())


def test_partial_manifest_cannot_be_finalized_even_with_coverage(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("m", scope_prefix="old/", covers_through=41)
    ledger.add_page("m", InventoryPage(1, ["old/A3"], next_page_token="p2"))
    with pytest.raises(IncompleteManifestError):
        ledger.finalize_manifest("m")
    assert ledger.resolve("old/A5")["status"] == ACTIVE


def test_reappearing_item_is_restored(ledger):
    _seed_old(ledger)
    # A stale, already-finalised manifest wrongly retired A3.
    ledger.conn.execute(
        "INSERT INTO manifests(manifest_id, scope_prefix, state, coverage_declared, "
        "last_page, created_at) VALUES ('stale', 'old/', 'complete', 1, 1, 'x')"
    )
    ledger.conn.execute(
        "UPDATE items SET status = ?, reason = 'absent', manifest_id = 'stale' "
        "WHERE item_id = 'old/A3'",
        (RETIRED,),
    )
    ledger.conn.commit()

    ledger.begin_manifest("fresh", scope_prefix="old/", covers_through=42)
    ledger.add_page("fresh", InventoryPage(1, ["old/A3"], is_last=True))
    assert ledger.resolve("old/A3")["status"] == ACTIVE


def test_coverage_is_scoped_to_the_old_prefix(ledger):
    _seed_old(ledger)
    ledger.register_item("current/A9", location="current/")
    _complete_full(ledger)

    # A notification from the new directory is after the watermark anyway; a
    # second, older one from current/ must not match the old/ coverage.
    result = ledger.apply_notification(
        "7", kind="withdraw", item_id="current/A9", sequence=7, source_dir="current/"
    )
    assert result["disposition"] == "effective"


def test_wipeout_of_a_whole_prefix_requires_complete_inventory(ledger):
    _seed_old(ledger)
    ledger.begin_manifest("m", scope_prefix="old/", covers_through=41)
    ledger.add_page("m", InventoryPage(1, [], next_page_token="p2"))
    assert ledger.resolve("old/A5")["status"] == ACTIVE

    ledger.add_page("m", InventoryPage(2, [], is_last=True))
    assert ledger.resolve("old/A5")["status"] == RETIRED
