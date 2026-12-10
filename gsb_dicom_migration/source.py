"""Loading and context-aware reading of incoming DICOM originals.

The crucial rule from the task: an incoming file may be Implicit VR, and some
old private sub-items can only be made explicit by combining the bytes with
*their own source file* -- i.e. the Private Creator declarations carried in
that file plus the device-sheet / old-station declarations bound to that
creator.  A global dictionary guess is deliberately never used for these
fields.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .stream import (
    CreatorDeclaration,
    Leaf,
    Node,
    discover_creators,
    find_leaf,
    parse_dataset,
    split_file,
)
from .tags import (
    EXPLICIT_VR_LITTLE_ENDIAN,
    IMPLICIT_VR_LITTLE_ENDIAN,
    TagPath,
    tag_hex,
)


@dataclass
class SourceDocument:
    path: Path
    data: bytes
    meta_bytes: bytes
    transfer_syntax: str | None
    implicit: bool
    nodes: list[Node]
    creators: list[CreatorDeclaration] = field(default_factory=list)
    vr_hints: dict[int, str] = field(default_factory=dict)

    @classmethod
    def load(
        cls,
        path: str | Path,
        vr_hints: dict[int, str] | None = None,
        data: bytes | None = None,
    ) -> "SourceDocument":
        file_path = Path(path)
        raw = data if data is not None else file_path.read_bytes()
        dataset_start, meta_bytes, ts = split_file(raw)
        dataset = raw[dataset_start:]
        implicit = ts in (None, IMPLICIT_VR_LITTLE_ENDIAN)
        # Only Little Endian encodings are supported by the byte editor.
        if ts and ts not in (
            IMPLICIT_VR_LITTLE_ENDIAN,
            EXPLICIT_VR_LITTLE_ENDIAN,
        ):
            raise ValueError(f"Unsupported transfer syntax {ts} for {file_path}")
        hints = dict(vr_hints or {})
        nodes = parse_dataset(dataset, implicit, hints)
        creators = discover_creators(nodes)
        return cls(
            path=file_path,
            data=raw,
            meta_bytes=meta_bytes,
            transfer_syntax=ts,
            implicit=implicit,
            nodes=nodes,
            creators=creators,
            vr_hints=hints,
        )

    def creator_strings(self) -> list[str]:
        return [c.creator for c in self.creators]

    def creator_at(self, group: int, slot: int) -> CreatorDeclaration | None:
        for declaration in self.creators:
            if declaration.group == group and declaration.slot == slot:
                return declaration
        return None

    def leaf_at(self, locator: TagPath) -> Leaf:
        return find_leaf(self.nodes, locator)

    def read(self, locator: TagPath, vr: str) -> Any:
        leaf = self.leaf_at(locator)
        return leaf.decode(vr)

    def raw_element(self, locator: TagPath) -> bytes:
        return self.leaf_at(locator).raw or b""

    def pydicom_dataset(self):
        """High-level pydicom view (used for independent cross-validation)."""
        import pydicom

        return pydicom.dcmread(io.BytesIO(self.data))

    def summary(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "bytes": len(self.data),
            "transfer_syntax": self.transfer_syntax,
            "implicit_vr": self.implicit,
            "creators": [
                {
                    "group": f"{c.group:04X}",
                    "slot": f"{c.slot:02X}",
                    "creator": c.creator,
                    "path": [tag_hex(s) if isinstance(s, int) else [tag_hex(s[0]), s[1]] for s in c.path],
                }
                for c in self.creators
            ],
        }
