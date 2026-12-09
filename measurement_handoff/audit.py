"""Streaming regression runner: volumes -> ledger -> collisions -> summary.

The runner never accumulates measurement rows.  Phase 1 processes each BSON
document and appends one ledger JSONL line; phase 2 streams the ledger once to
build an order-independent digest (sorted per-row canonical hashes) and a
compact list of endpoint hashes for duplicate detection; phase 3 re-reads the
ledger only for endpoint keys that actually collide and expands those groups.

The digest excludes ``source_volume`` because sharding the archive into
different volumes changes physical packaging but must not change any per-item
audit result.
"""

from __future__ import annotations

import hashlib
import json
import tracemalloc
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bson_wire import iter_bson_volume
from .corpus import discover_volume_paths
from .memory import peak_rss_mib
from .model import LossKind, PathId
from .tools import process_raw_document

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

LEDGER_NAME = "ledger.jsonl"
ANOMALIES_NAME = "anomalies.jsonl"
COLLISIONS_NAME = "collisions.json"
SUMMARY_NAME = "summary.json"

DIGEST_EXCLUDED_KEYS = ("source_volume",)

# LedgerRow field name -> PathResult.path identifier.
LEDGER_PATH_KEYS: dict[str, str] = {
    PathId.PLAIN_JSON.value: "plain",
    PathId.CANONICAL_EJSON.value: "canonical",
}
PATH_IDS = tuple(LEDGER_PATH_KEYS)


class MemoryBudgetExceeded(RuntimeError):
    pass


def _endpoint_hash(path_id: str, numeric_key: str) -> bytes:
    """Compact fixed-size identity for a ``(path, numeric endpoint)`` key."""
    digest = hashlib.blake2b(
        path_id.encode("utf-8") + b"\x1f" + numeric_key.encode("utf-8"),
        digest_size=16,
    )
    return digest.digest()


@dataclass
class CollisionMember:
    occurrence_id: str
    original_kind: str
    device_id: str
    original_token: str | None
    original_decision: str
    final_token: str | None
    final_wire_kind: str | None
    first_loss_stage: str | None
    loss_kind: str
    decision: str
    eligibility_changed: bool
    negative_zero: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CollisionGroup:
    path: str
    endpoint_numeric_key: str
    occurrence_ids: list[str]
    original_kinds: list[str]
    loss_stages: list[str]
    decisions: list[str]
    danger: bool
    tags: list[str]
    members: list[CollisionMember]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "endpoint_numeric_key": self.endpoint_numeric_key,
            "occurrence_ids": self.occurrence_ids,
            "original_kinds": self.original_kinds,
            "loss_stages": self.loss_stages,
            "decisions": self.decisions,
            "danger": self.danger,
            "tags": self.tags,
            "members": [member.to_dict() for member in self.members],
        }


@dataclass
class RunSummary:
    corpus_dir: str
    out_dir: str
    total_rows: int = 0
    ledger_digest: str = ""
    collisions_digest: str = ""
    kind_counts: dict[str, int] = field(default_factory=dict)
    status_counts: dict[str, int] = field(default_factory=dict)
    decision_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    first_loss_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    loss_kind_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    eligibility_flips: dict[str, int] = field(default_factory=dict)
    collision_group_count: int = 0
    dangerous_group_count: int = 0
    anomaly_count: int = 0
    tracemalloc_peak_mib: float = 0.0
    rss_max_mib: float = 0.0
    memory_budget_mib: int | None = 64
    volume_order: list[str] = field(default_factory=list)
    bson_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def canonical_row_bytes(record: dict[str, Any]) -> bytes:
    projection = {key: value for key, value in record.items() if key not in DIGEST_EXCLUDED_KEYS}
    return json.dumps(projection, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _bump(counter: dict[str, int], key: str | None, amount: int = 1) -> None:
    if key is None:
        key = "<none>"
    counter[key] = counter.get(key, 0) + amount


def _anomaly_issues(row: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for path_id in PATH_IDS:
        path_result = row[LEDGER_PATH_KEYS[path_id]]
        if path_result["first_loss_stage"]:
            issues.append(
                f"{path_id}:first_loss={path_result['first_loss_stage']}"
                f"({path_result['loss_kind']})"
            )
        if path_result["eligibility_changed"]:
            issues.append(
                f"{path_id}:eligibility_flip:{row['original_decision']}->{path_result['decision']}"
            )
    if row["evidence_status"] != "numeric_bson":
        issues.append(f"evidence:{row['evidence_status']}")
    if row["negative_zero"]:
        issues.append("negative_zero")
    return issues


def _iter_ledger_records(ledger_path: Path) -> Iterator[dict[str, Any]]:
    with ledger_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


def run_audit(
    corpus_dir: str | Path,
    out_dir: str | Path,
    *,
    volume_order: Sequence[str] | None = None,
    memory_budget_mib: int | None = 64,
    trace_memory: bool = True,
) -> RunSummary:
    """Run the dual-path regression over a BSON volume corpus.

    ``volume_order`` optionally gives the volume file names in processing
    order (used to prove re-ingestion order invariance).  When
    ``memory_budget_mib`` is set, the traced Python allocation peak must stay
    under the budget or :class:`MemoryBudgetExceeded` is raised.

    ``trace_memory=False`` skips tracemalloc (its allocation hooks slow the
    100k pipeline several-fold); use it for repeated determinism variants.
    The 64 MiB gate is exercised by one instrumented run per battery.
    """
    corpus_dir = Path(corpus_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    volumes = discover_volume_paths(corpus_dir)
    by_name = {path.name: path for path in volumes}
    if volume_order is None:
        ordered_paths = volumes
        ordered_names = [path.name for path in volumes]
    else:
        missing = [name for name in volume_order if name not in by_name]
        if missing:
            raise ValueError(f"unknown volumes in order: {missing}")
        ordered_names = list(volume_order)
        ordered_paths = [by_name[name] for name in ordered_names]

    try:
        import bson

        bson_version = getattr(bson, "__version__", None) or "pymongo-bson"
    except Exception:  # pragma: no cover
        bson_version = "unknown"

    summary = RunSummary(
        corpus_dir=str(corpus_dir),
        out_dir=str(out_dir),
        memory_budget_mib=memory_budget_mib,
        volume_order=ordered_names,
        bson_version=bson_version,
    )
    for path_id in PATH_IDS:
        summary.decision_counts[path_id] = {}
        summary.first_loss_counts[path_id] = {}
        summary.loss_kind_counts[path_id] = {}
        summary.eligibility_flips[path_id] = 0

    ledger_path = out_dir / LEDGER_NAME
    anomalies_path = out_dir / ANOMALIES_NAME

    tracing_started_here = False
    if trace_memory:
        tracemalloc.start(1)
        tracing_started_here = True
    try:
        # Phase 1: stream BSON volumes through both handoff paths.
        with (
            ledger_path.open("w", encoding="utf-8") as ledger_handle,
            anomalies_path.open("w", encoding="utf-8") as anomaly_handle,
        ):
            for volume_path in ordered_paths:
                volume_name = volume_path.name
                for raw in iter_bson_volume(volume_path):
                    row = process_raw_document(raw, source_volume=volume_name)
                    record = row.to_dict()
                    ledger_handle.write(
                        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                    )

                    summary.total_rows += 1
                    _bump(summary.kind_counts, row.original_kind)
                    _bump(summary.status_counts, row.evidence_status)

                    for path_id in PATH_IDS:
                        path_result = record[LEDGER_PATH_KEYS[path_id]]
                        _bump(summary.decision_counts[path_id], path_result["decision"])
                        _bump(
                            summary.first_loss_counts[path_id],
                            path_result["first_loss_stage"] or "preserved",
                        )
                        _bump(summary.loss_kind_counts[path_id], path_result["loss_kind"])
                        if path_result["eligibility_changed"]:
                            summary.eligibility_flips[path_id] += 1

                    issues = _anomaly_issues(record)
                    if issues:
                        summary.anomaly_count += 1
                        anomaly_handle.write(
                            json.dumps(
                                {
                                    "occurrence_id": row.occurrence_id,
                                    "source_volume": volume_name,
                                    "original_kind": row.original_kind,
                                    "issues": issues,
                                },
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            + "\n"
                        )

        # Phase 2: order-independent digest + compact duplicate-key detection.
        row_hashes: list[bytes] = []
        endpoint_hashes: list[bytes] = []
        for record in _iter_ledger_records(ledger_path):
            row_hashes.append(hashlib.sha256(canonical_row_bytes(record)).digest())
            for path_id in PATH_IDS:
                numeric_key = record[LEDGER_PATH_KEYS[path_id]]["endpoint_numeric_key"]
                if numeric_key is not None:
                    endpoint_hashes.append(_endpoint_hash(path_id, numeric_key))

        summary.ledger_digest = hashlib.sha256(b"".join(sorted(row_hashes))).hexdigest()
        del row_hashes

        endpoint_hashes.sort()
        duplicate_hashes: set[bytes] = set()
        previous: bytes | None = None
        for ep_hash in endpoint_hashes:
            if ep_hash == previous:
                duplicate_hashes.add(ep_hash)
            previous = ep_hash
        del endpoint_hashes

        # Phase 3: expand only colliding endpoint keys into full groups.
        groups = _build_collision_groups(ledger_path, duplicate_hashes)
        collisions_payload = {
            "format": "measurement-handoff-collisions/v1",
            "group_count": len(groups),
            "groups": [group.to_dict() for group in groups],
        }
        collisions_bytes = json.dumps(
            collisions_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        summary.collisions_digest = hashlib.sha256(collisions_bytes).hexdigest()
        summary.collision_group_count = len(groups)
        summary.dangerous_group_count = sum(1 for group in groups if group.danger)

        (out_dir / COLLISIONS_NAME).write_bytes(collisions_bytes)
        summary.tracemalloc_peak_mib = tracemalloc_peak() if trace_memory else 0.0
        summary.rss_max_mib = peak_rss_mib()
    finally:
        if tracing_started_here and tracemalloc.is_tracing():
            tracemalloc.stop()

    (out_dir / SUMMARY_NAME).write_text(
        json.dumps(summary.to_dict(), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    if memory_budget_mib is not None and summary.tracemalloc_peak_mib > memory_budget_mib:
        raise MemoryBudgetExceeded(
            f"traced Python allocation peak {summary.tracemalloc_peak_mib:.2f} MiB "
            f"exceeds budget {memory_budget_mib} MiB"
        )
    return summary


def tracemalloc_peak() -> float:
    _current, peak = tracemalloc.get_traced_memory()
    return peak / (1024 * 1024)


def _build_collision_groups(
    ledger_path: Path, duplicate_hashes: set[bytes]
) -> list[CollisionGroup]:
    accumulators: dict[str, list[CollisionMember]] = defaultdict(list)
    for record in _iter_ledger_records(ledger_path):
        for path_id in PATH_IDS:
            path_result = record[LEDGER_PATH_KEYS[path_id]]
            numeric_key = path_result["endpoint_numeric_key"]
            if numeric_key is None:
                continue
            ep_hash = _endpoint_hash(path_id, numeric_key)
            if ep_hash not in duplicate_hashes:
                continue
            group_key = f"{path_id}\x1f{numeric_key}"
            accumulators[group_key].append(
                CollisionMember(
                    occurrence_id=record["occurrence_id"],
                    original_kind=record["original_kind"],
                    device_id=record["device_id"],
                    original_token=record["original_token"],
                    original_decision=record["original_decision"],
                    final_token=path_result["final_token"],
                    final_wire_kind=path_result["final_wire_kind"],
                    first_loss_stage=path_result["first_loss_stage"],
                    loss_kind=path_result["loss_kind"],
                    decision=path_result["decision"],
                    eligibility_changed=path_result["eligibility_changed"],
                    negative_zero=path_result["negative_zero"],
                )
            )

    groups: list[CollisionGroup] = []
    for group_key in sorted(accumulators):
        path_id, numeric_key = group_key.split("\x1f", 1)
        members = sorted(accumulators[group_key], key=lambda member: member.occurrence_id)
        occurrence_ids = [member.occurrence_id for member in members]
        kinds = sorted({member.original_kind for member in members})
        loss_stages = sorted(
            {member.first_loss_stage for member in members if member.first_loss_stage is not None}
        )
        decisions = sorted({member.decision for member in members})
        loss_kinds = {member.loss_kind for member in members}
        tags: list[str] = []
        if len(kinds) > 1:
            tags.append("cross_original_type")
        if loss_kinds & {LossKind.PRECISION.value, LossKind.PRECISION_AND_TYPE.value}:
            tags.append("precision_collision")
        if any(member.loss_kind != LossKind.NONE.value for member in members):
            tags.append("endpoint_equal_but_lineage_lost")
        if any(member.eligibility_changed for member in members):
            tags.append("eligibility_flip")
        if (
            not any(member.loss_kind != LossKind.NONE.value for member in members)
            and len(kinds) > 1
        ):
            tags.append("same_numeric_value_types_preserved")
        danger = any(member.loss_kind != LossKind.NONE.value for member in members)
        groups.append(
            CollisionGroup(
                path=path_id,
                endpoint_numeric_key=numeric_key,
                occurrence_ids=occurrence_ids,
                original_kinds=kinds,
                loss_stages=loss_stages,
                decisions=decisions,
                danger=danger,
                tags=tags,
                members=members,
            )
        )
    return groups


def load_ledger_index(out_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Load a ledger into an occurrence-id keyed index (small fixtures/tests)."""
    index: dict[str, dict[str, Any]] = {}
    for record in _iter_ledger_records(Path(out_dir) / LEDGER_NAME):
        index[record["occurrence_id"]] = record
    return index


def load_id_hashes(out_dir: str | Path) -> dict[str, bytes]:
    """Streaming ``occurrence_id -> canonical result hash`` index."""
    id_hashes: dict[str, bytes] = {}
    for record in _iter_ledger_records(Path(out_dir) / LEDGER_NAME):
        id_hashes[record["occurrence_id"]] = hashlib.sha256(canonical_row_bytes(record)).digest()
    return id_hashes


def load_collisions(out_dir: str | Path) -> dict[str, Any]:
    return json.loads((Path(out_dir) / COLLISIONS_NAME).read_text(encoding="utf-8"))


def load_summary(out_dir: str | Path) -> dict[str, Any]:
    return json.loads((Path(out_dir) / SUMMARY_NAME).read_text(encoding="utf-8"))


def compare_runs(dir_a: str | Path, dir_b: str | Path) -> dict[str, Any]:
    """Compare two audit outputs; result is independent of row/volume order.

    Uses the summary digests first and a streaming id/hash index so that
    100k-row ledgers do not need to be held as full parsed rows twice.
    """
    summary_a = load_summary(dir_a)
    summary_b = load_summary(dir_b)
    collisions_a = load_collisions(dir_a)
    collisions_b = load_collisions(dir_b)
    collisions_equal = json.dumps(
        collisions_a, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ) == json.dumps(collisions_b, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    digest_equal = summary_a.get("ledger_digest") == summary_b.get("ledger_digest")
    collisions_digest_equal = summary_a.get("collisions_digest") == summary_b.get(
        "collisions_digest"
    )

    hashes_a = load_id_hashes(dir_a)
    hashes_b = load_id_hashes(dir_b)
    ids_a = set(hashes_a)
    ids_b = set(hashes_b)
    mismatched = sorted(
        occurrence_id
        for occurrence_id in (ids_a & ids_b)
        if hashes_a[occurrence_id] != hashes_b[occurrence_id]
    )

    identical = (
        digest_equal
        and collisions_digest_equal
        and collisions_equal
        and ids_a == ids_b
        and not mismatched
    )
    return {
        "identical": identical,
        "ledger_digest_equal": digest_equal,
        "collisions_digest_equal": collisions_digest_equal,
        "collisions_equal": collisions_equal,
        "only_in_a": sorted(ids_a - ids_b),
        "only_in_b": sorted(ids_b - ids_a),
        "mismatched_ids": mismatched,
        "rows_a": len(hashes_a),
        "rows_b": len(hashes_b),
    }


def naive_endpoint_groups(
    ledger_index: dict[str, dict[str, Any]], path_id: str
) -> list[dict[str, Any]]:
    """Group occurrences by final numeric endpoint (weak endpoint-only contrast).

    Groups occurrences solely by their final numeric endpoint and reports
    equality; it cannot see original types or first-loss stages.  ``path_id``
    is a :class:`~measurement_handoff.model.PathId` value.
    """
    record_key = LEDGER_PATH_KEYS[path_id]
    groups: dict[str, list[str]] = defaultdict(list)
    for occurrence_id, record in ledger_index.items():
        key = record[record_key]["endpoint_numeric_key"]
        if key is not None:
            groups[key].append(occurrence_id)
    return [
        {"endpoint_numeric_key": key, "occurrence_ids": sorted(ids)}
        for key, ids in sorted(groups.items())
        if len(ids) >= 2
    ]
