"""
Deterministic mixed-batch generator for migration drills and tests.

Every generated :class:`WireMessage` is produced by the real SDK binding
encoders (``cloudevents.core.bindings.http`` / ``kafka``) from real v0.3/v1
CloudEvent objects, then adapted to :class:`WireMessage`.  The batch mixes:

- both spec versions (``0.3`` legacy and ``1.0`` new);
- both actual bindings (HTTP and Kafka) and both content modes
  (binary headers and structured JSON body);
- non-zero UTC offsets on time tokens (``+08:00``, ``+05:30``, ``-05:00``
  ...) and ``Z``;
- historical messages with NO explicit business time (the pending case);
- the same identity delivered through both bindings as replica copies;
- exact duplicate deliveries for idempotency checks.

The generator is seed-deterministic so a crashed worker and the parent
recovery process can regenerate the identical stream for an independent
replay comparison.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from dateutil.parser import isoparse

from cloudevents.core.base import BaseCloudEvent
from cloudevents.core.bindings import http as core_http
from cloudevents.core.bindings import kafka as core_kafka
from cloudevents.core.v03.event import CloudEvent as CloudEventV03
from cloudevents.core.v1.event import CloudEvent as CloudEventV1
from cloudevents.migration.time_evidence import (
    BINDING_HTTP,
    BINDING_KAFKA,
    SPECVERSION_V03,
    SPECVERSION_V1,
)
from cloudevents.migration.wire import (
    WireMessage,
    extract_identity,
    extract_time_token,
    from_core_http,
    from_core_kafka,
)

SOURCES = ("/svc/orders", "/svc/payments", "/svc/inventory")
OFFSETS = ("+08:00", "+05:30", "-05:00", "+09:00", "+02:00", "Z", "+00:00")

# (specversion, binding, mode) templates used for the primary stream.
COMBOS: tuple[tuple[str, str, str], ...] = (
    (SPECVERSION_V1, BINDING_HTTP, "structured"),
    (SPECVERSION_V1, BINDING_HTTP, "binary"),
    (SPECVERSION_V1, BINDING_KAFKA, "structured"),
    (SPECVERSION_V1, BINDING_KAFKA, "binary"),
    (SPECVERSION_V03, BINDING_HTTP, "structured"),
    (SPECVERSION_V03, BINDING_HTTP, "binary"),
    (SPECVERSION_V03, BINDING_KAFKA, "structured"),
    (SPECVERSION_V03, BINDING_KAFKA, "binary"),
)

# Replica template for cross-binding identities: opposite binding and mode
# from the primary template index (defined per primary combo below).
REPLICA_COMBO: dict[int, tuple[str, str, str]] = {
    0: (SPECVERSION_V1, BINDING_KAFKA, "binary"),
    1: (SPECVERSION_V1, BINDING_KAFKA, "structured"),
    2: (SPECVERSION_V1, BINDING_HTTP, "binary"),
    3: (SPECVERSION_V1, BINDING_HTTP, "structured"),
    4: (SPECVERSION_V03, BINDING_KAFKA, "binary"),
    5: (SPECVERSION_V03, BINDING_KAFKA, "structured"),
    6: (SPECVERSION_V03, BINDING_HTTP, "binary"),
    7: (SPECVERSION_V03, BINDING_HTTP, "structured"),
}


@dataclass
class MixedBatch:
    wires: list[WireMessage]
    seed: int
    events: int
    pending_keys: list[str] = field(default_factory=list)
    proven_keys: list[str] = field(default_factory=list)
    cross_replica_keys: list[str] = field(default_factory=list)
    duplicate_count: int = 0

    @property
    def unique_keys(self) -> list[str]:
        seen: list[str] = []
        for wire in self.wires:
            source, event_id, _ = extract_identity(wire)
            key = f"{source}#{event_id}"
            if key not in seen:
                seen.append(key)
        return seen


def deterministic_time_token(index: int, rng: random.Random) -> str:
    month = 1 + (index % 11)
    day = 1 + (index * 7 % 28)
    hour = index % 24
    minute = (index * 13) % 60
    second = (index * 29) % 60
    offset = rng.choice(OFFSETS)
    return f"2026-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}{offset}"


def build_event(
    *,
    specversion: str,
    event_id: str,
    source: str,
    token: str | None,
    index: int,
) -> BaseCloudEvent:
    attributes: dict[str, Any] = {
        "id": event_id,
        "source": source,
        "type": "com.gsb.migration.batch",
        "specversion": specversion,
        "datacontenttype": "application/json",
        "subject": f"order-{index % 1000}",
    }
    if token is not None:
        attributes["time"] = isoparse(token)
    if specversion == SPECVERSION_V03:
        attributes["schemaurl"] = f"https://schemas.gsb.example/order-v03/{index % 3}"
    data = {
        "seq": index,
        "kind": "order",
        "amount": index % 10000,
        "currency": "CNY",
        "items": [{"sku": f"SKU-{index % 500}", "qty": (index % 5) + 1}],
        "trace": f"trace-{seedless(index)}",
    }
    event_class = CloudEventV03 if specversion == SPECVERSION_V03 else CloudEventV1
    event = event_class(attributes=attributes, data=data)
    if token is None:
        # Remove the constructor's synthetic now() default so the encoded
        # wire genuinely has no time attribute (historical no-time message).
        event._attributes.pop("time", None)
    return event


def seedless(index: int) -> str:
    return f"{index:08d}"


def encode_wire(event: BaseCloudEvent, combo: tuple[str, str, str]) -> WireMessage:
    _, binding, mode = combo
    if binding == BINDING_HTTP:
        http_message = (
            core_http.to_structured_event(event)
            if mode == "structured"
            else core_http.to_binary_event(event)
        )
        return from_core_http(http_message)
    kafka_message = (
        core_kafka.to_structured_event(event)
        if mode == "structured"
        else core_kafka.to_binary_event(event)
    )
    return from_core_kafka(kafka_message)


def make_legacy_pending_wire(
    index: int, *, source: str = "/svc/legacy-archive"
) -> WireMessage:
    """Build a fresh v0.3 historical message with no business time."""
    event = build_event(
        specversion=SPECVERSION_V03,
        event_id=f"legacy-pending-{index:06d}",
        source=source,
        token=None,
        index=10_000_000 + index,
    )
    return encode_wire(event, (SPECVERSION_V03, BINDING_HTTP, "structured"))


def make_signed_style_supplement_time(index: int, *, offset: str = "+08:00") -> str:
    return f"2026-12-09T{10 + (index % 8):02d}:{(index * 7) % 60:02d}:00{offset}"


def generate_mixed_batch(
    count: int,
    *,
    seed: int = 20261209,
    cross_replicas: int | None = None,
    missing_ratio: float = 0.15,
    duplicate_ratio: float = 0.02,
) -> MixedBatch:
    """
    Generate a deterministic mixed batch of ``count`` primary messages.

    ``cross_replicas`` defaults to ``min(1000, count)`` and adds a second
    binding replica for that many leading identities.  Exact duplicate
    deliveries are appended at the end at ``duplicate_ratio`` of ``count``.
    """
    rng = random.Random(seed)
    if cross_replicas is None:
        cross_replicas = min(1000, count)
    duplicate_count = int(count * duplicate_ratio)

    wires: list[WireMessage] = []
    pending_keys: list[str] = []
    proven_keys: list[str] = []
    cross_keys: list[str] = []

    for index in range(count):
        source = SOURCES[index % len(SOURCES)]
        event_id = f"evt-{seed}-{index:08d}"
        combo_index = rng.randrange(len(COMBOS))
        combo = COMBOS[combo_index]
        missing = rng.random() < missing_ratio
        token = None if missing else deterministic_time_token(index, rng)

        event = build_event(
            specversion=combo[0],
            event_id=event_id,
            source=source,
            token=token,
            index=index,
        )
        wire = encode_wire(event, combo)
        wires.append(wire)

        key = f"{source}#{event_id}"
        if missing:
            if key not in pending_keys:
                pending_keys.append(key)
        else:
            if key not in proven_keys:
                proven_keys.append(key)

        if index < cross_replicas:
            replica_combo = REPLICA_COMBO[combo_index]
            replica_wire = encode_wire(event, replica_combo)
            wires.append(replica_wire)
            cross_keys.append(key)

    base_length = len(wires)
    duplicate_sources = [rng.randrange(base_length) for _ in range(duplicate_count)]
    for source_index in duplicate_sources:
        wires.append(wires[source_index])

    return MixedBatch(
        wires=wires,
        seed=seed,
        events=count,
        pending_keys=pending_keys,
        proven_keys=proven_keys,
        cross_replica_keys=cross_keys,
        duplicate_count=duplicate_count,
    )


def batch_summary(batch: MixedBatch) -> dict[str, int]:
    bindings = {BINDING_HTTP: 0, BINDING_KAFKA: 0}
    modes = {"binary": 0, "structured": 0}
    versions = {SPECVERSION_V03: 0, SPECVERSION_V1: 0}
    for wire in batch.wires:
        bindings[wire.binding] = bindings.get(wire.binding, 0) + 1
        modes[wire.mode or "structured"] = modes.get(wire.mode or "structured", 0) + 1
        _, _, specversion = extract_identity(wire)
        versions[specversion] = versions.get(specversion, 0) + 1
        _ = extract_time_token(wire)
    return {
        "wires": len(batch.wires),
        "unique_identities": len(batch.unique_keys),
        "pending_identities": len(batch.pending_keys),
        "proven_identities": len(batch.proven_keys),
        "cross_replica_identities": len(batch.cross_replica_keys),
        "duplicate_copies": batch.duplicate_count,
        **{f"binding_{key}": value for key, value in bindings.items()},
        **{f"mode_{key}": value for key, value in modes.items()},
        **{f"spec_{key}": value for key, value in versions.items()},
    }
