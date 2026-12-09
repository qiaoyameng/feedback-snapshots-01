# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Operational wiring between signed bundles and the control plane."""

from __future__ import annotations

from typing import Iterable
from typing import Mapping
from typing import Sequence

from .ingest import compile_volume
from .ingest import replace_volume_part
from .sources import PartRef
from .sources import SourceSet
from .sources import VolumeManifest
from .store import BatchStore
from .store import VolumeRecord

FEED = "feed"
PLATFORM = "platform"


class WarehouseService:
    """Drive staging, late volume delivery, replacement, accept and publish."""

    def __init__(
        self,
        store: BatchStore,
        sources: SourceSet,
        root: str,
        warehouse: str,
    ) -> None:
        self.store = store
        self.sources = sources
        self.root = root
        self.warehouse = warehouse

    # -- staging ---------------------------------------------------------

    def stage_candidate(
        self,
        batch_tag: str,
        volumes: Iterable[VolumeManifest],
        *,
        expected: Mapping[str, Sequence[int]],
        ingested_under_revision: str,
    ) -> int:
        """Compile and stage the supplied manifests as a new candidate."""
        records: list[VolumeRecord] = []
        for manifest in volumes:
            records.append(
                compile_volume(
                    self.root,
                    manifest.source,
                    manifest,
                    ingested_under_revision=ingested_under_revision,
                )
            )
        summary = self.sources.summary()
        summary["expected_volumes"] = {
            source: list(labels) for source, labels in expected.items()
        }
        summary["warehouse"] = self.warehouse
        manifests = {
            source: {
                volume: manifest
                for volume, manifest in self.sources.bundle(source).volumes.items()
                if volume in set(expected.get(source, ()))
            }
            for source in self.sources.names
        }
        signatures = {
            source: self.sources.signature(source) for source in self.sources.names
        }
        return self.store.create_candidate(
            batch_tag=batch_tag,
            summary=summary,
            source_manifests=manifests,
            bundle_signatures=signatures,
            volumes=records,
        )

    def deliver_volumes(
        self,
        batch_id: int,
        manifests: Iterable[VolumeManifest],
        *,
        ingested_under_revision: str,
    ) -> list[VolumeRecord]:
        """Stage volumes that were missing, without touching staged ones."""
        records = [
            compile_volume(
                self.root,
                manifest.source,
                manifest,
                ingested_under_revision=ingested_under_revision,
            )
            for manifest in manifests
        ]
        self.store.add_volumes(batch_id, records)
        return records

    def replace_part(
        self,
        batch_id: int,
        source: str,
        volume: int,
        manifest: VolumeManifest,
        replacement: PartRef,
        previous: VolumeRecord,
    ) -> VolumeRecord:
        """Rewrite only the replaced part's slice of a staged volume."""
        record = replace_volume_part(
            self.root, previous, manifest, replacement
        )
        self.store.replace_part(batch_id, record, replacement.name)
        return record

    # -- lifecycle -------------------------------------------------------

    def accept(self, batch_id: int) -> dict[str, object]:
        self.store.refresh_verification(batch_id)
        return self.store.accept(batch_id)

    def publish(self, batch_id: int) -> dict[str, object]:
        return self.store.publish(batch_id)

    def status(self, batch_id: int) -> dict[str, object]:
        return self.store.candidate_status(batch_id)

    def missing_report(self, batch_id: int) -> list[dict[str, object]]:
        return self.store.missing_report(batch_id)
