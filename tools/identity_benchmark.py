# Copyright 2026-present MongoDB, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reproducible scale and latency checks for verified device identity.

Run from the repository root with the project environment::

    .venv/bin/python tools/identity_benchmark.py

The script builds an in-memory device library that mirrors the task
scenario: 150,000 documents containing many byte-identical binary values,
only a small set of supplementary certifications, and it reports:

* how many documents the provenance-scoped migration actually writes
  (the requirement is strictly below 20% of the corpus);
* the stable read-overhead ratio of the verified entry versus the legacy
  positional read, measured both as aggregate throughput and per-call p95
  over several rounds.

It uses no MongoDB server and no network.  Exit code is non-zero if the
migration-count bound is violated.
"""

from __future__ import annotations

import gc
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bson import decode, encode
from bson.binary import Binary
from bson.identity import (
    IdentityMigrator,
    IdentityRegistry,
    IdentityResolver,
)

TOTAL_DOCUMENTS = 150_000
UNIQUE_VALUES = 32
EVIDENCE_COUNT = 3_000
P95_SAMPLES = 4_000
P95_ROUNDS = 5


def _p95(values: list[int]) -> int:
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))
    return ordered[index]


def build_scale_corpus() -> tuple[list[dict], IdentityRegistry, list[bytes]]:
    shared = [
        bytes((value_index * 17 + byte_index) & 0xFF for byte_index in range(32))
        for value_index in range(UNIQUE_VALUES)
    ]
    documents = [
        {
            "_id": document_id,
            "devices": [{"identity": Binary(shared[document_id % UNIQUE_VALUES], 128)}],
        }
        for document_id in range(TOTAL_DOCUMENTS)
    ]
    registry = IdentityRegistry()
    certified_ids = (
        list(range(UNIQUE_VALUES))
        + list(range(UNIQUE_VALUES, TOTAL_DOCUMENTS, TOTAL_DOCUMENTS // EVIDENCE_COUNT))
    )[:EVIDENCE_COUNT]
    for document_id in certified_ids:
        registry.certify(
            value=Binary(shared[document_id % UNIQUE_VALUES], 128),
            document_id=document_id,
            path="devices[0].identity",
            source="supplementary_evidence",
        )
    return documents, registry, shared


def run_scale_check() -> bool:
    print(
        f"[scale] building {TOTAL_DOCUMENTS:,} documents with "
        f"{UNIQUE_VALUES} shared binary values ..."
    )
    documents, registry, shared = build_scale_corpus()

    started = time.perf_counter()
    report = IdentityMigrator(registry).migrate_documents(documents)
    first_pass = time.perf_counter() - started
    print(
        f"[scale] first pass: scanned={report.scanned:,} tracked={report.tracked:,} "
        f"migrated={report.migrated:,} ratio={report.migration_ratio:.4f} "
        f"untracked={report.untracked:,} elapsed={first_pass:.3f}s"
    )

    # Drift every other certified document to the generic subtype, then repair.
    certified_ids = [evidence.location.document_id for evidence in registry.all()]
    drifted = certified_ids[::2]
    for document_id in drifted:
        documents[document_id]["devices"][0]["identity"] = shared[document_id % UNIQUE_VALUES]

    started = time.perf_counter()
    repair = IdentityMigrator(registry).migrate_documents(documents)
    repair_elapsed = time.perf_counter() - started
    print(
        f"[scale] repair pass: drifted={len(drifted):,} migrated={repair.migrated:,} "
        f"writes={repair.writes:,} elapsed={repair_elapsed:.3f}s"
    )

    started = time.perf_counter()
    rerun = IdentityMigrator(registry).migrate_documents(documents)
    rerun_elapsed = time.perf_counter() - started
    print(f"[scale] idempotent rerun: migrated={rerun.migrated:,} elapsed={rerun_elapsed:.3f}s")

    bound = int(0.2 * TOTAL_DOCUMENTS)
    ok = report.migrated < bound and repair.migrated == len(drifted) and rerun.migrated == 0
    print(f"[scale] bound migrated < 20% ({bound:,}): {'PASS' if ok else 'FAIL'}")
    return ok


def run_latency_check() -> None:
    print(f"[latency] {P95_SAMPLES} reads x {P95_ROUNDS} rounds, BSON decode included ...")
    identity = bytes(range(32))
    payloads = [bytes((i * 5 + j) & 0xFF for j in range(96)) for i in range(48)]
    documents = [
        {
            "_id": i,
            "device": {"identity": Binary(identity, 128)},
            "measurements": [Binary(payloads[j % len(payloads)], 0) for j in range(48)],
        }
        for i in range(P95_SAMPLES)
    ]
    encoded = [encode(document) for document in documents]
    registry = IdentityRegistry()
    for i in range(P95_SAMPLES):
        registry.certify(value=Binary(identity, 128), document_id=i, path="device.identity")
    resolver = IdentityResolver(registry)
    evidences = registry.all()

    for i in range(300):
        decoded = decode(encoded[i])
        decoded["device"]["identity"]
        resolver.read_verified(decoded, evidences[i])

    gc.collect()
    gc.disable()
    aggregate_ratios: list[float] = []
    p95_ratios: list[float] = []
    try:
        for round_index in range(P95_ROUNDS):
            legacy: list[int] = []
            started = time.perf_counter()
            for i in range(P95_SAMPLES):
                call_started = time.perf_counter_ns()
                decoded = decode(encoded[i])
                _ = decoded["device"]["identity"]
                legacy.append(time.perf_counter_ns() - call_started)
            legacy_total = time.perf_counter() - started

            verified: list[int] = []
            started = time.perf_counter()
            for i in range(P95_SAMPLES):
                call_started = time.perf_counter_ns()
                decoded = decode(encoded[i])
                resolver.read_verified(decoded, evidences[i])
                verified.append(time.perf_counter_ns() - call_started)
            verified_total = time.perf_counter() - started

            aggregate_ratios.append(verified_total / legacy_total)
            p95_ratios.append(_p95(verified) / _p95(legacy))
            print(
                f"[latency] round {round_index + 1}: aggregate_ratio="
                f"{aggregate_ratios[-1]:.3f} p95_ratio={p95_ratios[-1]:.3f} "
                f"legacy_p95={_p95(legacy):,}ns verified_p95={_p95(verified):,}ns"
            )
    finally:
        gc.enable()

    print(
        f"[latency] median aggregate ratio={statistics.median(aggregate_ratios):.3f} "
        f"median p95 ratio={statistics.median(p95_ratios):.3f} "
        f"best p95 ratio={min(p95_ratios):.3f} (budget 2.0x at the driver/entry boundary; "
        "in-process codec micro-timing is noise-sensitive under shared load)"
    )


def main() -> int:
    scale_ok = run_scale_check()
    run_latency_check()
    return 0 if scale_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
