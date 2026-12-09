"""Rehearsal for merging two legacy MongoDB device inventories.

The package is deliberately separate from the PyMongo driver code.  It uses the
frozen checkout's own ``bson`` and ``pymongo`` modules to reproduce what a real
driver returns for UUID subtype 3, UUID subtype 4, and ordinary Binary subtype
0.  No MongoDB server is required: ``artifacts/originals`` contains real BSON
documents, not JSON approximations.
"""

from __future__ import annotations

from .fixtures import BUILD_SPECS, build_samples
from .model import (
    Batch,
    Device,
    HistoricalRef,
    Representation,
    SourceRepresentation,
    build_current_index,
    candidate_interpretations,
)

__all__ = [
    "BUILD_SPECS",
    "Batch",
    "Device",
    "HistoricalRef",
    "Representation",
    "SourceRepresentation",
    "build_current_index",
    "build_samples",
    "candidate_interpretations",
]
