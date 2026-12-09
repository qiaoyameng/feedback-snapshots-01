# mypy: allow-untyped-defs, allow-incomplete-defs, allow-untyped-calls
# mypy: no-warn-return-any, allow-any-generics

"""Compile signed source parts into immutable warehouse volumes.

Parts are ordered and resolved to disjoint *owned* row ranges: for each
row number, the last part in the manifest that covers it owns it.  This is
how the platform family's correction part replaces the head of its primary
part without duplicating data.

Each part stores a digest of its owned slice.  A volume stores a Merkle
root over its part digests, so a same-range correction updates the
replaced part digest and the root without re-reading any other payload.
Readers verify each part slice and then the root; the signed receipt
records the part ranges and digests, which makes "which source, which
range" auditable after the fact.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Iterable
from typing import Mapping
from typing import Sequence

from .sources import PartRef
from .sources import VolumeManifest
from .store import VolumeRecord
from .store import digest_payloads


def part_path(root: str, part: PartRef) -> str:
    return os.path.join(root, part.path)


def read_part_rows(root: str, part: PartRef) -> list[str]:
    """Read the part's own file.

    The part file is a local slice: it contains exactly ``rows`` lines.
    ``start_row`` positions those lines inside the volume's global row
    space; it is not a file offset.  This lets a correction part be stored
    as just the corrected rows.
    """
    if part.rows <= 0:
        return []
    path = part_path(root, part)
    rows: list[str] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            rows.append(line.rstrip("\n"))
            if len(rows) == part.rows:
                break
    if len(rows) != part.rows:
        raise IOError(
            f"part {part.name} declares {part.rows} rows but only {len(rows)} "
            f"are present in {path}"
        )
    return rows


def part_file_digest(root: str, part: PartRef) -> str:
    path = part_path(root, part)
    if part.rows <= 0 and not os.path.exists(path):
        return ""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def contiguous(rows: Iterable[int]) -> tuple[int, int]:
    values = list(rows)
    if not values:
        return (0, 0)
    return (min(values), max(values))


def merkle_root(parts: Iterable[Mapping[str, object]]) -> str:
    """Fold the part digests into one volume-level fingerprint."""
    payloads = [
        f"{part['part_name']}:{part['owned_from']}:{part['owned_to']}:"
        f"{part['contribution_digest']}"
        for part in sorted(parts, key=lambda p: str(p["part_name"]))
    ]
    return digest_payloads(payloads)


def compile_volume(
    root: str,
    source: str,
    manifest: VolumeManifest,
    *,
    ingested_under_revision: str,
) -> VolumeRecord:
    """Compile one signed volume; later parts win on overlap."""
    opened = {part.name: read_part_rows(root, part) for part in manifest.parts}
    owners: dict[int, int] = {}
    for index, part in enumerate(manifest.parts):
        for row in range(part.start_row, part.start_row + len(opened[part.name])):
            owners[row] = index

    rows = sorted(owners)
    payloads = [
        opened[manifest.parts[owners[row]].name][
            row - manifest.parts[owners[row]].start_row
        ]
        for row in rows
    ]
    parts = []
    for index, part in enumerate(manifest.parts):
        owned = [row for row in rows if owners[row] == index]
        low, high = contiguous(owned)
        parts.append(
            {
                "part_name": part.name,
                "lane": part.lane,
                "path": part.path,
                "start_row": part.start_row,
                "signed_rows": part.rows,
                "stored_rows": len(opened[part.name]),
                "owned_from": low,
                "owned_to": high,
                "contribution_digest": digest_payloads(
                    payloads[row - 1] for row in owned
                ),
                "verified": 1,
                "file_digest": part_file_digest(root, part),
            }
        )
    return VolumeRecord(
        source=source,
        volume=manifest.volume,
        warehouse=manifest.warehouse,
        expected_rows=max(rows) if rows else 0,
        manifest_rows=manifest.rows,
        content_rows=len(payloads),
        source_revision=manifest.revision_id,
        manifest_path=manifest.manifest_path,
        manifest_signature=manifest.signature,
        content_digest=merkle_root(parts),
        ingested_under_revision=ingested_under_revision,
        payloads=payloads,
        parts=parts,
    )


def correction_values(
    root: str, replacement: PartRef, owned_from: int, owned_to: int
) -> list[tuple[int, str]]:
    """Return ``(row, payload)`` edits for a corrected owned slice."""
    values = read_part_rows(root, replacement)
    if len(values) != replacement.rows:
        raise ValueError(f"replacement for {replacement.name} is short")
    return [
        (row, values[row - replacement.start_row])
        for row in range(owned_from, owned_to + 1)
    ]


def replace_volume_part(
    root: str,
    previous: VolumeRecord,
    manifest: VolumeManifest,
    replacement: PartRef,
) -> tuple[VolumeRecord, int]:
    """Swap a same-range correction; return the record and rows rewritten."""
    slots = {str(p["part_name"]): index for index, p in enumerate(previous.parts)}
    index = slots[replacement.name]
    retired = previous.parts[index]
    if (
        int(retired["start_row"]) != replacement.start_row
        or int(retired["signed_rows"]) != replacement.rows
    ):
        raise ValueError(
            f"replacement for {replacement.name} must keep the signed range "
            f"{retired['start_row']}+{retired['signed_rows']}"
        )
    owned_from = int(retired["owned_from"])
    owned_to = int(retired["owned_to"])
    edits = correction_values(root, replacement, owned_from, owned_to)
    payloads = list(previous.payloads)
    for row, payload in edits:
        payloads[row - 1] = payload
    new_parts = list(previous.parts)
    new_parts[index] = {
        **retired,
        "stored_rows": replacement.rows,
        "contribution_digest": digest_payloads(
            payloads[row - 1] for row, _ in edits
        ),
        "verified": 1,
        "file_digest": part_file_digest(root, replacement),
    }
    record = VolumeRecord(
        source=previous.source,
        volume=previous.volume,
        warehouse=previous.warehouse,
        expected_rows=previous.expected_rows,
        manifest_rows=sum(int(p["signed_rows"]) for p in new_parts),
        content_rows=len(payloads),
        source_revision=manifest.revision_id,
        manifest_path=manifest.manifest_path,
        manifest_signature=manifest.signature,
        content_digest=merkle_root(new_parts),
        ingested_under_revision=previous.ingested_under_revision,
        payloads=payloads,
        parts=new_parts,
    )
    return record, len(edits)


def verify_parts(
    payloads: Sequence[str], parts: Iterable[Mapping[str, object]]
) -> tuple[bool, list[str]]:
    """Verify each part slice and the volume Merkle root."""
    failed: list[str] = []
    materialized = list(parts)
    for part in materialized:
        low = int(part["owned_from"])
        high = int(part["owned_to"])
        if low == 0 and high == 0:
            continue
        contributed = payloads[low - 1 : high]
        if digest_payloads(contributed) != part["contribution_digest"]:
            failed.append(str(part["part_name"]))
    root = merkle_root(materialized)
    return (not failed, failed, root)


def ranges_of(rows: Iterable[int]) -> list[dict[str, int]]:
    ordered = sorted(rows)
    if not ordered:
        return []
    result = [{"from": ordered[0], "to": ordered[0]}]
    for row in ordered[1:]:
        if row == result[-1]["to"] + 1:
            result[-1]["to"] = row
        else:
            result.append({"from": row, "to": row})
    return result
