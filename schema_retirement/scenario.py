"""Deterministic local scenario generator for the schema-retirement drill.

The scenario is intentionally dense enough to exercise the real seams:

* 24 consumers, 1,200 sealed volumes (30 old-schema cold + 20 new-schema hot
  per consumer).
* Six behavioural cohorts: clean, partial receipt, late cancellation, raw-old
  with a migrated export view, hidden replay dependency, and truncated cold
  volume.
* Every archive and receipt is serialized by the real CloudEvents SDK
  (``cloudevents.core``).  Readers use both the compat and core SDK surfaces.

Run ``python -m schema_retirement generate --root <dir>`` to materialise it.
The output is reproducible byte-for-byte for a fixed ``--as-of``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from cloudevents.core.formats.json import JSONFormat
from cloudevents.core.v03.event import CloudEvent as V03CloudEvent
from cloudevents.core.v1.event import CloudEvent as V1CloudEvent

from .archive import CATALOG, RECEIPTS, RECEIPT_PROVENANCE, VOLUMES_DIR

WINDOW_START = date(2025, 1, 1)
WINDOW_END = date(2025, 6, 30)
COHORTS = {
    "clean": ("C001", "C002", "C003", "C004", "C005", "C006"),
    "partial": ("C007", "C008", "C009", "C010"),
    "late_cancel": ("C011", "C012", "C013", "C014"),
    "migrated_export": ("C015", "C016", "C017", "C018"),
    "hidden_dependency": ("C019", "C020", "C021", "C022"),
    "cold_corrupt": ("C023", "C024"),
    "recovered": ("C025", "C026"),
}
PARTIAL_CUTOFF = {
    "C007": date(2025, 3, 15),
    "C008": date(2025, 3, 31),
    "C009": date(2025, 4, 15),
    "C010": date(2025, 4, 30),
}
CANCEL_RANGE = (date(2025, 5, 1), date(2025, 5, 31))
COLD_PER_CONSUMER = 30
HOT_PER_CONSUMER = 20
COLD_SPACING_DAYS = 6
HOT_SPACING_DAYS = 2
VOLUME_EVENTS = 12
HOT_VOLUME_EVENTS = 8
SDK_FORMAT = JSONFormat()


def _iso(day: date, hour: int = 0, minute: int = 0) -> str:
    return datetime(
        day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc
    ).isoformat().replace("+00:00", "Z")


def _consumer_index(consumer: str) -> int:
    return int(consumer[1:])


def _site_for(consumer: str, volume_index: int) -> str:
    return f"S{_consumer_index(consumer):02d}" + "abcd"[volume_index % 4]


def _cold_name(consumer: str, index: int) -> str:
    return f"{consumer.lower()}-cold-{index:04d}"


def _hot_name(consumer: str, index: int) -> str:
    return f"{consumer.lower()}-hot-{index:04d}"


def _old_schema(consumer: str) -> str:
    return f"https://legacy.example/schemas/{consumer.lower()}/orders.v1.json"


def _new_schema(consumer: str) -> str:
    return f"https://current.example/schemas/{consumer.lower()}/orders.v2.json"


def _write_gzip(lines: Iterable[bytes], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as handle:
            for line in lines:
                handle.write(line)


def _seal(path: Path) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    raw_size = 0
    with gzip.open(path, "rb") as handle:
        for line in handle:
            raw_size += len(line)
    return path.stat().st_size, raw_size, digest.hexdigest()


def _cold_event(
    consumer: str, site: str, stream: str, when: datetime, sequence: int, *,
    migrated_export: bool, dependency: str | None,
) -> bytes:
    attributes: dict[str, Any] = {
        "specversion": "0.3",
        "id": f"{consumer}-{stream}-{sequence:06d}",
        "source": f"urn:site:{site}",
        "type": "com.example.order.replay",
        "time": when,
        "schemaurl": _old_schema(consumer),
        "datacontenttype": "application/json",
        "subject": f"order-{sequence:06d}",
    }
    event_data: dict[str, Any] = {
        "sequence": sequence,
        "payload": f"cold-{consumer}-{sequence:06d}",
        "export_rendered_dataschema": _new_schema(consumer) if migrated_export else None,
    }
    if dependency is not None:
        event_data["replay_dependencies"] = [dependency]
    event = V03CloudEvent(attributes, event_data)
    return SDK_FORMAT.write(event) + b"\n"


def _hot_event(
    consumer: str, site: str, stream: str, when: datetime, sequence: int
) -> bytes:
    attributes: dict[str, Any] = {
        "specversion": "1.0",
        "id": f"{consumer}-{stream}-{sequence:06d}",
        "source": f"urn:site:{site}",
        "type": "com.example.order.live",
        "time": when,
        "dataschema": _new_schema(consumer),
        "datacontenttype": "application/json",
        "subject": f"order-{sequence:06d}",
    }
    event = V1CloudEvent(attributes, {"sequence": sequence, "payload": f"hot-{sequence:06d}"})
    return SDK_FORMAT.write(event) + b"\n"


def _cold_stream(
    consumer: str, index: int, *, migrated_export: bool, dependency: str | None
) -> list[bytes]:
    start = WINDOW_START + timedelta(days=COLD_SPACING_DAYS * index)
    site = _site_for(consumer, index)
    lines: list[bytes] = []
    for offset in range(VOLUME_EVENTS):
        when = datetime(
            start.year, start.month, start.day, tzinfo=timezone.utc
        ) + timedelta(hours=offset * 3)
        lines.append(
            _cold_event(
                consumer,
                site,
                "incident-replay",
                when,
                index * VOLUME_EVENTS + offset,
                migrated_export=migrated_export,
                dependency=dependency,
            )
        )
    return lines


def _hot_stream(consumer: str, index: int) -> list[bytes]:
    start = date(2025, 5, 1) + timedelta(days=HOT_SPACING_DAYS * index)
    site = _site_for(consumer, index + 7)
    lines: list[bytes] = []
    for offset in range(HOT_VOLUME_EVENTS):
        when = datetime(
            start.year, start.month, start.day, tzinfo=timezone.utc
        ) + timedelta(hours=offset * 3)
        lines.append(_hot_event(consumer, site, "live-access", when, index * HOT_VOLUME_EVENTS + offset))
    return lines


def _receipt_event(
    consumer: str,
    receipt_id: str,
    kind: str,
    start: date,
    end: date,
    recorded_at: str,
    signed_at: str,
) -> bytes:
    attributes: dict[str, Any] = {
        "specversion": "1.0",
        "id": receipt_id,
        "source": "urn:governance:coverage",
        "type": f"com.example.coverage.{kind}",
        "time": datetime.fromisoformat(recorded_at.replace("Z", "+00:00")),
        "subject": consumer,
        "dataschema": _new_schema(consumer),
        "consumer": consumer,
        "site": "*",
        "signedat": signed_at,
    }
    payload = {
        "kind": kind,
        "range_start": start.isoformat(),
        "range_end": end.isoformat(),
        "recorded_at": recorded_at,
        "schema_version": "1.0",
        "basis": "signed-new-version",
    }
    event = V1CloudEvent(attributes, payload)
    return SDK_FORMAT.write(event) + b"\n"


@dataclass
class _DraftVolume:
    name: str
    consumer: str
    site: str
    stream: str
    lane: str
    epoch: str
    retention_class: str
    event_count: int
    compressed_size: int
    raw_size: int
    sha256: str


def _write_receipt_log(
    root: Path,
    receipts: list[dict[str, Any]],
    provenance: list[dict[str, Any]],
) -> None:
    receipts_path = root / RECEIPTS
    receipts_path.write_bytes(b"".join(_receipt_event(**item) for item in receipts))
    (root / RECEIPT_PROVENANCE).write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in provenance),
        encoding="utf-8",
    )


def generate(root: Path | str, *, as_of: str = "2025-12-09") -> dict[str, Any]:
    """Materialise the scenario under ``root`` and return its catalog."""

    root = Path(root)
    if root.exists():
        shutil.rmtree(root)
    (root / VOLUMES_DIR).mkdir(parents=True)

    volumes: list[_DraftVolume] = []
    receipt_specs: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []
    receipt_seq = 0

    def add_receipt(consumer: str, kind: str, start: date, end: date, recorded: str, signed: str) -> None:
        nonlocal receipt_seq
        receipt_seq += 1
        receipt_id = f"rc-{consumer.lower()}-{receipt_seq:04d}"
        receipt_specs.append(
            dict(
                consumer=consumer,
                receipt_id=receipt_id,
                kind=kind,
                start=start,
                end=end,
                recorded_at=recorded,
                signed_at=signed,
            )
        )
        provenance.append(
            {
                "receipt_id": receipt_id,
                "signer": "urn:governance:coverage",
                "signature": f"sig-{receipt_id}",
                "signed_at": signed,
                "observed_at": recorded,
                "source_system": "receipt-ledger",
                "schema_version": "1.0",
            }
        )

    for cohort, consumers in COHORTS.items():
        for consumer in consumers:
            for index in range(COLD_PER_CONSUMER):
                name = _cold_name(consumer, index)
                migrated_export = cohort == "migrated_export" and index % 3 == 1
                dependency = None
                if cohort == "hidden_dependency" and index == 18:
                    dependency = f"{consumer.lower()}-cold-0018-hidden"
                    hidden_path = root / VOLUMES_DIR / f"{dependency}.jsonl.gz"
                    _write_gzip(
                        _cold_stream(consumer, index, migrated_export=False, dependency=None),
                        hidden_path,
                    )
                lines = _cold_stream(
                    consumer,
                    index,
                    migrated_export=migrated_export,
                    dependency=dependency,
                )
                path = root / VOLUMES_DIR / f"{name}.jsonl.gz"
                _write_gzip(lines, path)
                compressed_size, raw_size, sha256 = _seal(path)
                epoch = (WINDOW_START + timedelta(days=COLD_SPACING_DAYS * index)).isoformat()
                volumes.append(
                    _DraftVolume(
                        name=name,
                        consumer=consumer,
                        site=_site_for(consumer, index),
                        stream="incident-replay",
                        lane="cold",
                        epoch=epoch,
                        retention_class="cold-replay-only",
                        event_count=VOLUME_EVENTS,
                        compressed_size=compressed_size,
                        raw_size=raw_size,
                        sha256=sha256,
                    )
                )
                if cohort == "cold_corrupt" and index == 24:
                    # Simulate a cold object whose local copy was truncated.  The
                    # catalog still carries the seal of the complete object.
                    with path.open("r+b") as handle:
                        handle.truncate(path.stat().st_size // 2)

            for index in range(HOT_PER_CONSUMER):
                name = _hot_name(consumer, index)
                path = root / VOLUMES_DIR / f"{name}.jsonl.gz"
                _write_gzip(_hot_stream(consumer, index), path)
                compressed_size, raw_size, sha256 = _seal(path)
                epoch = (date(2025, 5, 1) + timedelta(days=HOT_SPACING_DAYS * index)).isoformat()
                volumes.append(
                    _DraftVolume(
                        name=name,
                        consumer=consumer,
                        site=_site_for(consumer, index + 7),
                        stream="live-access",
                        lane="hot",
                        epoch=epoch,
                        retention_class="online",
                        event_count=HOT_VOLUME_EVENTS,
                        compressed_size=compressed_size,
                        raw_size=raw_size,
                        sha256=sha256,
                    )
                )

            if cohort == "clean":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
            elif cohort == "partial":
                add_receipt(consumer, "approve", WINDOW_START, PARTIAL_CUTOFF[consumer], "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
            elif cohort == "late_cancel":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
                add_receipt(consumer, "cancel", CANCEL_RANGE[0], CANCEL_RANGE[1], "2025-07-02T00:00:00Z", "2025-07-01T00:00:00Z")
            elif cohort == "migrated_export":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
            elif cohort == "hidden_dependency":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
            elif cohort == "cold_corrupt":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
            elif cohort == "recovered":
                add_receipt(consumer, "approve", WINDOW_START, WINDOW_END, "2025-01-10T00:00:00Z", "2025-01-08T00:00:00Z")
                add_receipt(consumer, "cancel", CANCEL_RANGE[0], CANCEL_RANGE[1], "2025-03-02T00:00:00Z", "2025-03-01T00:00:00Z")
                add_receipt(consumer, "approve", CANCEL_RANGE[0], CANCEL_RANGE[1], "2025-04-02T00:00:00Z", "2025-04-01T00:00:00Z")

    catalog = {
        "generated_at": _iso(datetime.fromisoformat(as_of).date()),
        "window": {"from": WINDOW_START.isoformat(), "until": WINDOW_END.isoformat()},
        "consumers": [
            {
                "consumer": consumer,
                "signed_version": "1.0",
                "approved_from": WINDOW_START.isoformat(),
                "approved_until": WINDOW_END.isoformat(),
                "lanes": ["cold", "hot"],
                "notes": cohort,
            }
            for cohort, consumers in COHORTS.items()
            for consumer in consumers
        ],
        "volumes": [
            {
                "name": draft.name,
                "consumer": draft.consumer,
                "site": draft.site,
                "stream": draft.stream,
                "lane": draft.lane,
                "epoch": draft.epoch,
                "retention_class": draft.retention_class,
                "event_count": draft.event_count,
                "compressed_size": draft.compressed_size,
                "raw_size": draft.raw_size,
                "sha256": draft.sha256,
            }
            for draft in volumes
        ],
    }
    (root / CATALOG).write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    receipt_specs.sort(key=lambda item: (item["recorded_at"], item["receipt_id"]))
    _write_receipt_log(root, receipt_specs, provenance)

    dashboard = {
        "generated_at": _iso(datetime.fromisoformat(as_of).date()),
        "note": "operational dashboard; not an approval ledger",
        "consumers": {consumer: {"status": "green", "coverage": "100%"} for consumers in COHORTS.values() for consumer in consumers},
    }
    (root / "dashboard.json").write_text(json.dumps(dashboard, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return catalog
