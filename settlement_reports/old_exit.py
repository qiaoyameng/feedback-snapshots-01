"""Old analyzer exit: the ``databases`` scalar port (``fetch_val``).

The legacy report reads one scalar value per group through
``Database.fetch_val``.  Its historical blank rendering must distinguish
"SQL NULL / no row / aggregate without input" (raw ``None`` -> blank cell)
from a genuine signed zero (raw ``0`` -> the text ``"0"``).

The scalar port itself intentionally returns the untouched driver value, so
this module never coerces ``0`` with truthiness checks.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from databases import Database

from .model import EXIT_SCALAR


LEGACY_BLANK_CELL = ""

AMOUNT_SCALAR_SQL = (
    "SELECT amount AS amount FROM details "
    "WHERE group_id = :group_id ORDER BY id ASC LIMIT 1"
)
SIGNED_COUNT_SQL = (
    "SELECT COUNT(*) FROM details "
    "WHERE group_id = :group_id AND signed = 1"
)
AMOUNT_SUM_SCALAR_SQL = (
    "SELECT SUM(amount) FROM details WHERE group_id = :group_id"
)
GROUP_COUNT_SCALAR_SQL = (
    "SELECT COUNT(*) FROM details WHERE group_id = :group_id"
)


def render_legacy_scalar(value: Any) -> str:
    """Render one legacy scalar cell.

    ``None`` is the only blank-producing value.  In particular ``0`` renders
    as ``"0"``; using ``value or ""`` here would erase legal zero amounts.
    """
    if value is None:
        return LEGACY_BLANK_CELL
    return str(value)


@dataclasses.dataclass
class OldScalarGroupReport:
    group_id: str
    amount_raw: Any
    amount_cell: str
    signed_count_raw: Any
    signed_count_cell: str
    amount_sum_raw: Any
    amount_sum_cell: str
    exit: str = EXIT_SCALAR
    scalar_port: str = "Database.fetch_val"

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class OldScalarExit:
    """Thin adapter around the original scalar read port."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def read_amount_alias(self, group_id: str) -> Any:
        """Read the ``amount`` alias through the scalar exit by column name."""
        return await self.database.fetch_val(
            AMOUNT_SCALAR_SQL,
            {"group_id": group_id},
            column="amount",
        )

    async def read_group_count(self, group_id: str) -> int:
        return await self.database.fetch_val(
            GROUP_COUNT_SCALAR_SQL, {"group_id": group_id}
        )

    async def read_signed_count(self, group_id: str) -> int:
        return await self.database.fetch_val(
            SIGNED_COUNT_SQL, {"group_id": group_id}
        )

    async def read_amount_sum(self, group_id: str) -> Optional[int]:
        return await self.database.fetch_val(
            AMOUNT_SUM_SCALAR_SQL, {"group_id": group_id}
        )

    async def build_group_report(self, group_id: str) -> OldScalarGroupReport:
        amount_raw = await self.read_amount_alias(group_id)
        signed_count_raw = await self.read_signed_count(group_id)
        amount_sum_raw = await self.read_amount_sum(group_id)
        return OldScalarGroupReport(
            group_id=group_id,
            amount_raw=amount_raw,
            amount_cell=render_legacy_scalar(amount_raw),
            signed_count_raw=signed_count_raw,
            signed_count_cell=render_legacy_scalar(signed_count_raw),
            amount_sum_raw=amount_sum_raw,
            amount_sum_cell=render_legacy_scalar(amount_sum_raw),
        )
