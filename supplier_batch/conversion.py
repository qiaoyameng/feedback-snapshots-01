"""Strict row conversion for supplier blocks.

Supplier rows arrive as decoded JSON but numeric fields are frequently strings
("1280.00", "3", or an unconvertible value such as "面议"). Conversion is
strict: any value that cannot be parsed raises :class:`BlockConversionError`
carrying the original value so the pending record can preserve it verbatim.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from .errors import BlockConversionError


class RowConverter(Protocol):
    def convert_rows(
        self, rows: list[dict[str, Any]], block_id: str
    ) -> list[dict[str, Any]]: ...


def _convert_scalar(value: Any, field_type: str) -> Any:
    if field_type == "str":
        if value is None:
            return None
        return str(value)
    if isinstance(value, bool):
        raise ValueError("boolean is not a numeric value")
    if field_type == "float":
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError("empty string")
            try:
                return float(Decimal(text))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(f"not a number: {value!r}") from exc
        raise ValueError(f"unsupported type {type(value).__name__}")
    if field_type == "int":
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"not an integer: {value!r}")
            return int(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError("empty string")
            try:
                decimal_value = Decimal(text)
            except InvalidOperation as exc:
                raise ValueError(f"not an integer: {value!r}") from exc
            if decimal_value != decimal_value.to_integral_value():
                raise ValueError(f"not an integer: {value!r}")
            return int(decimal_value)
        raise ValueError(f"unsupported type {type(value).__name__}")
    raise ValueError(f"unknown field type {field_type!r}")


class StrictSchemaConverter:
    """Convert every row of a block against a declarative field schema.

    ``key`` names the stable business key column; ``columns`` maps field name
    to ``"str"``, ``"int"`` or ``"float"``. The key is always kept as a string.
    """

    def __init__(self, key: str, columns: dict[str, str]):
        self.key = key
        self.columns = dict(columns)

    def convert_rows(
        self, rows: list[dict[str, Any]], block_id: str
    ) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for row_index, row in enumerate(rows):
            if self.key not in row:
                raise BlockConversionError(
                    block_id, row_index, self.key, None, "missing business key", row
                )
            item: dict[str, Any] = {self.key: str(row[self.key])}
            for field, field_type in self.columns.items():
                if field not in row:
                    item[field] = None
                    continue
                raw_value = row[field]
                try:
                    item[field] = _convert_scalar(raw_value, field_type)
                except ValueError as exc:
                    raise BlockConversionError(
                        block_id=block_id,
                        row_index=row_index,
                        field=field,
                        value=raw_value,
                        reason=str(exc),
                        row=dict(row),
                    ) from exc
            converted.append(item)
        return converted


class CatalogRowConverter(StrictSchemaConverter):
    """Default supplier catalog schema: ``sku`` key with name/price/qty."""

    def __init__(self) -> None:
        super().__init__(
            key="sku",
            columns={"name": "str", "price": "float", "qty": "int"},
        )
