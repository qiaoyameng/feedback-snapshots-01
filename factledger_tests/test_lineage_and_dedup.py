"""Lineage recognition, cross-listener deduplication and generation separation."""

from __future__ import annotations

import pytest

from fact_table import FactTable
from fact_table.runner import drain_stream
from fact_table.scenario import (
    NEW_COLL,
    OLD_COLL,
    OLD_DB,
    RENAMED_COLL,
    run_narrative,
)
from fact_table.sources import ScriptedChangeLog, make_change


def test_full_narrative_scenario_satisfies_every_acceptance_check(tmp_path) -> None:
    report = run_narrative(
        str(tmp_path / "state"),
        old_count=400,
        continuation_count=200,
        new_count=200,
        run_recovery=False,
        run_performance=False,
    )
    assert report.ok is True, report.checks
    assert report.source_business_events == 800
    assert report.fact_count == 800
    assert report.total_delivery_rows == 1600
    assert report.facts_with_two_deliveries == 800
    assert report.lineage_count == 2
    assert sorted(report.generation_births) == sorted(
        [
            f"{OLD_DB}.{OLD_COLL}:initial",
            f"{OLD_DB}.{RENAMED_COLL}:rename_continuation",
            f"{OLD_DB}.{NEW_COLL}:name_reuse",
        ]
    )
    assert report.watcher_states["coll-old"] == "invalidated"
    assert report.watcher_states["db-watch"] == "active"
    assert report.invalid_credential_ranges >= 1
    assert report.twins_have_distinct_facts
    assert report.same_origin_confirmed_once
    assert report.durable_reopen_count == 800
    assert all(report.checks.values())


def test_duplicate_delivery_from_two_watchers_confirmed_once(tmp_path) -> None:
    table = FactTable(path=tmp_path / "ledger.sqlite3")
    events = [
        make_change(
            index,
            "insert",
            db="shop",
            coll="orders",
            document_key={"_id": index},
            full_document={"_id": index, "total": index},
            origin_id=f"order-{index}",
        )
        for index in range(1, 21)
    ]
    first = table.apply_batch(events, watcher_id="collection-watch")
    second = table.apply_batch(events, watcher_id="database-watch")

    assert first.confirmed == 20 and first.duplicates == 0
    assert second.confirmed == 0 and second.duplicates == 20
    assert table.fact_count() == 20
    assert table.stats()["deliveries"] == 40
    for fact in table.facts():
        assert fact["delivery_count"] == 2
    table.close()

    reopened = FactTable(path=tmp_path / "ledger.sqlite3")
    assert reopened.fact_count() == 20
    assert reopened.stats()["deliveries"] == 40
    reopened.close()


def test_rename_invalidate_and_reuse_lineage_is_recorded(tmp_path) -> None:
    table = FactTable(path=tmp_path / "lineage.sqlite3")
    table.register_watcher("coll-old", kind="collection", db=OLD_DB, coll=OLD_COLL)
    table.register_watcher("db", kind="database", db=OLD_DB)

    log = ScriptedChangeLog()
    log.add(
        make_change(
            1,
            "insert",
            db=OLD_DB,
            coll=OLD_COLL,
            document_key={"_id": "a"},
            full_document={"_id": "a"},
            origin_id="old-a",
        )
    )
    log.add(
        make_change(
            2,
            "rename",
            db=OLD_DB,
            coll=OLD_COLL,
            to={"db": OLD_DB, "coll": RENAMED_COLL},
            origin_id="rename-1",
            audience=("db",),
        )
    )
    log.add(
        make_change(
            3,
            "invalidate",
            db=OLD_DB,
            coll=None,
            origin_id="inv-1",
            audience=("coll-old",),
        )
    )
    log.add(
        make_change(
            4,
            "insert",
            db=OLD_DB,
            coll=RENAMED_COLL,
            document_key={"_id": "b"},
            full_document={"_id": "b"},
            origin_id="cont-b",
        )
    )
    log.add(
        make_change(
            5,
            "create",
            db=OLD_DB,
            coll=NEW_COLL,
            origin_id="create-new",
            audience=("db",),
        )
    )
    log.add(
        make_change(
            6,
            "insert",
            db=OLD_DB,
            coll=NEW_COLL,
            document_key={"_id": "c"},
            full_document={"_id": "c"},
            origin_id="new-c",
        )
    )

    old_stream = log.open_stream("coll-old", db=OLD_DB, coll=OLD_COLL)
    drain_stream(table, "coll-old", old_stream)
    db_stream = log.open_stream("db", db=OLD_DB, database_watch=True)
    drain_stream(table, "db", db_stream)

    births = {(gen["coll"], gen["born_via"]) for gen in table.generations()}
    assert (OLD_COLL, "initial") in births
    assert (RENAMED_COLL, "rename_continuation") in births
    assert (NEW_COLL, "name_reuse") in births

    rename = table.transitions(kind="rename")
    assert len(rename) == 1
    assert rename[0]["old_coll"] == OLD_COLL
    assert rename[0]["new_coll"] == RENAMED_COLL

    invalidations = table.transitions(kind="invalidate")
    assert len(invalidations) == 1
    assert table.watcher("coll-old")["credential_state"] == "invalidated"

    ranges = table.credential_ranges()
    assert len(ranges) == 1
    assert ranges[0]["reason"] == "change_stream_invalidated"
    assert ranges[0]["watcher_id"] == "coll-old"

    lineages = table.lineages()
    assert len(lineages) == 2
    continued = [lin for lin in lineages if lin["status"] == "continued"]
    assert len(continued) == 1
    continued_generations = [g["coll"] for g in continued[0]["generations"]]
    assert OLD_COLL in continued_generations and RENAMED_COLL in continued_generations

    assert table.fact_count() == 3
    assert {fact["origin_id"] for fact in table.facts()} == {"old-a", "cont-b", "new-c"}
    table.close()


def test_same_payload_two_generations_remain_two_facts(tmp_path) -> None:
    table = FactTable(path=tmp_path / "twins.sqlite3")
    payload = {"_id": "dup", "note": "identical"}
    table.apply_batch(
        [
            make_change(
                1,
                "insert",
                db=OLD_DB,
                coll=RENAMED_COLL,
                document_key={"_id": "dup"},
                full_document=payload,
                origin_id="twin-old",
            )
        ],
        watcher_id="coll-v2",
    )
    table.apply_batch(
        [
            make_change(
                2,
                "insert",
                db=OLD_DB,
                coll=NEW_COLL,
                document_key={"_id": "dup"},
                full_document=dict(payload),
                origin_id="twin-new",
            )
        ],
        watcher_id="coll-new",
    )
    twins = table.facts()
    assert len(twins) == 2
    assert twins[0]["payload"] == twins[1]["payload"] == payload
    assert twins[0]["fact_key"] != twins[1]["fact_key"]
    assert twins[0]["lineage_id"] != twins[1]["lineage_id"]
    table.close()


@pytest.mark.parametrize("shim_module", ["fact_table", "fact_ledger", "factledger", "ledger"])
def test_public_api_importable_through_compatibility_names(shim_module) -> None:
    module = __import__(shim_module)
    assert module.FactTable is not None
    assert module.FactLedger is module.FactTable if hasattr(module, "FactLedger") else True
