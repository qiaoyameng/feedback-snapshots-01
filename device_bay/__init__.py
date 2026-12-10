"""Device bay gantry record registry.

Handles gantry records from multiple vendors whose DICOM time values
differ in precision and timezone-offset state:

* one vendor writes **DT** values to full seconds with a UTC offset;
* one vendor writes **DA**/**DT** values truncated to year-month;
* legacy records carry only a few time components and no offset.

All timestamps processed here come from fictional device clocks.
"""

from device_bay.model import GantryRecord, Precision
from device_bay.registry import (
    BoundaryEntry,
    ConfirmedEntry,
    DeviceBay,
    InsufficientEntry,
    MonthlyReport,
)

__all__ = [
    "BoundaryEntry",
    "ConfirmedEntry",
    "DeviceBay",
    "GantryRecord",
    "InsufficientEntry",
    "MonthlyReport",
    "Precision",
]
