"""Scoped measurement audit for joblib shards.

Three denominators are tracked independently:

* planned samples (what was scheduled),
* physical measurements (what was actually measured),
* release scope (measurements a signed license/approval admits).

Re-reporting the same physical measurement never widens the measurement scope.
"""

from .core import (
    AuditError,
    LicenseError,
    Measurement,
    Submission,
    build_report,
    load_measurement_input,
    load_release_spec,
)

__all__ = [
    "AuditError",
    "LicenseError",
    "Measurement",
    "Submission",
    "build_report",
    "load_measurement_input",
    "load_release_spec",
]
