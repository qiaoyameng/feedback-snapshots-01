# Copyright 2008-2026 pydicom authors. See LICENSE file for details.
"""Utilities for archiving and delivering calibration coefficients.

This module covers a calibration workflow built on top of DICOM:

* Archiving a device's DICOM header as DICOM JSON while preserving the exact
  **DS** text used by the source.  The standard ``"Value"`` list stays numeric
  so any ordinary DICOM JSON reader can consume it, while
  :data:`~pydicom.jsonrep.ORIGINAL_VALUE_KEY` records the original decimal
  strings (including whitespace-stripped exponent notation, explicit empty
  entries and valid zeros).
* Evaluating multi-valued **DS** coefficients against per-coefficient
  tolerances and calibration-bench approved pairwise intervals.
* Producing native DICOM files for two legacy terminals from *different*
  approved interval sets, where the archive record requires both files to
  decode to exactly the same decimal pair.

All values are handled with :class:`decimal.Decimal`, so decimal strings are
never rounded through binary floating point.

Examples
--------
Evaluate an item::

    from decimal import Decimal
    from pydicom.calibration import ApprovedInterval, evaluate

    result = evaluate(
        ["  1.2300e2", "1.234567890123456789"],
        [Decimal("0.001"), Decimal("1e-20")],
        [ApprovedInterval((Decimal(120), Decimal(130),
                           Decimal("1.2"), Decimal("1.3"))],
    )
    print(result.status, result.reason)

Deliver one group to two terminals::

    from pydicom.calibration import CalibrationGroup, TerminalProfile, deliver

    ...
"""

from pydicom.calibration.core import (
    ApprovedInterval,
    CalibrationError,
    CalibrationGroup,
    CoefficientResult,
    DeliveryResult,
    EvaluationResult,
    GroupDeliveryResult,
    TerminalProfile,
    archive_dicom,
    archive_dataset,
    deliver_group,
    deliver_groups,
    evaluate,
    load_archive,
    solve_common_pair,
)

__all__ = [
    "ApprovedInterval",
    "CalibrationError",
    "CalibrationGroup",
    "CoefficientResult",
    "DeliveryResult",
    "EvaluationResult",
    "GroupDeliveryResult",
    "TerminalProfile",
    "archive_dicom",
    "archive_dataset",
    "deliver_group",
    "deliver_groups",
    "evaluate",
    "load_archive",
    "solve_common_pair",
]
