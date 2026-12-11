"""Compatibility entry point for ``conversion_registry`` imports."""

from measure_batch.units import (
    CELSIUS,
    HALF_CELSIUS,
    ConversionBinding,
    ConversionRegistry,
    ConversionRule,
    RegistryChange,
    RegistryVersion,
    convert_quantity,
    normalize_number,
    normalize_unit,
)

__all__ = [
    "CELSIUS",
    "HALF_CELSIUS",
    "ConversionBinding",
    "ConversionRegistry",
    "ConversionRule",
    "RegistryChange",
    "RegistryVersion",
    "convert_quantity",
    "normalize_number",
    "normalize_unit",
]
