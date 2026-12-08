"""
Independent replay oracle.

Given the same ordered wire stream (and the same verified supplements), this
module rebuilds the expected migration state using its own in-memory
aggregation rules — it never reads the gateway's SQLite store.  The drill
and the crash-recovery tests compare the durable gateway + legacy ledger
against this oracle to prove that recovery or withdrawal converges to the
same complete events and original time evidence as a fresh replay.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from cloudevents.migration.gateway import MigrationGateway
from cloudevents.migration.legacy import LegacyEntryLedger
from cloudevents.migration.signing import TimeSupplement
from cloudevents.migration.time_evidence import (
    STATUS_PENDING,
    STATUS_PROVEN,
    STATUS_SUPPLEMENTED,
    business_date_for,
    parse_time_token,
)
from cloudevents.migration.wire import WireMessage, extract_identity, extract_time_token


@dataclass
class OracleObservation:
    binding: str
    mode: str
    raw_time: str | None
    offset_minutes: int | None
    instant_utc: datetime | None
    fingerprint: str


@dataclass
class OracleState:
    event_key: str
    source: str
    event_id: str
    specversion: str
    observations: list[OracleObservation] = field(default_factory=list)
    supplements: list[TimeSupplement] = field(default_factory=list)

    @property
    def primary_original(self) -> OracleObservation | None:
        return next(
            (item for item in self.observations if item.raw_time is not None), None
        )

    def expected_status(self) -> str:
        if self.supplements:
            return STATUS_SUPPLEMENTED
        if self.primary_original is not None:
            return STATUS_PROVEN
        return STATUS_PENDING

    def expected_business_date(self) -> str | None:
        if self.supplements:
            latest = self.supplements[-1]
            claimed = parse_time_token(latest.time)
            return latest.business_date or business_date_for(
                claimed.instant_utc, claimed.offset_minutes
            )
        primary = self.primary_original
        if primary is not None:
            return business_date_for(primary.instant_utc, primary.offset_minutes)
        return None

    def expected_fact(self) -> dict[str, Any]:
        primary = self.primary_original
        return {
            "event_key": self.event_key,
            "source": self.source,
            "id": self.event_id,
            "specversion": self.specversion,
            "status": self.expected_status(),
            "provable_time": primary.instant_utc.isoformat()
            if primary and primary.instant_utc
            else None,
            "original_time": primary.raw_time if primary else None,
            "original_offset_minutes": primary.offset_minutes if primary else None,
            "business_date": self.expected_business_date(),
            "binding_offsets": {
                binding: next(
                    (
                        obs.offset_minutes
                        for obs in reversed(self.observations)
                        if obs.binding == binding
                    ),
                    None,
                )
                for binding in {obs.binding for obs in self.observations}
            },
            "observation_count": len(self.observations),
        }


def independent_replay(
    wires: Iterable[WireMessage],
    supplements: Iterable[TimeSupplement] = (),
) -> dict[str, OracleState]:
    """Rebuild expected state from a wire stream without touching the store."""
    states: dict[str, OracleState] = {}
    seen_fingerprints: set[str] = set()

    for wire in wires:
        fingerprint = wire.fingerprint()
        if fingerprint in seen_fingerprints:
            continue
        seen_fingerprints.add(fingerprint)

        source, event_id, specversion = extract_identity(wire)
        event_key = f"{source}#{event_id}"
        wire_time = extract_time_token(wire)
        state = states.get(event_key)
        if state is None:
            state = OracleState(
                event_key=event_key,
                source=source,
                event_id=event_id,
                specversion=specversion,
            )
            states[event_key] = state
        state.observations.append(
            OracleObservation(
                binding=wire.binding,
                mode=wire.mode or "structured",
                raw_time=wire_time.raw,
                offset_minutes=wire_time.offset_minutes,
                instant_utc=wire_time.instant_utc,
                fingerprint=fingerprint,
            )
        )

    for supplement in supplements:
        event_key = f"{supplement.event_source}#{supplement.event_id}"
        state = states.get(event_key)
        if state is not None:
            state.supplements.append(supplement)

    return states


def _iso_instant(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compare_gateway_to_replay(
    gateway: MigrationGateway,
    legacy: LegacyEntryLedger,
    wires: Iterable[WireMessage],
    supplements: Iterable[TimeSupplement] = (),
) -> list[str]:
    """
    Compare durable gateway + legacy ledger against the independent replay.

    Returns a list of human-readable mismatches; an empty list means the
    recovered/withdrawn state is exactly consistent with a fresh replay.
    """
    wire_list = list(wires)
    expected = independent_replay(wire_list, supplements)
    mismatches: list[str] = []

    stored_keys = {
        str(row["event_key"])
        for row in gateway.store._query("SELECT event_key FROM events")  # noqa: SLF001
    }

    if set(expected) != stored_keys:
        missing = sorted(set(expected) - stored_keys)
        extra = sorted(stored_keys - set(expected))
        if missing:
            mismatches.append(f"gateway missing keys from replay: {missing[:10]}")
        if extra:
            mismatches.append(f"gateway has unexpected keys: {extra[:10]}")

    supplement_list = list(supplements)

    for event_key, oracle_state in expected.items():
        try:
            fact = gateway.get_time_fact(event_key)
        except Exception as exc:  # noqa: BLE001
            mismatches.append(f"{event_key}: cannot read fact: {exc}")
            continue

        expected_fact = oracle_state.expected_fact()
        actual = fact.to_dict()

        if actual["status"] != expected_fact["status"]:
            mismatches.append(
                f"{event_key}: status {actual['status']!r} != replay "
                f"{expected_fact['status']!r}"
            )
        if actual["business_date"] != expected_fact["business_date"]:
            mismatches.append(
                f"{event_key}: business_date {actual['business_date']!r} != replay "
                f"{expected_fact['business_date']!r}"
            )
        if actual["original_time"] != expected_fact["original_time"]:
            mismatches.append(
                f"{event_key}: original raw time {actual['original_time']!r} != "
                f"replay {expected_fact['original_time']!r}"
            )
        if (
            actual["original_offset_minutes"]
            != expected_fact["original_offset_minutes"]
        ):
            mismatches.append(
                f"{event_key}: original offset {actual['original_offset_minutes']} != "
                f"replay {expected_fact['original_offset_minutes']}"
            )
        actual_instant = _iso_instant(actual["provable_time"])
        expected_instant = _iso_instant(expected_fact["provable_time"])
        if actual_instant != expected_instant:
            mismatches.append(
                f"{event_key}: provable instant {actual_instant} != replay {expected_instant}"
            )
        if len(fact.replicas) != expected_fact["observation_count"]:
            mismatches.append(
                f"{event_key}: observation count {len(fact.replicas)} != replay "
                f"{expected_fact['observation_count']}"
            )
        if fact.binding_offsets() != expected_fact["binding_offsets"]:
            mismatches.append(
                f"{event_key}: binding offsets {fact.binding_offsets()} != replay "
                f"{expected_fact['binding_offsets']}"
            )

        # The old v0.3 entry must hold one original-version projection per key.
        legacy_wire = legacy.get_wire_json(event_key)
        if legacy_wire is None:
            mismatches.append(f"{event_key}: legacy ledger missing projection")
            continue
        try:
            legacy_envelope = json.loads(legacy_wire)
        except ValueError as exc:
            mismatches.append(f"{event_key}: legacy wire not JSON: {exc}")
            continue
        if legacy_envelope.get("specversion") != "0.3":
            mismatches.append(
                f"{event_key}: legacy specversion {legacy_envelope.get('specversion')!r} != '0.3'"
            )
        if legacy_envelope.get("id") != oracle_state.event_id:
            mismatches.append(f"{event_key}: legacy id mismatch")
        if legacy_envelope.get("source") != oracle_state.source:
            mismatches.append(f"{event_key}: legacy source mismatch")

        primary = oracle_state.primary_original
        legacy_time = legacy_envelope.get("time")
        if primary is None:
            if "time" in legacy_envelope:
                mismatches.append(
                    f"{event_key}: pending event was stamped with time "
                    f"{legacy_envelope['time']!r} in legacy v0.3 projection"
                )
        else:
            if not isinstance(legacy_time, str):
                mismatches.append(f"{event_key}: legacy projection lost original time")
            else:
                legacy_wire_time = parse_time_token(legacy_time)
                if legacy_wire_time.instant_utc != primary.instant_utc:
                    mismatches.append(
                        f"{event_key}: legacy time instant "
                        f"{legacy_wire_time.instant_utc} != {primary.instant_utc}"
                    )
                if legacy_wire_time.offset_minutes != primary.offset_minutes:
                    mismatches.append(
                        f"{event_key}: legacy time offset "
                        f"{legacy_wire_time.offset_minutes} != {primary.offset_minutes}"
                    )

    if legacy.count() != len(expected):
        mismatches.append(
            f"legacy count {legacy.count()} != replay identities {len(expected)}"
        )

    pending_outbox = gateway.store.count_outbox("PENDING")
    if pending_outbox:
        mismatches.append(f"{pending_outbox} outbox rows still pending after recovery")

    return mismatches
