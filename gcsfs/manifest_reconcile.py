"""Multi-region manifest reconciliation.

A delivery batch is described per region by a root manifest that names each
child object together with the generation the region promises. Delivered
objects are read back and only count when the generation actually readable
matches the manifest.

The registry keeps, per region:

* the last manifest fully confirmed readable (the region's settled account),
* the manifest currently being filled, when a newer one has been announced,
* every object generation observed so far and how often it was received/read,
* coverage receipts: every region claiming an ``(object, generation)`` pair
  gets its own receipt even when the payload body is shared between regions.

Settled regions stay settled: redeliveries to a completed region freeze its
receive and read counters while still sharing payloads and receipts. A new
manifest generation reopens the region but keeps the previous confirmed
account visible. A resumed run only needs the still missing
``(object, generation)`` pairs, which ``resume_plan`` returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

OPEN = "open"
COMPLETE = "complete"


@dataclass(frozen=True)
class ZoneReport:
    """Read-only view of one region's reconciliation state."""

    zone: str
    state: str
    manifest_generation: Optional[int]
    manifest: dict[str, int] = field(default_factory=dict)
    confirmed_generation: Optional[int] = None
    confirmed: dict[str, int] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)
    stale: dict[str, int] = field(default_factory=dict)
    received_count: int = 0
    read_count: int = 0


class ZoneStatus:
    """Bookkeeping for a single region."""

    def __init__(self, zone: str):
        self.zone = zone
        self.state = OPEN
        self.manifest_generation: Optional[int] = None
        self.manifest: dict[str, int] = {}
        self.confirmed_generation: Optional[int] = None
        self.confirmed: dict[str, int] = {}
        self.observed: dict[str, int] = {}
        self.received_count = 0
        self.read_count = 0
        self._receipts: set[tuple[str, int]] = set()

    @property
    def receipts(self) -> set[tuple[str, int]]:
        return set(self._receipts)

    @property
    def missing(self) -> dict[str, int]:
        """Promised object generations not readable yet, absent or stale."""
        if self.manifest_generation is None:
            return {}
        return {
            name: generation
            for name, generation in self.manifest.items()
            if self.observed.get(name) != generation
        }

    @property
    def stale(self) -> dict[str, int]:
        """Promised generations whose object is present but reads an older one."""
        return {
            name: generation
            for name, generation in self.manifest.items()
            if name in self.observed and self.observed[name] != generation
        }

    def record_receipt(self, name: str, generation: int) -> None:
        self._receipts.add((name, generation))

    def record_observation(self, name: str, observed_generation: int) -> None:
        self.observed[name] = observed_generation
        self.read_count += 1

    def reconcile(self) -> None:
        """Settles the region when every promised object reads its generation."""
        if self.state == COMPLETE or self.manifest_generation is None:
            return
        if not self.missing:
            self.state = COMPLETE
            self.confirmed_generation = self.manifest_generation
            self.confirmed = dict(self.manifest)

    def report(self) -> ZoneReport:
        return ZoneReport(
            zone=self.zone,
            state=self.state,
            manifest_generation=self.manifest_generation,
            manifest=dict(self.manifest),
            confirmed_generation=self.confirmed_generation,
            confirmed=dict(self.confirmed),
            missing=dict(self.missing),
            stale=dict(self.stale),
            received_count=self.received_count,
            read_count=self.read_count,
        )


class ManifestRegistry:
    """Reconciles root manifests and delivered objects across regions."""

    def __init__(self):
        self._zones: dict[str, ZoneStatus] = {}
        self._payloads: dict[tuple[str, int], Any] = {}
        self._coverage: dict[tuple[str, int], set[str]] = {}

    def _zone(self, zone: str) -> ZoneStatus:
        if zone not in self._zones:
            self._zones[zone] = ZoneStatus(zone)
        return self._zones[zone]

    def apply_manifest(
        self, zone: str, manifest_generation: int, entries: dict[str, int]
    ) -> ZoneReport:
        """Announces the region's root manifest and its promised generations.

        Re-applying the same manifest is harmless: the settled account of an
        earlier generation is retained until every object of the new one reads
        its promised generation.
        """
        status = self._zone(zone)
        same_manifest = (
            status.state == COMPLETE
            and status.manifest_generation == manifest_generation
            and status.manifest == dict(entries)
        )
        for name, generation in dict(entries).items():
            if not isinstance(generation, int):
                raise TypeError(
                    f"Manifest generation for {name!r} must be an int, got {type(generation).__name__}"
                )
            status.record_receipt(name, generation)
            self._coverage.setdefault((name, generation), set()).add(zone)
        if same_manifest:
            return status.report()
        # A new generation reopens a settled region; the previous confirmed
        # account stays visible until the new manifest is fully readable.
        status.state = OPEN
        status.manifest_generation = manifest_generation
        status.manifest = dict(entries)
        status.reconcile()
        return status.report()

    def deliver(
        self,
        zone: str,
        name: str,
        generation: int,
        payload: Any = None,
        *,
        observed_generation: Optional[int] = None,
    ) -> ZoneReport:
        """Records one received child object and the generation actually read.

        ``observed_generation`` differs from ``generation`` when the delivered
        path still serves an older generation. Payloads are stored once per
        ``(name, generation)`` and reused across regions, while each region
        still gets its own coverage receipt.
        """
        if observed_generation is None:
            observed_generation = generation
        status = self._zone(zone)
        key = (name, generation)
        if payload is not None and key not in self._payloads:
            self._payloads[key] = payload
        status.record_receipt(name, generation)
        self._coverage.setdefault(key, set()).add(zone)
        # A settled region stays settled: redeliveries keep its receive and
        # read counters frozen while still sharing payloads and receipts.
        if status.state == COMPLETE:
            return status.report()
        status.received_count += 1
        status.record_observation(name, observed_generation)
        status.reconcile()
        return status.report()

    def is_complete(self, zone: str) -> bool:
        return self._zone(zone).state == COMPLETE

    def report(self, zone: str) -> ZoneReport:
        return self._zone(zone).report()

    def reports(self) -> dict[str, ZoneReport]:
        return {zone: status.report() for zone, status in self._zones.items()}

    def resume_plan(self, zone: str) -> dict[str, int]:
        """Returns the object generations still missing for the next run."""
        return dict(self._zone(zone).missing)

    def coverage_receipts(
        self, name: Optional[str] = None, generation: Optional[int] = None
    ) -> dict[tuple[str, int], list[str]]:
        """Returns the regions holding a receipt for each object generation."""
        receipts = {}
        for (object_name, object_generation), zones in self._coverage.items():
            if name is not None and object_name != name:
                continue
            if generation is not None and object_generation != generation:
                continue
            receipts[(object_name, object_generation)] = sorted(zones)
        return receipts

    def payload(self, name: str, generation: int) -> Any:
        return self._payloads[(name, generation)]

    @property
    def payload_count(self) -> int:
        return len(self._payloads)
