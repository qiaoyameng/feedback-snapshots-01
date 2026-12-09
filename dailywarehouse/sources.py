# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Signed source bundles for the two feed routes.

Each source family publishes one signed manifest per warehouse volume.
A volume manifest lists the parts that make up the volume, each with its
lane, signed row count and starting row number within the lane.  The
manifest is signed with an HMAC over a deterministic JSON rendering, and
the bundle of manifests is signed again with an envelope signature.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from dataclasses import field
from typing import Iterable
from typing import Mapping

MANIFEST_DOMAIN = b"dailywarehouse.volume-manifest.v1\n"
BUNDLE_DOMAIN = b"dailywarehouse.bundle.v1\n"


def _canonical(document: Mapping[str, object]) -> bytes:
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _sign(key: bytes, domain: bytes, document: Mapping[str, object]) -> str:
    return hmac.new(key, domain + _canonical(document), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class PartRef:
    """One signed file carrying ``rows`` rows starting at ``start_row``."""

    name: str
    lane: str
    path: str
    rows: int
    start_row: int

    def to_document(self) -> dict[str, object]:
        return {
            "name": self.name,
            "lane": self.lane,
            "path": self.path,
            "rows": self.rows,
            "start_row": self.start_row,
        }


@dataclass(frozen=True)
class VolumeManifest:
    source: str
    revision_id: str
    warehouse: str
    volume: int
    parts: tuple[PartRef, ...]
    manifest_path: str = ""
    signature: str = ""

    @property
    def rows(self) -> int:
        return sum(part.rows for part in self.parts)

    def document(self) -> dict[str, object]:
        return {
            "source": self.source,
            "revision_id": self.revision_id,
            "warehouse": self.warehouse,
            "volume": self.volume,
            "parts": [part.to_document() for part in self.parts],
        }

    def signed(self, key: bytes) -> "VolumeManifest":
        return VolumeManifest(
            source=self.source,
            revision_id=self.revision_id,
            warehouse=self.warehouse,
            volume=self.volume,
            parts=self.parts,
            manifest_path=self.manifest_path,
            signature=_sign(key, MANIFEST_DOMAIN, self.document()),
        )

    def verify(self, key: bytes) -> bool:
        return hmac.compare_digest(
            self.signature, _sign(key, MANIFEST_DOMAIN, self.document())
        )


@dataclass
class SourceBundle:
    source: str
    revision_id: str
    signing_sequence: int
    volumes: dict[int, VolumeManifest] = field(default_factory=dict)
    warehouse: str = ""

    def document(self) -> dict[str, object]:
        return {
            "source": self.source,
            "revision_id": self.revision_id,
            "warehouse": self.warehouse,
            "signing_sequence": self.signing_sequence,
            "volumes": [
                {
                    "volume": volume,
                    "manifest_path": manifest.manifest_path,
                    "signature": manifest.signature,
                }
                for volume, manifest in sorted(self.volumes.items())
            ],
        }

    def sign(self, key: bytes) -> str:
        return _sign(key, BUNDLE_DOMAIN, self.document())


class SourceSet:
    """The two signed bundles that together define one candidate input."""

    def __init__(
        self,
        key: bytes,
        bundles: Mapping[str, SourceBundle],
        expected_volumes: Mapping[str, Iterable[int]],
    ) -> None:
        self.key = key
        self.bundles = dict(bundles)
        self.expected_volumes = {
            source: list(volumes) for source, volumes in expected_volumes.items()
        }

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.bundles))

    def bundle(self, source: str) -> SourceBundle:
        return self.bundles[source]

    def signature(self, source: str) -> str:
        return self.bundles[source].sign(self.key)

    def manifest(self, source: str, volume: int) -> VolumeManifest:
        return self.bundles[source].volumes[volume]

    def verify(self, source: str, volume: int) -> bool:
        return self.bundles[source].volumes[volume].verify(self.key)

    def summary(self) -> dict[str, object]:
        return {
            "sources": {
                source: {
                    "revision_id": bundle.revision_id,
                    "signing_sequence": bundle.signing_sequence,
                    "bundle_signature": bundle.sign(self.key),
                }
                for source, bundle in self.bundles.items()
            },
            "expected_volumes": self.expected_volumes,
        }
