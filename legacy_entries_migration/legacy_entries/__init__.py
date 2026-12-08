"""Legacy ``entries`` archive migration package."""

from __future__ import annotations

from .engine import MigrationError
from .engine import connect
from .engine import detect_variant
from .engine import downgrade
from .engine import get_origin
from .engine import logical_bytes
from .engine import physical_bytes
from .engine import query_plan
from .engine import upgrade
from . import schema

__all__ = [
    "MigrationError",
    "connect",
    "detect_variant",
    "downgrade",
    "get_origin",
    "logical_bytes",
    "physical_bytes",
    "query_plan",
    "schema",
    "upgrade",
]
