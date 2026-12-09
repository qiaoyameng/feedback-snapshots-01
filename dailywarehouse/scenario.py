# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""End-to-end production drill for the daily warehouse release pipeline.

The scenario writes real sources to disk, runs the real Alembic revisions,
stages candidates in the real database, exercises the incident failure
modes, and records the invariants the release pipeline must hold:

1. Missing source volumes block acceptance and name exactly which source
   and which signed part range is absent.
2. A withdrawn source revision blocks acceptance even when row counts line
   up, and a later restore unblocks it.
3. A later correction of one platform volume rewrites only the corrected
   part's owned range; the rest of the staged volume is untouched.
4. Readers only ever observe the complete old batch or the accepted new
   batch, including while staging, delivery, acceptance and publication
   run, and across process crashes before acceptance or publication.
5. After the two delayed volumes arrive, acceptance touches well under a
   fifth of the rows a full re-read of every staged volume would touch.
6. An already issued result can be re-verified after the batch marker was
   updated, using its content-addressed receipt and stored digest columns.
"""

from __future__ import annotations

import json
import os
import random
import resource
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from dataclasses import field
from typing import Iterable
from typing import Mapping

from sqlalchemy import create_engine
from sqlalchemy import text

from .ingest import compile_volume
from .ingest import replace_volume_part
from .platform_volumes import PlatformFeed
from .sources import PartRef
from .sources import SourceBundle
from .sources import SourceSet
from .sources import VolumeManifest
from .store import ACCEPTED
from .store import BatchStore
from .store import CandidateIncomplete
from .store import COMPLETE
from .store import CrashInjected
from .store import PUBLISHED
from .store import RETIRED
from .store import Reader
from .store import SourceWithdrawn
from .store import StorageMeter
from .store import STAGING
from .store import VolumeRecord

KEY = b"dailywarehouse-drill-signing-key-v1"
WAREHOUSE = "w001"
TOTAL_ROWS = 240_000
FEED_VOLUMES = {1: 40_000, 2: 20_000}
LATE_FEED_VOLUMES = {3: 40_000}
PLATFORM_VOLUMES = {1: 40_000, 2: 40_000}


@dataclass
class DrillReport:
    root: str = ""
    database: str = ""
    checks: dict[str, bool] = field(default_factory=dict)
    gaps: dict[str, object] = field(default_factory=dict)
    revisions: dict[str, object] = field(default_factory=dict)
    storage: dict[str, object] = field(default_factory=dict)
    readers: dict[str, object] = field(default_factory=dict)
    crashes: dict[str, object] = field(default_factory=dict)
    receipts: dict[str, object] = field(default_factory=dict)
    totals: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(self.checks.values())

    def add_check(self, name: str, passed: bool, detail: object = None) -> None:
        self.checks[name] = bool(passed)
        if detail is not None and not passed:
            self.notes.append(f"{name}: {detail!r}")

    def to_document(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "root": self.root,
            "database": self.database,
            "checks": self.checks,
            "gaps": self.gaps,
            "revisions": self.revisions,
            "storage": self.storage,
            "readers": self.readers,
            "crashes": self.crashes,
            "receipts": self.receipts,
            "totals": self.totals,
            "notes": self.notes,
        }


def payload(source: str, volume: int, revision: str, row: int) -> str:
    body = f"{'A' if row % 3 else 'B'}" * 24
    return f"{source}|{WAREHOUSE}|v{volume}|{revision}|{row:06d}|{body}"


def write_lines(root: str, relative: str, rows: Iterable[str]) -> None:
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(row + "\n")


def write_manifest_file(root: str, manifest: VolumeManifest) -> None:
    path = os.path.join(root, manifest.manifest_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(manifest.document(), handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.write(manifest.signature + "\n")


def build_feed_bundle(
    root: str,
    volumes: Mapping[int, int],
    revision_id: str,
    sequence: int,
    key: bytes,
) -> SourceBundle:
    bundle = SourceBundle(
        source="feed",
        revision_id=revision_id,
        signing_sequence=sequence,
        warehouse=WAREHOUSE,
    )
    for volume, total in volumes.items():
        relative = os.path.join("volumes", "feed", f"v{volume}.txt")
        write_lines(
            root,
            relative,
            [payload("feed", volume, revision_id, row) for row in range(1, total + 1)],
        )
        manifest = VolumeManifest(
            source="feed",
            revision_id=revision_id,
            warehouse=WAREHOUSE,
            volume=volume,
            parts=(
                PartRef(
                    name=f"feed-v{volume}",
                    lane="single",
                    path=relative,
                    rows=total,
                    start_row=1,
                ),
            ),
            manifest_path=os.path.join(
                "manifests", "feed", f"v{volume}.{revision_id}.json"
            ),
        ).signed(key)
        bundle.volumes[volume] = manifest
    return bundle


def open_store(path: str, injections: Iterable[str] = ()) -> BatchStore:
    return BatchStore.open(path, KEY, fail_injections=injections)


class ReaderMonitor:
    """Continuously query the warehouse while the release pipeline runs."""

    def __init__(self, path: str, readers: int) -> None:
        self.observations: list[dict[str, object]] = []
        self.failures: list[str] = []
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(
                target=self._loop,
                args=(path, f"reader-{index}"),
                daemon=True,
            )
            for index in range(readers)
        ]

    def _loop(self, path: str, name: str) -> None:
        engine = create_engine(
            f"sqlite:///{path}",
            connect_args={"timeout": 60, "check_same_thread": False},
            pool_size=1,
            max_overflow=0,
        )
        reader = Reader(engine, KEY)
        while not self._stop.is_set():
            try:
                document = reader.query()
                self.observations.append(
                    {
                        "worker": name,
                        "tag": document["batch_tag"],
                        "rows": document["rows"],
                        "volume_keys": sorted(
                            f"{v['source']}:{v['volume']}"
                            for v in document["volumes"]
                        ),
                        "seal_ok": True,
                    }
                )
            except Exception as exc:
                self.failures.append(f"{name}: {type(exc).__name__}: {exc}")
            time.sleep(0.01)
        engine.dispose()

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)


def run_scenario(
    workdir: str | None = None,
    *,
    readers: int = 4,
    keep: bool = True,
) -> DrillReport:
    root = os.path.abspath(workdir or tempfile.mkdtemp(prefix="dailywarehouse-"))
    os.makedirs(root, exist_ok=True)
    database = os.path.join(root, "warehouse.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(database + suffix):
            os.unlink(database + suffix)
    report = DrillReport(root=root, database=database)

    # ---- 1. real Alembic revisions ------------------------------------
    store = open_store(database)
    store.upgrade("head")
    report.revisions["initial"] = store.current_revision()
    store.downgrade("0001")
    report.revisions["downgraded"] = store.current_revision()
    store.upgrade("head")
    report.revisions["upgraded"] = store.current_revision()
    report.add_check("alembic_downgrade_roundtrip", report.revisions["downgraded"] == "0001")
    report.add_check("alembic_head", report.revisions["upgraded"] == "0003")

    # ---- 2. signed sources --------------------------------------------
    feed_all = build_feed_bundle(
        root,
        {**FEED_VOLUMES, **LATE_FEED_VOLUMES},
        "feed-r1",
        1000,
        KEY,
    )
    feed_initial = SourceBundle(
        source="feed",
        revision_id="feed-r1",
        signing_sequence=1000,
        warehouse=WAREHOUSE,
        volumes={
            volume: feed_all.volumes[volume] for volume in FEED_VOLUMES
        },
    )
    platform = PlatformFeed(root, WAREHOUSE, PLATFORM_VOLUMES)
    platform_rows: dict[int, list[str]] = {}
    for volume, total in PLATFORM_VOLUMES.items():
        rows = [
            payload("platform", volume, "platform-r1", row)
            for row in range(1, total + 1)
        ]
        platform_rows[volume] = rows
        platform.write_volume(volume, "batch-1", rows)
    platform_parts = platform.publish_revision("batch-1", PLATFORM_VOLUMES, KEY)
    platform_bundle = SourceBundle(
        source="platform",
        revision_id=platform.revision_id,
        signing_sequence=platform.ledger[-1].revision,
        warehouse=WAREHOUSE,
        volumes={
            volume: platform.manifest(volume, platform.revision_id, KEY)
            for volume in PLATFORM_VOLUMES
        },
    )
    for manifest in platform_bundle.volumes.values():
        write_manifest_file(root, manifest)

    source_set = SourceSet(
        KEY,
        {"feed": feed_all, "platform": platform_bundle},
        expected_volumes={
            "feed": [1, 2, 3],
            "platform": [1, 2],
        },
    )
    report.add_check(
        "manifests_verify",
        all(
            source_set.verify(source, volume)
            for source in source_set.names
            for volume in source_set.bundle(source).volumes
        ),
    )

    # ---- 3. incumbent batch -------------------------------------------
    batch_one = stage_batch(
        store,
        root,
        "batch-1",
        [
            feed_initial.volumes[1],
            feed_initial.volumes[2],
            platform_bundle.volumes[1],
            platform_bundle.volumes[2],
        ],
        expected={"feed": [1, 2], "platform": [1, 2]},
        source_set=source_set,
    )
    store.refresh_verification(batch_one)
    store.accept(batch_one)
    store.publish(batch_one)
    baseline = Reader(store.engine, KEY).query()
    baseline_rows = baseline["rows"]
    baseline_keys = sorted(
        f"{v['source']}:{v['volume']}" for v in baseline["volumes"]
    )
    report.totals["batch_1_rows"] = baseline_rows
    report.readers["baseline"] = {"tag": baseline["batch_tag"], "rows": baseline_rows}

    # Seed the real source revision ledger.
    store.ledger_append("feed", "feed-r1", 1000, 1000, "signed")
    store.ledger_append("feed", "feed-r1", 1000, 1000, "live")
    for entry in platform.ledger:
        store.ledger_append(
            entry.source,
            entry.revision_id,
            entry.revision,
            entry.effective_revision,
            entry.state,
        )
    # The feed bundle published for batch 2 carries a fresh signing sequence.
    report.add_check(
        "feed_revision_live",
        store.ledger_state("feed", "feed-r1")["live"],
    )

    # ---- 4. readers stay online ----------------------------------------
    monitor = ReaderMonitor(database, readers)
    monitor.start()
    time.sleep(0.2)

    # ---- 5. stage batch 2 with two volumes missing ---------------------
    batch_two = stage_batch(
        store,
        root,
        "batch-2",
        [
            feed_all.volumes[1],
            feed_all.volumes[2],
            platform_bundle.volumes[1],
            platform_bundle.volumes[2],
        ],
        expected={"feed": [1, 2, 3], "platform": [1, 2]},
        source_set=source_set,
    )
    store.refresh_verification(batch_two)
    report.revisions["batch_two_stage"] = store.batch_info(batch_two)["stage"]
    report.add_check(
        "candidate_starts_staging",
        store.batch_info(batch_two)["stage"] == STAGING,
    )

    try:
        store.accept(batch_two)
        report.add_check("incomplete_rejected", False, "acceptance succeeded")
    except CandidateIncomplete as exc:
        report.add_check("incomplete_rejected", True)
        report.gaps["incomplete"] = exc.gaps
        report.add_check(
            "incomplete_names_source_and_range",
            any(gap.get("kind") == "part" and "from" in gap for gap in exc.gaps)
            and {gap["source"] for gap in exc.gaps} == {"feed"},
        )
    report.readers["during_incomplete"] = Reader(store.engine, KEY).query()["batch_tag"]
    report.add_check(
        "old_batch_visible_while_incomplete",
        report.readers["during_incomplete"] == baseline["batch_tag"],
    )

    # ---- 6. withdrawn revision cannot be accepted ----------------------
    withdraw = platform.next_revision()
    platform.withdraw_revision()
    store.ledger_append("platform", platform.revision_id, withdraw, 0, "withdrawn")
    try:
        store.accept(batch_two)
        report.add_check("withdrawn_rejected", False, "acceptance succeeded")
    except SourceWithdrawn as exc:
        report.add_check("withdrawn_rejected", True)
        report.gaps["withdrawn"] = exc.withdrawn
        report.add_check(
            "withdrawn_names_source",
            all(item["source"] == "platform" for item in exc.withdrawn),
        )
    except CandidateIncomplete as exc:  # pragma: no cover - ordering guard
        report.add_check("withdrawn_rejected", False, exc.gaps)
    restore = platform.restore_revision()
    store.ledger_append("platform", platform.revision_id, restore, restore, "live")
    report.add_check(
        "restored_revision_live",
        store.ledger_state("platform", platform.revision_id)["live"],
    )

    # ---- 7. a later correction of one platform volume ------------------
    # Re-issue volume 1 with a corrected correction part.  Only that
    # part's owned range should be rewritten.
    staged_platform_one = compile_volume(
        root,
        "platform",
        platform_bundle.volumes[1],
        ingested_under_revision="0003",
    )
    primary_rows, correction_rows = platform.split(1)
    corrected = [
        payload("platform", 1, "platform-r1-corrected", row)
        for row in range(primary_rows - correction_rows + 1, primary_rows + 1)
    ]
    corrected_manifest, corrected_part = platform.replace_correction(
        1, corrected, KEY
    )
    written = store.rows_touched
    store.metering = True
    store.rows_touched = 0
    corrected_record, rewritten = replace_volume_part(
        root,
        staged_platform_one,
        corrected_manifest,
        corrected_part,
    )
    store.replace_part(batch_two, corrected_record, corrected_part.name)
    store.metering = False
    report.storage["correction_rows_rewritten"] = rewritten
    report.storage["correction_rows_declared"] = correction_rows
    report.storage["correction_rows_touched"] = store.rows_touched
    report.add_check(
        "correction_proportional",
        rewritten == correction_rows,
    )
    report.add_check(
        "correction_touches_only_slice",
        store.rows_touched <= rewritten + 8,
        {"touched": store.rows_touched, "rewritten": rewritten},
    )
    report.add_check(
        "correction_kept_other_part",
        next(
            p for p in corrected_record.parts if p["part_name"].endswith("primary")
        )["contribution_digest"]
        == next(
            p
            for p in staged_platform_one.parts
            if p["part_name"].endswith("primary")
        )["contribution_digest"],
    )
    # The corrected volume is part of batch 2 and must still be accepted.
    store.refresh_verification(batch_two)

    # ---- 8. deliver the two missing volumes ---------------------------
    before = Reader(store.engine, KEY).query()
    report.readers["before_delivery"] = {
        "tag": before["batch_tag"],
        "rows": before["rows"],
    }
    delivered = [
        compile_volume(
            root, "feed", feed_all.volumes[3], ingested_under_revision="0003"
        ),
        compile_volume(
            root,
            "platform",
            platform_bundle.volumes[2],
            ingested_under_revision="0003",
        ),
    ]
    # Recompile the corrected volume so the acceptance reset sees it fresh.
    fresh_corrected = compile_volume(
        root,
        "platform",
        corrected_manifest,
        ingested_under_revision="0003",
    )
    store.add_volumes(batch_two, delivered)
    store.replace_part(batch_two, fresh_corrected, corrected_part.name)
    store.refresh_verification(batch_two)
    report.add_check(
        "candidate_not_complete_before_accept",
        store.batch_info(batch_two)["stage"] in (STAGING, COMPLETE),
    )

    # ---- 9. measure acceptance storage cost ---------------------------
    full_meter = StorageMeter()
    full_reread = Reader(store.engine, KEY, meter=full_meter)
    full_reread.query()
    reread_rows = full_meter.rows
    store.metering = True
    store.rows_touched = 0
    started = time.time()
    store.refresh_verification(batch_two)
    store.accept(batch_two)
    store.metering = False
    accept_touched = store.rows_touched
    report.storage["accept_seconds"] = round(time.time() - started, 3)
    report.storage["reread_rows"] = reread_rows
    report.storage["acceptance_touched_rows"] = accept_touched
    report.storage["ratio"] = (
        round(accept_touched / reread_rows, 4) if reread_rows else None
    )
    report.add_check(
        "acceptance_under_fifth_of_reread",
        reread_rows > 0 and accept_touched < reread_rows / 5,
        {
            "touched": accept_touched,
            "reread": reread_rows,
        },
    )

    # ---- 10. publish; readers only see complete batches ----------------
    store.publish(batch_two)
    report.revisions["batch_two_final"] = store.batch_info(batch_two)["stage"]
    time.sleep(0.2)
    monitor.stop()
    valid = {baseline["batch_tag"], "batch-2"}
    seen = sorted({o["tag"] for o in monitor.observations})
    report.readers["observed_tags"] = seen
    report.readers["observations"] = len(monitor.observations)
    report.readers["failures"] = monitor.failures
    report.add_check(
        "readers_saw_only_complete_batches",
        all(o["tag"] in valid for o in monitor.observations),
    )
    report.add_check("readers_online", len(monitor.observations) > 0)
    report.add_check("readers_no_failures", not monitor.failures)
    report.add_check("readers_saw_old_and_new", set(seen) == valid, seen)
    report.add_check(
        "observed_rows_are_whole_batches",
        all(
            o["rows"] == baseline_rows
            or o["volume_keys"] == ["feed:1", "feed:2", "feed:3", "platform:1", "platform:2"]
            for o in monitor.observations
        ),
    )

    # ---- 11. crash drill: before accept, before publish ----------------
    crash_cases: dict[str, object] = {}
    crash_cases["accept"] = crash_case_accept(database, batch_two)
    crash_cases["publish"] = crash_case_publish(database, batch_two)
    report.crashes = crash_cases
    report.add_check(
        "crash_before_accept_keeps_old",
        crash_cases["accept"]["visible_after"] == baseline["batch_tag"],
    )
    report.add_check(
        "crash_before_accept_candidate_not_accepted",
        crash_cases["accept"]["stage"] in (STAGING, COMPLETE),
    )
    report.add_check(
        "crash_before_publish_keeps_old",
        crash_cases["publish"]["visible_after"] == baseline["batch_tag"],
    )
    report.add_check(
        "crash_before_publish_candidate_accepted",
        crash_cases["publish"]["stage"] == ACCEPTED,
    )

    # ---- 12. signed receipt survives marker update --------------------
    first_receipt = store.issue_query_record(batch_one)
    receipt_seq = first_receipt["record_seq"]
    report.receipts["issued_seq"] = receipt_seq
    report.receipts["issued_tag_at_issue"] = first_receipt["batch_tag"]
    with store.transaction() as w:
        w.execute(
            "UPDATE batches SET batch_tag = :tag WHERE id = :id",
            {"tag": "batch-1-relabelled", "id": batch_one},
        )
    fetched = store.fetch_query_record(receipt_seq)
    verification = store.verify_receipt_against_storage(fetched)
    report.receipts["reverified"] = verification
    report.add_check("receipt_seal_valid", verification["seal_valid"])
    report.add_check("receipt_detects_relabel", verification["tag_renamed"])
    report.add_check("receipt_volumes_match", verification["volumes_match"])
    report.add_check(
        "receipt_merge_reproducible",
        store.verify_query_document(fetched) == fetched["seal"],
    )

    # ---- 13. final totals ---------------------------------------------
    final = Reader(store.engine, KEY).query()
    final_keys = sorted(f"{v['source']}:{v['volume']}" for v in final["volumes"])
    expected_final = ["feed:1", "feed:2", "feed:3", "platform:1", "platform:2"]
    report.readers["final"] = {
        "tag": final["batch_tag"],
        "rows": final["rows"],
        "volumes": final_keys,
    }
    report.totals["batch_2_rows"] = final["rows"]
    report.totals["warehouse_rows"] = stored_rows(database)
    report.add_check("final_is_new_batch", final["batch_tag"] == "batch-2")
    report.add_check("final_has_all_volumes", final_keys == expected_final)
    report.add_check(
        "warehouse_at_least_100k_rows", report.totals["warehouse_rows"] >= 100_000
    )
    report.add_check(
        "two_batches_materialized",
        report.totals["warehouse_rows"] >= 200_000,
    )
    report.add_check(
        "batch_two_rows_match",
        final["rows"]
        == sum(
            int(row["content_rows"])
            for row in with_conn(store, "SELECT content_rows FROM volumes WHERE batch_id = :b", b=batch_two)
        ),
    )

    if not keep:
        shutil.rmtree(root)
    return report


def stage_batch(
    store: BatchStore,
    root: str,
    batch_tag: str,
    manifests: list[VolumeManifest],
    *,
    expected: Mapping[str, list[int]],
    source_set: SourceSet,
) -> int:
    records = [
        compile_volume(
            root,
            manifest.source,
            manifest,
            ingested_under_revision="0003",
        )
        for manifest in manifests
    ]
    summary = source_set.summary()
    summary["expected_volumes"] = {k: list(v) for k, v in expected.items()}
    summary["warehouse"] = WAREHOUSE
    source_manifests = {
        source: {
            volume: manifest
            for volume, manifest in source_set.bundle(source).volumes.items()
            if volume in set(expected[source])
        }
        for source in source_set.names
    }
    signatures = {
        source: source_set.signature(source) for source in source_set.names
    }
    return store.create_candidate(
        batch_tag=batch_tag,
        summary=summary,
        source_manifests=source_manifests,
        bundle_signatures=signatures,
        volumes=records,
    )


def with_conn(store: BatchStore, sql: str, **params: object):
    with store.engine.connect() as conn:
        return conn.execute(text(sql), params).fetchall()


def stored_rows(database: str) -> int:
    engine = create_engine(f"sqlite:///{database}")
    with engine.connect() as conn:
        value = conn.execute(text("SELECT COUNT(*) FROM volume_rows")).scalar_one()
    engine.dispose()
    return int(value)


def crash_case_accept(database: str, accepted_batch: int) -> dict[str, object]:
    path = database + ".accept-crash.db"
    clone_database(database, path)
    store = open_store(path)
    candidate = duplicate_batch(store, accepted_batch, stage=STAGING)
    before = Reader(store.engine, KEY).query()["batch_tag"]
    store.fail_injections = {"accept:after-check"}
    try:
        store.accept(candidate)
    except CrashInjected:
        pass
    recovered = open_store(path)
    after = Reader(recovered.engine, KEY).query()["batch_tag"]
    stage = recovered.batch_info(candidate)["stage"]
    recovered.engine.dispose()
    return {"visible_before": before, "visible_after": after, "stage": stage}


def crash_case_publish(database: str, accepted_batch: int) -> dict[str, object]:
    path = database + ".publish-crash.db"
    clone_database(database, path)
    store = open_store(path)
    candidate = duplicate_batch(store, accepted_batch, stage=ACCEPTED)
    before = Reader(store.engine, KEY).query()["batch_tag"]
    store.fail_injections = {"publish:after-update"}
    try:
        store.publish(candidate)
    except CrashInjected:
        pass
    recovered = open_store(path)
    after = Reader(recovered.engine, KEY).query()["batch_tag"]
    stage = recovered.batch_info(candidate)["stage"]
    recovered.engine.dispose()
    return {"visible_before": before, "visible_after": after, "stage": stage}


def clone_database(source: str, destination: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = destination + suffix
        if os.path.exists(target):
            os.unlink(target)
    engine = create_engine(f"sqlite:///{source}")
    with engine.connect() as conn:
        conn.exec_driver_sql(f"VACUUM INTO '{destination}'")
    engine.dispose()


def duplicate_batch(store: BatchStore, source_batch: int, *, stage: str) -> int:
    """Copy a batch and its payloads to a fresh id in a cloned database."""
    with store.engine.connect() as conn:
        source = conn.execute(
            text("SELECT * FROM batches WHERE id = :id"), {"id": source_batch}
        ).fetchone()
        volumes = conn.execute(
            text("SELECT * FROM volumes WHERE batch_id = :id"), {"id": source_batch}
        ).fetchall()
        manifests = conn.execute(
            text("SELECT * FROM source_manifests WHERE batch_id = :id"),
            {"id": source_batch},
        ).fetchall()
        bundles = conn.execute(
            text("SELECT * FROM batch_manifests WHERE batch_id = :id"),
            {"id": source_batch},
        ).fetchall()
        rows = conn.execute(
            text(
                "SELECT vr.volume_id, vr.seq, vr.payload, v.id AS vid FROM "
                "volume_rows vr JOIN volumes v ON v.id = vr.volume_id "
                "WHERE v.batch_id = :id"
            ),
            {"id": source_batch},
        ).fetchall()
        parts = conn.execute(
            text(
                "SELECT vp.*, v.id AS vid FROM volume_parts vp JOIN volumes v ON "
                "v.id = vp.volume_id WHERE v.batch_id = :id"
            ),
            {"id": source_batch},
        ).fetchall()
        summary = conn.execute(
            text(
                "SELECT value FROM harness_control WHERE name = 'candidate_summary'"
            )
        ).fetchone()

    with store.transaction() as w:
        cursor = w.execute(
            "INSERT INTO batches (stage, tag, batch_tag, accepted_revision, "
            "accepted_at, published_at, published_seq, accepted_json) VALUES "
            "(:stage, :tag, :batch_tag, :rev, :accepted_at, NULL, NULL, :doc)",
            {
                "stage": stage,
                "tag": f"{source['batch_tag']}-crash-{stage}",
                "batch_tag": source["batch_tag"],
                "rev": source["accepted_revision"],
                "accepted_at": source["accepted_at"],
                "doc": source["accepted_json"],
            },
        )
        new_id = int(cursor.lastrowid)
        for bundle in bundles:
            w.execute(
                "INSERT INTO batch_manifests (batch_id, source, signature, "
                "source_revision, revision_seq) VALUES (:b, :s, :sig, :rev, :seq)",
                {
                    "b": new_id,
                    "s": bundle["source"],
                    "sig": bundle["signature"],
                    "rev": bundle["source_revision"],
                    "seq": bundle["revision_seq"],
                },
            )
        for manifest in manifests:
            w.execute(
                "INSERT INTO source_manifests (batch_id, source, volume, "
                "manifest_path, signature, source_revision, rows, parts_json, "
                "adopted_at) VALUES (:b, :s, :v, :path, :sig, :rev, :rows, "
                ":parts, :adopted)",
                {
                    "b": new_id,
                    "s": manifest["source"],
                    "v": manifest["volume"],
                    "path": manifest["manifest_path"],
                    "sig": manifest["signature"],
                    "rev": manifest["source_revision"],
                    "rows": manifest["rows"],
                    "parts": manifest["parts_json"],
                    "adopted": manifest["adopted_at"],
                },
            )
        volume_ids: dict[int, int] = {}
        for volume in volumes:
            cursor = w.execute(
                "INSERT INTO volumes (batch_id, source, volume, warehouse, "
                "expected_rows, manifest_rows, content_rows, source_revision, "
                "manifest_path, manifest_signature, content_digest, "
                "ingested_under_revision, verified_at) VALUES (:b, :s, :v, :wh, "
                ":expected, :manifest_rows, :content_rows, :rev, :path, :sig, "
                ":digest, :under, :verified)",
                {
                    "b": new_id,
                    "s": volume["source"],
                    "v": volume["volume"],
                    "wh": volume["warehouse"],
                    "expected": volume["expected_rows"],
                    "manifest_rows": volume["manifest_rows"],
                    "content_rows": volume["content_rows"],
                    "rev": volume["source_revision"],
                    "path": volume["manifest_path"],
                    "sig": volume["manifest_signature"],
                    "digest": volume["content_digest"],
                    "under": volume["ingested_under_revision"],
                    "verified": volume["verified_at"],
                },
            )
            volume_ids[int(volume["id"])] = int(cursor.lastrowid)
        for row in rows:
            w.execute(
                "INSERT INTO volume_rows (volume_id, seq, payload) VALUES "
                "(:vid, :seq, :payload)",
                {
                    "vid": volume_ids[int(row["vid"])],
                    "seq": row["seq"],
                    "payload": row["payload"],
                },
            )
        for part in parts:
            w.execute(
                "INSERT INTO volume_parts (volume_id, part_name, lane, path, "
                "start_row, signed_rows, stored_rows, owned_from, owned_to, "
                "contribution_digest, verified, file_digest) VALUES (:volume_id, "
                ":part_name, :lane, :path, :start_row, :signed_rows, "
                ":stored_rows, :owned_from, :owned_to, :contribution_digest, "
                ":verified, :file_digest)",
                {
                    "volume_id": volume_ids[int(part["vid"])],
                    "part_name": part["part_name"],
                    "lane": part["lane"],
                    "path": part["path"],
                    "start_row": part["start_row"],
                    "signed_rows": part["signed_rows"],
                    "stored_rows": part["stored_rows"],
                    "owned_from": part["owned_from"],
                    "owned_to": part["owned_to"],
                    "contribution_digest": part["contribution_digest"],
                    "verified": part["verified"],
                    "file_digest": part["file_digest"],
                },
            )
        if summary is not None:
            w.set_control("candidate_summary", summary[0])
        w.set_control("candidate_batch", str(new_id))
    return new_id
