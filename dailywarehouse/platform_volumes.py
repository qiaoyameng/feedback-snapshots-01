# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""The platform source family, its replacement parts and revision ledger.

Every platform volume is delivered as a stable primary part plus a
correction part that covers the head of the primary part.  The correction
may be empty.  Both are signed.

Replacements are produced the way a real feed would report them: the
retired part's *file* is replaced with the same signed range and a new
revision id, while the previously signed manifest stays in the ledger
history.  Revision withdrawal is a separate ledger event with no file
change at all: the candidate's source revision is simply retired.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable
from typing import Mapping

from .ingest import ranges_of
from .sources import PartRef
from .sources import VolumeManifest


@dataclass(frozen=True)
class LedgerEntry:
    source: str
    revision_id: str
    revision: int
    effective_revision: int
    state: str


def is_live(entries: Iterable[LedgerEntry], revision_id: str) -> bool:
    relevant = [e for e in entries if e.revision_id == revision_id]
    if not relevant:
        return False
    signed_at = min(e.revision for e in relevant if e.state == "signed")
    latest = max(relevant, key=lambda e: e.revision)
    return latest.state == "live" and latest.effective_revision >= signed_at


class PlatformFeed:
    """Materialize the platform parts on disk and track its ledger."""

    source = "platform"

    def __init__(
        self,
        root: str,
        warehouse: str,
        volume_rows: Mapping[int, int],
        primary_fraction: float = 0.4,
    ) -> None:
        self.root = root
        self.warehouse = warehouse
        self.volume_rows = dict(volume_rows)
        self.primary_fraction = primary_fraction
        self.ledger: list[LedgerEntry] = []
        self._seq = 3000
        self.correction_rows: dict[int, int] = {}
        self.revision_id = "platform-r1"

    def next_revision(self) -> int:
        self._seq += 100
        return self._seq

    def split(self, volume: int) -> tuple[int, int]:
        """Return ``(primary_rows, correction_rows)`` for the volume."""
        total = self.volume_rows[volume]
        correction = max(1, int(total * self.primary_fraction))
        return (total, correction)

    def part_paths(self, volume: int) -> tuple[str, str]:
        directory = os.path.join("volumes", "platform")
        return (
            os.path.join(directory, f"v{volume}.primary.txt"),
            os.path.join(directory, f"v{volume}.correction.txt"),
        )

    def write_volume(self, volume: int, batch_tag: str, rows: list[str]) -> None:
        """Write the primary part and a full initial correction part."""
        primary_path, correction_path = self.part_paths(volume)
        self._write_lines(primary_path, rows)
        primary_rows, correction_rows = self.split(volume)
        correction = rows[primary_rows - correction_rows:]
        self._write_lines(correction_path, correction)
        self.correction_rows[volume] = correction_rows

    def _write_lines(self, relative: str, rows: Iterable[str]) -> None:
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(row + "\n")

    def manifest(
        self,
        volume: int,
        revision_id: str,
        signature_key,
    ) -> VolumeManifest:
        primary_path, correction_path = self.part_paths(volume)
        primary_rows, correction_rows = self.split(volume)
        primary = PartRef(
            name=f"platform-v{volume}-primary",
            lane="primary",
            path=primary_path,
            rows=primary_rows,
            start_row=1,
        )
        correction = PartRef(
            name=f"platform-v{volume}-correction",
            lane="correction",
            path=correction_path,
            rows=correction_rows,
            start_row=primary_rows - correction_rows + 1,
        )
        manifest_path = os.path.join(
            "manifests", "platform", f"v{volume}.{revision_id}.json"
        )
        return VolumeManifest(
            source=self.source,
            revision_id=revision_id,
            warehouse=self.warehouse,
            volume=volume,
            parts=(primary, correction),
            manifest_path=manifest_path,
        ).signed(signature_key)

    def publish_revision(self, batch_tag: str, volumes: Iterable[int], key) -> dict:
        revision = self.next_revision()
        self.revision_id = f"platform-r{revision}"
        self.ledger.append(
            LedgerEntry(
                self.source,
                self.revision_id,
                revision,
                revision,
                "signed",
            )
        )
        self.ledger.append(
            LedgerEntry(
                self.source,
                self.revision_id,
                revision,
                revision,
                "live",
            )
        )
        manifests = {}
        for volume in volumes:
            manifests[volume] = self.manifest(volume, self.revision_id, key)
        return manifests

    def withdraw_revision(self) -> int:
        revision = self.next_revision()
        self.ledger.append(
            LedgerEntry(self.source, self.revision_id, revision, 0, "withdrawn")
        )
        return revision

    def restore_revision(self) -> int:
        revision = self.next_revision()
        self.ledger.append(
            LedgerEntry(self.source, self.revision_id, revision, revision, "live")
        )
        return revision

    def replace_correction(
        self, volume: int, rows: list[str], key
    ) -> tuple[VolumeManifest, PartRef]:
        """Replace the correction part's file with corrected rows.

        The signed range stays identical, so only the correction slice of
        the volume needs to be rewritten.
        """
        primary_path, correction_path = self.part_paths(volume)
        correction_rows = len(rows)
        self._write_lines(correction_path, rows)
        self.correction_rows[volume] = correction_rows
        revision = self.next_revision()
        self.revision_id = f"platform-r{revision}"
        self.ledger.append(
            LedgerEntry(self.source, self.revision_id, revision, revision, "live")
        )
        primary_rows, _ = self.split(volume)
        correction = PartRef(
            name=f"platform-v{volume}-correction",
            lane="correction",
            path=correction_path,
            rows=correction_rows,
            start_row=primary_rows - correction_rows + 1,
        )
        manifest = self.manifest(volume, self.revision_id, key)
        manifest = VolumeManifest(
            source=manifest.source,
            revision_id=manifest.revision_id,
            warehouse=manifest.warehouse,
            volume=volume,
            parts=(manifest.parts[0], correction),
            manifest_path=manifest.manifest_path,
        ).signed(key)
        return manifest, correction

    def ledger_rows(self) -> list[tuple]:
        return [
            (
                entry.source,
                entry.revision_id,
                entry.revision,
                entry.effective_revision,
                entry.state,
            )
            for entry in self.ledger
        ]


def overlapping_ranges(
    start: int, rows: int, correction_rows: int
) -> dict[str, object]:
    correction_start = start + rows - correction_rows
    return {
        "primary": {"from": start, "to": start + rows - 1},
        "correction": {"from": correction_start, "to": start + rows - 1},
        "corrected_span": {
            "from": correction_start,
            "to": start + rows - 1,
            "rows": correction_rows,
        },
        "covered": ranges_of(range(start, start + rows)),
    }
