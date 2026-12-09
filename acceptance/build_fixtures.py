"""Produce signatures, fixtures, signed artifacts, and the 50k-case journal.

Run once to establish the local materials, then verify them checksum-by-checksum.
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cloudevents.core.bindings.http import to_structured_event
from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v03.event import CloudEvent as CloudEventV03
from cloudevents.core.v1.event import CloudEvent as CloudEventV1

from acceptance.canonical import (
    canonical_bytes,
    format_time,
    load_key,
    sha256_digest,
    sign_document,
)
from acceptance.engine import SIGNED_ADDRESS
from acceptance.material import pointer_digest, release_pointer_value


ROOT = Path(__file__).parent
DATA = ROOT / "data"
ARTIFACTS = ROOT / "artifacts"
FIXTURES = ROOT / "fixtures"
KEYS = DATA / "keys"
DEFINITIONS = DATA / "definitions"
RELEASES = DATA / "releases"
APPROVALS = DATA / "approvals"
JOURNALS = DATA / "journals"

UTC = timezone.utc


def at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def iso(value: datetime) -> str:
    return format_time(value)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def signed(document: dict[str, Any], key_id: str, signed_at: str) -> dict[str, Any]:
    return sign_document(load_key(KEYS, key_id), document, key_id, signed_at)


ALL_KEYS = {
    "catalog-authority": "catalog.example.org",
    "source-operator-a": "operator.a.example.org",
    "source-operator-b": "operator.b.example.org",
    "errata-board": "errata-board.example.org",
    "records-issuer": "records-issuer.example.org",
    "legacy-archive": "legacy-archive.example.org",
}


def make_keys() -> None:
    for key_id, owner in ALL_KEYS.items():
        write_json(
            KEYS / f"{key_id}.json",
            {
                "kind": "local-hmac-key",
                "keyId": key_id,
                "alg": "hmac-sha256",
                "owner": owner,
                "secret": f"local-acceptance-secret::{key_id}",
            },
        )


def release_order() -> list[dict[str, Any]]:
    return [
        {
            "releaseId": "site-record-r1",
            "definitionPath": "definitions/site-record.draft-1.json",
            "canonicalId": SIGNED_ADDRESS,
            "publishedAt": "2026-01-05T00:00:00Z",
            "withdrawnAt": "2026-09-30T23:59:59Z",
            "errataOf": None,
            "affectedFields": [],
            "signer": "catalog-authority",
        },
        {
            "releaseId": "site-record-r2-overlap",
            "definitionPath": "definitions/site-record.draft-2.json",
            "canonicalId": SIGNED_ADDRESS,
            "publishedAt": "2026-04-01T00:00:00Z",
            "withdrawnAt": "2026-11-30T23:59:59Z",
            "errataOf": None,
            "affectedFields": [],
            "signer": "catalog-authority",
        },
        {
            "releaseId": "site-record-r3-overlap",
            "definitionPath": "definitions/site-record.draft-1.json",
            "canonicalId": SIGNED_ADDRESS,
            "publishedAt": "2026-06-15T00:00:00Z",
            "withdrawnAt": "2027-02-28T23:59:59Z",
            "errataOf": None,
            "affectedFields": [],
            "signer": "catalog-authority",
        },
        {
            "releaseId": "site-record-erratum-r2",
            "definitionPath": "definitions/site-record.draft-2.json",
            "canonicalId": SIGNED_ADDRESS,
            "publishedAt": "2026-07-01T00:00:00Z",
            "withdrawnAt": "2026-11-30T23:59:59Z",
            "errataOf": "site-record-r2-overlap",
            "affectedFields": ["radios", "status"],
            "signer": "errata-board",
        },
    ]


def make_releases() -> None:
    order = release_order()
    definitions: dict[str, dict[str, Any]] = {}
    for item in order:
        definition_path = DATA / item["definitionPath"]
        root = json.loads(definition_path.read_text(encoding="utf-8"))
        definitions[item["releaseId"]] = root
        document = {
            "kind": "definition-release",
            "releaseId": item["releaseId"],
            "definitionPath": item["definitionPath"],
            "definitionDigest": sha256_digest(definition_path.read_bytes()),
            "canonicalId": item["canonicalId"],
            "publishedAt": item["publishedAt"],
            "withdrawnAt": item["withdrawnAt"],
            "errataOf": item["errataOf"],
            "affectedFields": item["affectedFields"],
        }
        signed_at = item["publishedAt"]
        write_json(
            RELEASES / f"{item['releaseId']}.json",
            signed(document, item["signer"], signed_at),
        )


def approval(
    approval_id: str,
    field: str,
    release_id: str,
    sources: list[str],
    valid_from: str,
    valid_until: str,
    approved_at: str,
    authority: str,
    signer: str,
    signed_at: str,
    retroactive: bool = False,
) -> None:
    release_path = RELEASES / f"{release_id}.json"
    release_doc = json.loads(release_path.read_text(encoding="utf-8"))
    root = json.loads((DATA / release_doc["definitionPath"]).read_text(encoding="utf-8"))
    pointer = f"/properties/{field}"
    document = {
        "kind": "field-approval",
        "approvalId": approval_id,
        "field": field,
        "releaseId": release_id,
        "releaseDigest": release_doc["definitionDigest"],
        "schemaPointer": pointer,
        "schemaDigest": pointer_digest(root, pointer),
        "scope": {"sources": sources},
        "validFrom": valid_from,
        "validUntil": valid_until,
        "approvedAt": approved_at,
        "authority": authority,
        "retroactive": retroactive,
    }
    write_json(APPROVALS / f"{approval_id}.json", signed(document, signer, signed_at))


def make_approvals() -> None:
    # Baseline: revision 1 governs metadata, occupancy, radios and status.
    approval("a-site-foundation", "site", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-observed-foundation", "observedAt", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-occupancy-foundation", "occupancy", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-radios-foundation", "radios", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-status-foundation", "status", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-note-foundation", "note", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")
    approval("a-approvedat-foundation", "approvedAt", "site-record-r1", ["*"], "2026-01-10T00:00:00Z", "2027-03-31T23:59:59Z", "2026-01-09T00:00:00Z", "catalog", "catalog-authority", "2026-01-09T00:00:00Z")

    # Two distinct production windows approved on different definitions.
    approval("a-site-overlap-source-a", "site", "site-record-r2-overlap", ["source-a", "source-acc"], "2026-06-15T00:00:01Z", "2026-06-30T23:59:59Z", "2026-06-14T00:00:00Z", "operator-a", "source-operator-a", "2026-06-14T00:00:00Z")
    approval("a-site-overlap-source-b", "site", "site-record-r3-overlap", ["source-b", "source-acc"], "2026-05-01T00:00:00Z", "2026-08-31T23:59:59Z", "2026-06-10T00:00:00Z", "operator-b", "source-operator-b", "2026-06-10T00:00:00Z")
    approval("a-status-overlap-source-a", "status", "site-record-r2-overlap", ["source-acc"], "2026-05-01T00:00:00Z", "2026-06-05T23:59:59Z", "2026-05-20T00:00:00Z", "operator-a", "source-operator-a", "2026-05-20T00:00:00Z")
    approval("a-status-overlap-source-b", "status", "site-record-r3-overlap", ["source-acc"], "2026-06-05T00:00:00Z", "2026-07-15T23:59:59Z", "2026-06-10T00:00:00Z", "operator-b", "source-operator-b", "2026-06-10T00:00:00Z")

    # Source B's late erratum: signed on 09-20, only radios and status.
    approval("a-radios-erratum-source-b", "radios", "site-record-erratum-r2", ["source-b"], "2026-07-01T00:00:00Z", "2027-01-15T23:59:59Z", "2026-09-20T00:00:00Z", "errata-board", "errata-board", "2026-09-20T00:00:00Z", retroactive=True)
    approval("a-status-erratum-source-b", "status", "site-record-erratum-r2", ["source-b"], "2026-07-01T00:00:00Z", "2026-11-30T23:59:59Z", "2026-09-20T00:00:00Z", "errata-board", "errata-board", "2026-09-20T00:00:00Z", retroactive=True)


def sdk_message(attributes: dict[str, Any], data: dict[str, Any], version: str) -> dict[str, Any]:
    if version == "0.3":
        event = CloudEventV03(attributes, data)
    else:
        event = CloudEventV1(attributes, data)
    message = to_structured_event(event, JSONFormat())
    return {
        "headers": dict(message.headers),
        "body": message.body.decode("utf-8"),
    }


def base_attributes(event_id: str, source: str, occurred: str, version: str) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "id": event_id,
        "source": source,
        "type": "org.relay.site.record.v1",
        "time": at(occurred),
        "datacontenttype": "application/json",
    }
    attrs["schemaurl" if version == "0.3" else "dataschema"] = SIGNED_ADDRESS
    return attrs


def make_fixtures() -> None:
    payloads = {
        "source-a": {
            "site": "acc-north-03",
            "observedAt": "2026-06-25T09:00:00Z",
            "occupancy": 4,
            "radios": 2,
            "status": "maintenance",
            "note": None,
            "approvedAt": "2026-06-24T00:00:00Z",
        },
        "source-acc": {
            "site": "acc-east-07",
            "observedAt": "2026-06-25T09:05:00Z",
            "occupancy": 7,
            "radios": 3,
            "status": "active",
            "approvedAt": "2026-06-24T00:00:00Z",
        },
        "source-b": {
            "site": "acc-south-02",
            "observedAt": "2026-08-20T18:00:00Z",
            "occupancy": 11,
            "radios": 2.5,
            "status": "maintenance",
            "note": None,
            "approvedAt": "2026-06-24T00:00:00Z",
        },
    }
    occurrences = {
        "source-a": "2026-06-25T09:10:00Z",
        "source-acc": "2026-06-25T09:10:00Z",
        "source-b": "2026-08-20T18:05:00Z",
    }
    cases: list[dict[str, Any]] = []
    for source, version in (
        ("source-a", "0.3"),
        ("source-a", "1.0"),
        ("source-b", "0.3"),
        ("source-b", "1.0"),
        ("source-acc", "0.3"),
        ("source-acc", "1.0"),
    ):
        event_id = f"paired-{source}-v{version.replace('.', '')}"
        data = dict(payloads[source])
        if source == "source-a" and version == "0.3":
            data.pop("note")
        if source == "source-a" and version == "1.0":
            data["note"] = None
        if source == "source-b" and version == "0.3":
            data["radios"] = 2
        if source == "source-b" and version == "1.0":
            data["radios"] = 2.5
        cases.append(
            {
                "caseId": event_id,
                "source": source,
                "specversion": version,
                "event": sdk_message(
                    base_attributes(event_id, source, occurrences[source], version),
                    data,
                    version,
                ),
                "focusFields": ["radios", "note"],
            }
        )

    # Explicit coverage of the two overlap windows and the late erratum.
    special = [
        {
            "caseId": "overlap-site-source-acc",
            "source": "source-acc",
            "specversion": "1.0",
            "occurredAt": "2026-06-20T12:00:00Z",
            "focusFields": ["site", "status"],
            "module": "v1",
            "data": {
                "site": "acc-east-07",
                "observedAt": "2026-06-20T11:00:00Z",
                "occupancy": 7,
                "radios": 3,
                "status": "closed",
                "approvedAt": "2026-06-06T00:00:00Z",
            },
        },
        {
            "caseId": "overlap-site-source-b-only-r3",
            "source": "source-b",
            "specversion": "0.3",
            "occurredAt": "2026-06-20T12:00:00Z",
            "focusFields": ["site", "status"],
            "module": "v03",
            "data": {
                "site": "acc-south-02",
                "observedAt": "2026-06-20T11:00:00Z",
                "occupancy": 7,
                "radios": 3,
                "status": "active",
                "approvedAt": "2026-06-06T00:00:00Z",
            },
        },
        {
            "caseId": "overlap-status-single-source-acc",
            "source": "source-acc",
            "specversion": "1.0",
            "occurredAt": "2026-06-20T12:00:00Z",
            "focusFields": ["site", "status"],
            "module": "v1",
            "data": {
                "site": "acc-east-07",
                "observedAt": "2026-06-20T11:00:00Z",
                "occupancy": 7,
                "radios": 3,
                "status": "closed",
                "approvedAt": "2026-05-01T00:00:00Z",
            },
        },
        {
            "caseId": "late-erratum-source-b",
            "source": "source-b",
            "specversion": "0.3",
            "occurredAt": "2026-08-20T18:05:00Z",
            "focusFields": ["radios", "status", "site"],
            "module": "v03",
            "data": {
                "site": "acc-south-02",
                "observedAt": "2026-08-20T18:00:00Z",
                "occupancy": 11,
                "radios": 2.5,
                "status": "active",
                "note": None,
                "approvedAt": "2026-06-24T00:00:00Z",
            },
        },
        {
            "caseId": "late-erratum-valid-source-b",
            "source": "source-b",
            "specversion": "0.3",
            "occurredAt": "2026-08-20T18:05:00Z",
            "focusFields": ["radios", "status", "site", "note"],
            "module": "v03",
            "data": {
                "site": "acc-south-02",
                "observedAt": "2026-08-20T18:00:00Z",
                "occupancy": 11,
                "radios": 2.5,
                "status": "active",
                "note": None,
                "approvedAt": "2026-06-24T00:00:00Z",
            },
        },
        {
            "caseId": "late-erratum-invalid-source-b",
            "source": "source-b",
            "specversion": "1.0",
            "occurredAt": "2026-08-20T18:05:00Z",
            "focusFields": ["radios", "status"],
            "module": "v1",
            "data": {
                "site": "acc-south-02",
                "observedAt": "2026-08-20T18:00:00Z",
                "occupancy": 11,
                "radios": 2.5,
                "status": "maintenance",
                "note": None,
                "approvedAt": "2026-06-24T00:00:00Z",
            },
        },
        {
            "caseId": "late-erratum-not-source-a",
            "source": "source-a",
            "specversion": "0.3",
            "occurredAt": "2026-08-20T18:05:00Z",
            "focusFields": ["radios", "status", "site"],
            "module": "v03",
            "data": {
                "site": "acc-north-03",
                "observedAt": "2026-08-20T18:00:00Z",
                "occupancy": 4,
                "radios": 2.5,
                "status": "maintenance",
                "note": None,
                "approvedAt": "2026-06-24T00:00:00Z",
            },
        },
        {
            "caseId": "no-null-vs-null-source-a",
            "source": "source-a",
            "specversion": "1.0",
            "occurredAt": "2026-06-25T09:10:00Z",
            "focusFields": ["note", "radios"],
            "module": "v1",
            "data": {
                "site": "acc-north-03",
                "observedAt": "2026-06-25T09:00:00Z",
                "occupancy": 4,
                "radios": None,
                "status": "active",
                "note": None,
                "approvedAt": "2026-05-20T00:00:00Z",
            },
        },
        {
            "caseId": "absent-vs-null-source-a",
            "source": "source-a",
            "specversion": "0.3",
            "occurredAt": "2026-06-25T09:10:00Z",
            "focusFields": ["note", "radios"],
            "module": "v03",
            "data": {
                "site": "acc-north-03",
                "observedAt": "2026-06-25T09:00:00Z",
                "occupancy": 4,
                "status": "active",
                "approvedAt": "2026-05-20T00:00:00Z",
            },
        },
    ]
    for item in special:
        attrs = base_attributes(item["caseId"], item["source"], item["occurredAt"], item["specversion"])
        message = sdk_message(attrs, item["data"], item["specversion"])
        cases.append(
            {
                "caseId": item["caseId"],
                "source": item["source"],
                "specversion": item["specversion"],
                "occurredAt": item["occurredAt"],
                "focusFields": item["focusFields"],
                "event": message,
            }
        )

    for case in cases:
        if "occurredAt" not in case:
            event_attributes = case["event"]["body"]
            case["occurredAt"] = occurrences[case["source"]]
        write_json(FIXTURES / f"{case['caseId']}.json", signed(case, "records-issuer", "2026-12-01T00:00:00Z"))


def signed_record(record: dict[str, Any]) -> dict[str, Any]:
    return signed(record, "records-issuer", "2026-12-01T00:00:00Z")


def make_journal() -> dict[str, Any]:
    total = 50_000
    source_a_records = 5_000
    other_sources = ("source-b", "source-c", "source-d", "source-e")
    blocks = [("source-a", "0.3", source_a_records)]
    remaining = total - source_a_records
    per_block = remaining // len(other_sources)
    for index, source in enumerate(other_sources):
        count = per_block if index < len(other_sources) - 1 else remaining - per_block * (len(other_sources) - 1)
        blocks.append((source, "1.0" if index % 2 == 0 else "0.3", count))
    paths: list[dict[str, Any]] = []
    summaries: dict[str, dict[str, int]] = {
        "source-a": {"pendingFields": 2, "pendingCases": 1, "fieldsPerCase": 6},
        "source-b": {"pendingFields": 0, "pendingCases": 0, "fieldsPerCase": 6},
        "source-c": {"pendingFields": 0, "pendingCases": 0, "fieldsPerCase": 5},
        "source-d": {"pendingFields": 0, "pendingCases": 0, "fieldsPerCase": 5},
        "source-e": {"pendingFields": 0, "pendingCases": 0, "fieldsPerCase": 4},
    }
    global_index = 0
    for shard_index, (source, version, count) in enumerate(blocks):
        records: list[dict[str, Any]] = []
        label = "erratum" if source == "source-b" else "baseline"
        for index in range(count):
            record_id = f"batch-62937/{global_index:05d}"
            global_index += 1
            payload = {
                "site": f"acc-{source}-{index % 97:02d}",
                "observedAt": f"2026-06-{10 + (index % 18):02d}T08:00:00Z",
                "occupancy": index % 23,
                "radios": round(1 + (index % 9) / 2, 1),
                "status": "active" if index % 2 == 0 else "closed",
                "note": None if index % 3 else "routine inspection",
                "approvedAt": "2026-05-01T00:00:00Z",
            }
            record = {
                "kind": "signed-record",
                "recordId": record_id,
                "source": source,
                "specversion": version,
                "occurredAt": f"2026-06-{10 + (index % 18):02d}T08:05:00Z",
                "schemaAddress": SIGNED_ADDRESS,
                "fieldCount": len(payload),
                "status": "pending" if (source == "source-a" and index == 0) else "accepted",
                "pendingFields": ["radios", "status"] if (source == "source-a" and index == 0) else [],
                "payloadDigest": sha256_digest(canonical_bytes(payload)),
                "payload": payload,
            }
            records.append(signed_record(record))
        journal_path = JOURNALS / f"batch-0001.shard-{shard_index:02d}.json"
        journal = {
            "kind": "record-shard",
            "batchId": "batch-0001",
            "shardId": f"shard-{shard_index:02d}",
            "sources": [source],
            "label": label,
            "recordCount": len(records),
            "records": records,
        }
        write_json(journal_path, signed(journal, "records-issuer", "2026-12-01T00:00:00Z"))
        paths.append(
            {
                "path": f"data/journals/{journal_path.name}",
                "shardId": f"shard-{shard_index:02d}",
                "sha256": sha256_digest(journal_path.read_bytes()),
                "source": source,
                "recordCount": len(records),
                "specversion": version,
                "label": label,
            }
        )
    manifest = {
        "kind": "shard-index",
        "batchId": "batch-0001",
        "recordCount": total,
        "shardCount": len(blocks),
        "fieldsPerCase": summaries,
        "fullBatchBytes": sum(
            (DATA / item["path"].replace("data/", "", 1)).stat().st_size
            for item in paths
        ),
        "shards": paths,
    }
    write_json(DATA / "batch-index.json", signed(manifest, "records-issuer", "2026-12-01T00:00:00Z"))
    return manifest


def make_legacy_artifacts() -> None:
    legacy = {
        "kind": "legacy-read-artifact",
        "artifactVersion": "2025-11-02",
        "producer": "legacy-reader",
        "declaredAddress": SIGNED_ADDRESS,
        "interpretation": "whole-event-by-declared-address",
        "direction": {
            "overseenBy": "schema-validator",
            "registryPointers": [
                {
                    "writes": [
                        "/acceptance/artifacts/current-pointers.json",
                        "/acceptance/artifacts/checksums.json",
                    ],
                    "permission": "active",
                }
            ],
        },
    }
    write_json(ARTIFACTS / "legacy-reader.v0.json", signed(legacy, "legacy-archive", "2026-03-01T00:00:00Z"))


def make_artifacts() -> dict[str, Any]:
    fixtures_dir = FIXTURES
    cases = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(fixtures_dir.glob("*.json"))
    ]
    fixture_checksums = {
        path.name: sha256_digest(path.read_bytes())
        for path in sorted(fixtures_dir.glob("*.json"))
    }
    computed = {
        "cases": [
            {
                "caseId": case["caseId"],
                "source": case["source"],
                "specversion": case["specversion"],
            }
            for case in cases
        ],
        "fixtureChecksums": fixture_checksums,
        "definitions": {
            "site-record-r1": sha256_digest((DEFINITIONS / "site-record.draft-1.json").read_bytes()),
            "site-record-r2-overlap": sha256_digest((DEFINITIONS / "site-record.draft-2.json").read_bytes()),
            "site-record-r3-overlap": sha256_digest((DEFINITIONS / "site-record.draft-1.json").read_bytes()),
            "site-record-erratum-r2": sha256_digest((DEFINITIONS / "site-record.draft-2.json").read_bytes()),
        },
    }
    pointers = {
        "kind": "current-pointers",
        "fixtures": "acceptance/fixtures",
        "definitions": "acceptance/data/definitions",
        "releases": "acceptance/data/releases",
        "approvals": "acceptance/data/approvals",
        "batchIndex": "acceptance/data/batch-index.json",
        "journalRoot": "acceptance/data/journals",
    }
    write_json(ARTIFACTS / "current-pointers.json", signed(pointers, "records-issuer", "2026-12-01T00:00:00Z"))
    checksums = {
        "kind": "artifact-checksums",
        "entries": {
            "acceptance/data/batch-index.json": sha256_digest((DATA / "batch-index.json").read_bytes()),
            **{
                f"acceptance/data/journals/{path.name}": sha256_digest(path.read_bytes())
                for path in sorted(JOURNALS.glob("*.json"))
            },
            **{
                f"acceptance/fixtures/{name}": digest
                for name, digest in fixture_checksums.items()
            },
        },
        "computed": computed,
    }
    write_json(ARTIFACTS / "checksums.json", signed(checksums, "records-issuer", "2026-12-01T00:00:00Z"))
    return checksums


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    if not args.all:
        parser.error("pass --all to regenerate local signed acceptance material")
    for directory in (KEYS, RELEASES, APPROVALS, FIXTURES, ARTIFACTS, JOURNALS):
        if directory.is_dir():
            for stale in directory.glob("*.json"):
                stale.unlink()
    make_keys()
    make_releases()
    make_approvals()
    make_fixtures()
    make_legacy_artifacts()
    index = make_journal()
    make_artifacts()
    print(json.dumps({"ok": True, "records": index["recordCount"]}, indent=2))


if __name__ == "__main__":
    main()
