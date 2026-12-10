"""Fictional GSB Device Option Standard (new-standard items).

The scenario is explicitly made of fictional pixel-free device data, so the
"new standard items" are governed tags in an even (standard-style) group that
is not a DICOM private group.  They are written with explicit VR headers, so
any DICOM reader -- including the new-generation terminal profile used by the
verifier -- can read them without a private dictionary.
"""

from __future__ import annotations

from .tags import tag

GSB_STANDARD_GROUP = 0x0048
RULE_VERSION = "GSB-PRIVATE-MIGRATION-RULES-1"

# Top-level canonical option module.
T_OPTION_CODE = tag(GSB_STANDARD_GROUP, 0x0010)        # CS  canonical option code
T_OPTION_MEANING = tag(GSB_STANDARD_GROUP, 0x0011)     # LO  option meaning
T_MIGRATION_STATUS = tag(GSB_STANDARD_GROUP, 0x0012)   # CS  MigrationState
T_BATCH_ID = tag(GSB_STANDARD_GROUP, 0x0013)           # SH  migration batch id
T_SOURCE_RECORD_ID = tag(GSB_STANDARD_GROUP, 0x0017)   # SH  source record id
T_RULE_VERSION = tag(GSB_STANDARD_GROUP, 0x0018)       # SH  rule set version

# Per-segment double-write detail sequence (one item per device/accessory seg).
T_SEGMENT_SEQUENCE = tag(GSB_STANDARD_GROUP, 0x0020)   # SQ
T_SEGMENT_ID = tag(GSB_STANDARD_GROUP, 0x0021)         # SH
T_SEGMENT_OPTION_CODE = tag(GSB_STANDARD_GROUP, 0x0022)  # CS
T_SEGMENT_MEANING = tag(GSB_STANDARD_GROUP, 0x0024)    # LO
T_SOURCE_CREATOR = tag(GSB_STANDARD_GROUP, 0x0025)     # LO
T_SOURCE_TAG = tag(GSB_STANDARD_GROUP, 0x0026)         # SH
T_SOURCE_CODE = tag(GSB_STANDARD_GROUP, 0x0027)        # US
T_CONTROL_VALUE = tag(GSB_STANDARD_GROUP, 0x0028)      # SH
T_DELIVERY_ID = tag(GSB_STANDARD_GROUP, 0x0029)        # SH
T_APPROVED_CODES = tag(GSB_STANDARD_GROUP, 0x002A)     # US (VM 1-n)
T_RECONCILED_CODE = tag(GSB_STANDARD_GROUP, 0x002B)    # US


# DICOM CS values are limited to 16 characters; the richer internal status
# vocabulary (used in JSON reports) is mapped to compact CS codes on the wire.
STATUS_CS = {
    "MIGRATED": "MIGRATED",
    "PARTIAL_SOURCE_KNOWN": "PARTIAL_SRC",
    "BLOCKED_DELIVERY_CONFLICT": "BLOCKED_CONFLICT",
    "INSUFFICIENT_LICENSE": "INSUFF_LIC",
    "UNTOUCHED": "UNTOUCHED",
}


def status_cs(status: str) -> str:
    return STATUS_CS.get(status, status[:16])
