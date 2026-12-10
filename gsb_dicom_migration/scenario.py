"""Canonical GSB-1109-PERSONAL-63021 scenario world.

Builds the complete fictional, pixel-free DICOM corpus and configuration that
the task narrative describes:

* 甲 (JIA): one double-write file with a device segment (real old approval
  ``{4}``) and an accessory sub-segment (``{4,7}``) declaring the same
  physical option; full-file reopen reconciles to the common code ``4``.
* 乙 (YI): a segment showing the same new standard value but resolved from
  its own control value (approval ``{7}``).
* Another batch: two associated segments approved only for ``4`` and ``7``;
  standalone old archives succeed, the joint delivery is gated.
* Firmware upgrade with two authorization versions; the old authorization
  creator slot ``(0031,0020)`` numerically collides with an unrelated
  attribute of the new library; the sign-off designates ``(0033,1010)`` for
  the wiring; two same-model/different-creator originals are processed and
  third-party bytes at both positions are preserved.
* Two metric sequences with independently versioned readback (plus a
  sub-sequence whose items register their own creators), an existing other-
  vendor private item and ordinary non-migrated attributes.
* Insufficient-license and unrelated records for archive scope rules.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.dataelem import DataElement
from pydicom.uid import ImplicitVRLittleEndian

from .archive import ArchiveCoordinator, MigrationInterrupted
from .catalog import (
    PrivateFieldDecl,
    TerminalProfile,
    build_vr_hints,
    save_config_bundle,
)
from .model import (
    AuthorizationVersion,
    ControlPolicyEntry,
    LibraryPosition,
    RecordRole,
    RecordSpec,
    ScenarioConfig,
    SegmentSpec,
    SourceMapping,
    WiringDirective,
)
from .tags import path, tag
from .verify import ReadbackExpectation

BATCH_ID = "GSB1109-PERSONAL-63021"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "artifacts" / BATCH_ID

# ---------------------------------------------------------------- tag map ---
G_METRIC = 0x0011
G_OTHER_VENDOR = 0x0013
G_OPTION = 0x0021
G_ASSOC = 0x0023
G_UNREGISTERED = 0x0029
G_COLLIDE = 0x0031
G_DESIGNATED = 0x0033
G_AUTH_V2 = 0x0035

T_STUDY_UID = "1.3.6.1.4.1.63021.63021.100"
T_UID_ROOT = "1.3.6.1.4.1.63021.63021"


def _t(group: int, element: int) -> int:
    return tag(group, element)


# ---------------------------------------------------------------- builders --
def _new_implicit_ds(sop_uid: str, series_uid: str, record_id: str,
                     model: str, manufacturer: str, description: str,
                     serial: str) -> Dataset:
    ds = Dataset()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.7"  # Secondary Capture
    meta.MediaStorageSOPInstanceUID = sop_uid
    meta.TransferSyntaxUID = ImplicitVRLittleEndian
    meta.ImplementationClassUID = "1.3.6.1.4.1.63021.1.1"
    meta.ImplementationVersionName = "GSBFIX1"
    ds.file_meta = meta

    ds.add(DataElement(0x00080060, "CS", "OT"))                 # Modality
    ds.add(DataElement(0x00080070, "LO", manufacturer))         # Manufacturer
    ds.add(DataElement(0x00081090, "LO", model))                # ManufacturerModelName
    ds.add(DataElement(0x00081030, "LO", description))          # StudyDescription
    ds.add(DataElement(0x00080080, "LO", "GSB FICTIONAL DEVICE LAB"))
    ds.add(DataElement(0x00080020, "DA", "20261211"))          # StudyDate
    ds.add(DataElement(0x00080030, "TM", "000000"))             # StudyTime
    ds.add(DataElement(0x00100010, "PN", "FICTIONAL^DEVICE"))   # PatientName
    ds.add(DataElement(0x00100020, "LO", f"GSB63021-{record_id}"))  # PatientID
    ds.add(DataElement(0x00181000, "LO", serial))               # DeviceSerialNumber
    ds.add(DataElement(0x0020000D, "UI", T_STUDY_UID))          # StudyInstanceUID
    ds.add(DataElement(0x0020000E, "UI", series_uid))           # SeriesInstanceUID
    ds.add(DataElement(0x00080018, "UI", sop_uid))              # SOPInstanceUID
    return ds


def _add_creator(ds: Dataset, group: int, slot: int, creator: str,
                 target: Dataset | None = None) -> None:
    # NB: an empty Dataset is falsy, so test for None rather than truthiness.
    target = ds if target is None else target
    target.add(DataElement(_t(group, 0x0000 | slot), "LO", creator))


def _write(path: Path, ds: Dataset) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(str(path), enforce_file_format=True)


def _metric_corpus(root: Path) -> None:
    ds = _new_implicit_ds(
        f"{T_UID_ROOT}.7.1", f"{T_UID_ROOT}.7.2", "metrics-dual",
        "GSB-METRIC-200", "GSB METRICS", "GSB63021 metrics dual versions",
        "SN-METRIC-0007",
    )
    # Two metric sequences in the same private group, different creator slots.
    _add_creator(ds, G_METRIC, 0x10, "METRIC-A")
    item_a = Dataset()
    item_a.add(DataElement(_t(G_METRIC, 0x1001), "US", 1))   # MetricVersion A = 1
    item_a.add(DataElement(_t(G_METRIC, 0x1002), "SH", "FLOW-A"))
    item_a.add(DataElement(_t(G_METRIC, 0x1003), "DS", "12.5"))
    ds.add(DataElement(_t(G_METRIC, 0x1000), "SQ", [item_a]))

    _add_creator(ds, G_METRIC, 0x11, "METRIC-B")
    item_b = Dataset()
    item_b.add(DataElement(_t(G_METRIC, 0x1101), "US", 2))   # MetricVersion B = 2
    item_b.add(DataElement(_t(G_METRIC, 0x1102), "SH", "FLOW-B"))
    item_b.add(DataElement(_t(G_METRIC, 0x1103), "DS", "7.25"))
    ds.add(DataElement(_t(G_METRIC, 0x1100), "SQ", [item_b]))

    # A sub-sequence whose two items register their own creators.
    series_items: list[Dataset] = []
    nested_a = Dataset()
    _add_creator(ds, G_METRIC, 0x10, "METRIC-A", target=nested_a)
    nested_a.add(DataElement(_t(G_METRIC, 0x1001), "US", 11))
    nested_a.add(DataElement(_t(G_METRIC, 0x1002), "SH", "NESTED-A"))
    series_items.append(nested_a)
    nested_b = Dataset()
    _add_creator(ds, G_METRIC, 0x10, "METRIC-C", target=nested_b)
    nested_b.add(DataElement(_t(G_METRIC, 0x1001), "US", 22))
    nested_b.add(DataElement(_t(G_METRIC, 0x1002), "SH", "NESTED-C"))
    series_items.append(nested_b)
    ds.add(DataElement(_t(G_METRIC, 0x1200), "SQ", series_items))

    # Existing other-vendor private item plus an opaque unknown component.
    _add_creator(ds, G_OTHER_VENDOR, 0x10, "LEGACY-VND")
    ds.add(DataElement(_t(G_OTHER_VENDOR, 0x1001), "SH", "CAL-2026-KEEP"))
    ds.add(DataElement(
        _t(G_OTHER_VENDOR, 0x1002), "OB", b"OTHER-VENDOR-RAW-BLOB\x00\x01\x02",
    ))
    _write(root / "metrics_dual_versions.dcm", ds)


def _jia_doublewrite(root: Path) -> None:
    ds = _new_implicit_ds(
        f"{T_UID_ROOT}.1.1", f"{T_UID_ROOT}.1.2", "jia-doublewrite",
        "GSB-OPT-300", "JIA MEDICAL", "GSB63021 JIA double-write device+accessory",
        "SN-JIA-0001",
    )
    _add_creator(ds, G_OPTION, 0x10, "JIA-DEVICE")

    device = Dataset()
    device.add(DataElement(_t(G_OPTION, 0x1001), "US", 4))
    device.add(DataElement(_t(G_OPTION, 0x1002), "SH", "JIA-DEV-OPT-4"))
    device.add(DataElement(_t(G_OPTION, 0x1003), "SH", "JIA-DEV-FW-3"))
    ds.add(DataElement(_t(G_OPTION, 0x1000), "SQ", [device]))

    accessory = Dataset()
    accessory.add(DataElement(_t(G_OPTION, 0x1011), "US", 7))
    accessory.add(DataElement(_t(G_OPTION, 0x1012), "SH", "JIA-ACC-OPT-7"))
    accessory.add(DataElement(_t(G_OPTION, 0x1013), "SH", "JIA-ACC-FW-2"))
    ds.add(DataElement(_t(G_OPTION, 0x1010), "SQ", [accessory]))

    # Unknown component that is not described by any declaration: raw bytes.
    ds.add(DataElement(
        _t(G_OPTION, 0x10F0), "OB",
        b"JIA-UNKNOWN-COMPONENT-RAW-\x00\xff\xfe",
    ))
    _write(root / "jia_device_doublewrite.dcm", ds)


def _yi_same_newvalue(root: Path) -> None:
    ds = _new_implicit_ds(
        f"{T_UID_ROOT}.2.1", f"{T_UID_ROOT}.2.2", "yi-own-control",
        "GSB-OPT-300", "YI INSTRUMENTS", "GSB63021 YI own control same new value",
        "SN-YI-0002",
    )
    _add_creator(ds, G_OPTION, 0x11, "YI-DEVICE")
    segment = Dataset()
    segment.add(DataElement(_t(G_OPTION, 0x1101), "US", 7))
    segment.add(DataElement(_t(G_OPTION, 0x1102), "SH", "YI-OPT-7"))
    segment.add(DataElement(_t(G_OPTION, 0x1103), "SH", "YI-CTRL-FW-4"))
    ds.add(DataElement(_t(G_OPTION, 0x1100), "SQ", [segment]))
    _write(root / "yi_device_same_newvalue.dcm", ds)


def _batchb(root: Path) -> None:
    ds4 = _new_implicit_ds(
        f"{T_UID_ROOT}.3.1", f"{T_UID_ROOT}.3.2", "batchb-seg4",
        "GSB-LINK-4", "ASSOC VENDOR A", "GSB63021 associated segment approval 4",
        "SN-ASSOC-0004",
    )
    _add_creator(ds4, G_ASSOC, 0x10, "ASSOC-VND-A")
    item4 = Dataset()
    item4.add(DataElement(_t(G_ASSOC, 0x1001), "US", 4))
    item4.add(DataElement(_t(G_ASSOC, 0x1002), "SH", "ASSOC-CTRL-A"))
    ds4.add(DataElement(_t(G_ASSOC, 0x1000), "SQ", [item4]))
    _write(root / "batchb_segment_4.dcm", ds4)

    ds7 = _new_implicit_ds(
        f"{T_UID_ROOT}.4.1", f"{T_UID_ROOT}.4.2", "batchb-seg7",
        "GSB-LINK-7", "ASSOC VENDOR B", "GSB63021 associated segment approval 7",
        "SN-ASSOC-0007",
    )
    _add_creator(ds7, G_ASSOC, 0x11, "ASSOC-VND-B")
    item7 = Dataset()
    item7.add(DataElement(_t(G_ASSOC, 0x1101), "US", 7))
    item7.add(DataElement(_t(G_ASSOC, 0x1102), "SH", "ASSOC-CTRL-B"))
    ds7.add(DataElement(_t(G_ASSOC, 0x1100), "SQ", [item7]))
    _write(root / "batchb_segment_7.dcm", ds7)


def _auth_case(root: Path, record_id: str, file_name: str,
               uid_index: int, creator: str, slot: int, option_tag_high: int,
               code: int, control_value: str, control_tag_element: int,
               label: str, serial: str) -> None:
    ds = _new_implicit_ds(
        f"{T_UID_ROOT}.{uid_index}.1", f"{T_UID_ROOT}.{uid_index}.2",
        record_id, "GSB-OPT-100",
        "JIA MEDICAL" if creator == "JIA-DEVICE" else "YI INSTRUMENTS",
        f"GSB63021 auth-case same model different creator {creator}",
        serial,
    )
    # Device option owned by this file's real creator (same model, diff creator).
    _add_creator(ds, G_OPTION, slot, creator)
    option_item = Dataset()
    option_item.add(DataElement(_t(G_OPTION, option_tag_high | 0x0001), "US", code))
    option_item.add(DataElement(_t(G_OPTION, option_tag_high | 0x0002), "SH", label))
    option_item.add(
        DataElement(_t(G_OPTION, option_tag_high | 0x0003), "SH", control_value)
    )
    ds.add(DataElement(_t(G_OPTION, option_tag_high), "SQ", [option_item]))

    # Old authorization v1 at the colliding creator position (0031,0020).
    _add_creator(ds, G_COLLIDE, 0x20, "GSB-AUTH-V1")
    ds.add(DataElement(_t(G_COLLIDE, 0x2010), "SH", "AUTH-V1-2025"))
    # Third-party original content riding in the colliding block.
    ds.add(DataElement(
        _t(G_COLLIDE, 0x2077), "OB", b"TP-COLLIDE-PRESERVE-0001",
    ))

    # New authorization v2 after the firmware upgrade.
    _add_creator(ds, G_AUTH_V2, 0x10, "GSB-AUTH-V2")
    ds.add(DataElement(_t(G_AUTH_V2, 0x1010), "SH", "AUTH-V2-2026"))

    # Sign-off-designated alternative position (0033,0010) already hosts a
    # third-party creator and content that must survive the wiring.
    _add_creator(ds, G_DESIGNATED, 0x10, "TP-WIRE-HOST")
    ds.add(DataElement(_t(G_DESIGNATED, 0x1001), "SH", "TP-HOST-KEEP"))
    ds.add(DataElement(
        _t(G_DESIGNATED, 0x1002), "OB", b"TP-DESIGNATED-BLOB\x00\x02",
    ))
    _write(root / file_name, ds)


def _new_library_reference(root: Path) -> None:
    ds = _new_implicit_ds(
        f"{T_UID_ROOT}.8.1", f"{T_UID_ROOT}.8.2", "new-library-ref",
        "GSB-NEWLIB-900", "GSB NEW FIRMWARE LIBRARY",
        "GSB63021 new library unrelated attribute shared number",
        "SN-NEWLIB-0008",
    )
    # Same numeric creator slot (0031,0020) as the OLD authorization, but a
    # different creator and an unrelated device attribute in the new library.
    _add_creator(ds, G_COLLIDE, 0x20, "NEWLIB-DEV")
    ds.add(DataElement(
        _t(G_COLLIDE, 0x2001), "LO", "UNRELATED-DEVICE-CLASS-7",
    ))
    _write(root / "new_library_position.dcm", ds)


def _unrelated_and_blocked(root: Path) -> None:
    for rid, fname, model, serial, creator, group, slot, tag_el in (
        ("unrelated-01", "unrelated_device_01.dcm", "GSB-OTHER-A",
         "SN-OTHER-0001", "OTHER-SYS-A", 0x0037, 0x10, 0x1001),
        ("unrelated-02", "unrelated_device_02.dcm", "GSB-OTHER-B",
         "SN-OTHER-0002", "OTHER-SYS-B", 0x0039, 0x20, 0x2001),
    ):
        ds = _new_implicit_ds(
            f"{T_UID_ROOT}.{9 if rid.endswith('01') else 10}.1",
            f"{T_UID_ROOT}.{9 if rid.endswith('01') else 10}.2",
            rid, model, "OTHER VENDOR", f"GSB63021 unrelated record {rid}", serial,
        )
        _add_creator(ds, group, slot, creator)
        ds.add(DataElement(_t(group, tag_el), "SH", "DO-NOT-REWRITE"))
        _write(root / fname, ds)

    blocked = _new_implicit_ds(
        f"{T_UID_ROOT}.11.1", f"{T_UID_ROOT}.11.2", "license-blocked",
        "GSB-UNKNOWN-500", "UNREGISTERED VENDOR",
        "GSB63021 source creator outside device sheet / license",
        "SN-UNKNOWN-0011",
    )
    _add_creator(blocked, G_UNREGISTERED, 0x10, "UNREGISTERED-X")
    blocked.add(DataElement(_t(G_UNREGISTERED, 0x1001), "US", 9))
    _write(root / "unknown_creator_device.dcm", blocked)


def build_corpus(corpus_dir: str | Path) -> list[Path]:
    root = Path(corpus_dir)
    root.mkdir(parents=True, exist_ok=True)
    _metric_corpus(root)
    _jia_doublewrite(root)
    _yi_same_newvalue(root)
    _batchb(root)
    _auth_case(
        root, "auth-jia", "auth_case_model100_jia.dcm", 5,
        "JIA-DEVICE", 0x10, 0x1000, 4, "JIA-DEV-FW-3", 0x0003,
        "AUTH-JIA-OPT-4", "SN-OPT100-JIA",
    )
    _auth_case(
        root, "auth-yi", "auth_case_model100_yi.dcm", 6,
        "YI-DEVICE", 0x11, 0x1100, 7, "YI-CTRL-FW-4", 0x0003,
        "AUTH-YI-OPT-7", "SN-OPT100-YI",
    )
    _new_library_reference(root)
    _unrelated_and_blocked(root)
    return sorted(root.glob("*.dcm"))


# ------------------------------------------------------------------ config --
def build_config() -> ScenarioConfig:
    high = "GSB_HIGH_PERF"
    high_meaning = "高性能设备选项（旧码 4/7 同义，新标准码）"

    mappings = [
        SourceMapping(
            mapping_id="m-jia-device", record_id="jia-doublewrite",
            locator=path((0x00211000, 0), 0x00211001), vr="US", source_code=4,
            real_creator="JIA-DEVICE", meaning="甲设备段旧选项代码 4",
            new_tag=0x00480010, new_value=high, new_meaning=high_meaning,
            writable_legacy=(4, 7), source_tag_display="0021,1001",
        ),
        SourceMapping(
            mapping_id="m-jia-accessory", record_id="jia-doublewrite",
            locator=path((0x00211010, 0), 0x00211011), vr="US", source_code=7,
            real_creator="JIA-DEVICE", meaning="甲子配件段旧选项代码 7",
            new_tag=0x00480010, new_value=high, new_meaning=high_meaning,
            writable_legacy=(4, 7), source_tag_display="0021,1011",
        ),
        SourceMapping(
            mapping_id="m-yi-segment", record_id="yi-own-control",
            locator=path((0x00211100, 0), 0x00211101), vr="US", source_code=7,
            real_creator="YI-DEVICE", meaning="乙段旧选项代码 7（与甲同新标准值）",
            new_tag=0x00480010, new_value=high, new_meaning=high_meaning,
            writable_legacy=(4, 7), source_tag_display="0021,1101",
        ),
        SourceMapping(
            mapping_id="m-batchb-4", record_id="batchb-seg4",
            locator=path((0x00231000, 0), 0x00231001), vr="US", source_code=4,
            real_creator="ASSOC-VND-A", meaning="关联段 A 仅批准旧码 4",
            new_tag=0x00480010, new_value="GSB_OPT_MODE_A",
            new_meaning="关联模式 A（新标准码）", writable_legacy=(4,),
            source_tag_display="0023,1001",
        ),
        SourceMapping(
            mapping_id="m-batchb-7", record_id="batchb-seg7",
            locator=path((0x00231100, 0), 0x00231101), vr="US", source_code=7,
            real_creator="ASSOC-VND-B", meaning="关联段 B 仅批准旧码 7",
            new_tag=0x00480010, new_value="GSB_OPT_MODE_B",
            new_meaning="关联模式 B（新标准码）", writable_legacy=(7,),
            source_tag_display="0023,1101",
        ),
        SourceMapping(
            mapping_id="m-auth-jia", record_id="auth-jia",
            locator=path((0x00211000, 0), 0x00211001), vr="US", source_code=4,
            real_creator="JIA-DEVICE", meaning="同型号 GSB-OPT-100 甲创建者原件选项",
            new_tag=0x00480010, new_value=high, new_meaning=high_meaning,
            writable_legacy=(4, 7), source_tag_display="0021,1001",
        ),
        SourceMapping(
            mapping_id="m-auth-yi", record_id="auth-yi",
            locator=path((0x00211100, 0), 0x00211101), vr="US", source_code=7,
            real_creator="YI-DEVICE", meaning="同型号 GSB-OPT-100 乙创建者原件选项",
            new_tag=0x00480010, new_value=high, new_meaning=high_meaning,
            writable_legacy=(4, 7), source_tag_display="0021,1101",
        ),
    ]

    policies = [
        ControlPolicyEntry("JIA", "JIA-DEV-FW-3", (4,),
                           "甲设备段真实老版本只批准写回 4"),
        ControlPolicyEntry("JIA", "JIA-ACC-FW-2", (4, 7),
                           "甲子配件段真实老版本批准 4、7"),
        ControlPolicyEntry("YI", "YI-CTRL-FW-4", (7,),
                           "乙自己的控制值只批准 7，不得沿用甲的批准"),
        ControlPolicyEntry("ASSOC-A", "ASSOC-CTRL-A", (4,),
                           "关联段 A 唯一批准 4"),
        ControlPolicyEntry("ASSOC-B", "ASSOC-CTRL-B", (7,),
                           "关联段 B 唯一批准 7"),
    ]

    segments = [
        SegmentSpec(
            segment_id="jia-device", record_id="jia-doublewrite", kind="device",
            locator=path((0x00211000, 0), 0x00211001),
            control_locator=path((0x00211000, 0), 0x00211003),
            control_vr="SH", vendor="JIA", creator="JIA-DEVICE",
            control_value="JIA-DEV-FW-3", approved_codes=(4,),
            physical_object_id="PHYS-JIA-OPT-1", delivery_id="D-DOUBLEWRITE",
            linkage="duplicate_physical", preferred_code=4,
        ),
        SegmentSpec(
            segment_id="jia-accessory", record_id="jia-doublewrite",
            kind="accessory",
            locator=path((0x00211010, 0), 0x00211011),
            control_locator=path((0x00211010, 0), 0x00211013),
            control_vr="SH", vendor="JIA", creator="JIA-DEVICE",
            control_value="JIA-ACC-FW-2", approved_codes=(4, 7),
            physical_object_id="PHYS-JIA-OPT-1", delivery_id="D-DOUBLEWRITE",
            linkage="duplicate_physical", preferred_code=7,
        ),
        SegmentSpec(
            segment_id="yi-segment", record_id="yi-own-control", kind="vendor",
            locator=path((0x00211100, 0), 0x00211101),
            control_locator=path((0x00211100, 0), 0x00211103),
            control_vr="SH", vendor="YI", creator="YI-DEVICE",
            control_value="YI-CTRL-FW-4", approved_codes=(7,),
            delivery_id="D-DOUBLEWRITE", linkage=None, preferred_code=7,
        ),
        SegmentSpec(
            segment_id="batchb-seg4", record_id="batchb-seg4", kind="associated",
            locator=path((0x00231000, 0), 0x00231001),
            control_locator=path((0x00231000, 0), 0x00231002),
            control_vr="SH", vendor="ASSOC-A", creator="ASSOC-VND-A",
            control_value="ASSOC-CTRL-A", approved_codes=(4,),
            delivery_id="D-ASSOC", linkage="associated_exclusive", preferred_code=4,
        ),
        SegmentSpec(
            segment_id="batchb-seg7", record_id="batchb-seg7", kind="associated",
            locator=path((0x00231100, 0), 0x00231101),
            control_locator=path((0x00231100, 0), 0x00231102),
            control_vr="SH", vendor="ASSOC-B", creator="ASSOC-VND-B",
            control_value="ASSOC-CTRL-B", approved_codes=(7,),
            delivery_id="D-ASSOC", linkage="associated_exclusive", preferred_code=7,
        ),
        SegmentSpec(
            segment_id="auth-jia-seg", record_id="auth-jia", kind="device",
            locator=path((0x00211000, 0), 0x00211001),
            control_locator=path((0x00211000, 0), 0x00211003),
            control_vr="SH", vendor="JIA", creator="JIA-DEVICE",
            control_value="JIA-DEV-FW-3", approved_codes=(4,), preferred_code=4,
        ),
        SegmentSpec(
            segment_id="auth-yi-seg", record_id="auth-yi", kind="vendor",
            locator=path((0x00211100, 0), 0x00211101),
            control_locator=path((0x00211100, 0), 0x00211103),
            control_vr="SH", vendor="YI", creator="YI-DEVICE",
            control_value="YI-CTRL-FW-4", approved_codes=(7,), preferred_code=7,
        ),
    ]

    authorizations = [
        AuthorizationVersion(
            auth_id="AUTH-V1", version="v1", firmware="GSB-FW-1 (换固件前旧授权)",
            creator="GSB-AUTH-V1", group=G_COLLIDE, slot=0x20,
            token_locator=path(0x00312010), token_value="AUTH-V1-2025",
            role="legacy_colliding",
        ),
        AuthorizationVersion(
            auth_id="AUTH-V2", version="v2", firmware="GSB-FW-2 (换固件后新授权)",
            creator="GSB-AUTH-V2", group=G_AUTH_V2, slot=0x10,
            token_locator=path(0x00351010), token_value="AUTH-V2-2026",
            role="current",
        ),
    ]

    library_positions = [
        LibraryPosition(
            group=G_COLLIDE, slot=0x20, creator="NEWLIB-DEV",
            attribute_tag=0x00312001,
            attribute_name="新库一处无关设备属性 NewLibUnrelatedDeviceClass",
            owner="new-firmware-library",
        ),
    ]

    directive = WiringDirective(
        directive_id="SIGNOFF-WIRING-63021",
        signed_by="归档签收方 (GSB Archive Sign-off)",
        colliding_group=G_COLLIDE, colliding_slot=0x20,
        designated_group=G_DESIGNATED, designated_slot=0x10,
        wiring_tag=0x00331010, wiring_vr="SH", wiring_value="GSB-WIRE-OK",
        protected_tags=(0x00312077, 0x00331001, 0x00331002),
        instruction=(
            "旧授权 creator 位置 (0031,0020) 与新库无关设备属性编号碰撞，禁止在该位置接线；"
            "只授权在指定的另一私有位置 (0033,1010) 补接线，并保留两个位置上第三方原有内容。"
        ),
    )

    records = [
        RecordSpec("jia-doublewrite", "jia_device_doublewrite.dcm",
                   RecordRole.PUBLISH, "GSB-OPT-300", "JIA MEDICAL",
                   ("JIA-DEVICE",), ("m-jia-device", "m-jia-accessory"),
                   ("jia-device", "jia-accessory"),
                   description="甲双写：设备段{4}与子配件段{4,7}重复声明同一实物"),
        RecordSpec("yi-own-control", "yi_device_same_newvalue.dcm",
                   RecordRole.PUBLISH, "GSB-OPT-300", "YI INSTRUMENTS",
                   ("YI-DEVICE",), ("m-yi-segment",), ("yi-segment",),
                   description="乙段新标准值相同但须从乙自己控制值核查（批准7）"),
        RecordSpec("batchb-seg4", "batchb_segment_4.dcm",
                   RecordRole.BLOCKED_DELIVERY, "GSB-LINK-4", "ASSOC VENDOR A",
                   ("ASSOC-VND-A",), ("m-batchb-4",), ("batchb-seg4",),
                   description="另一批关联段之一：只准4，可单独出旧档"),
        RecordSpec("batchb-seg7", "batchb_segment_7.dcm",
                   RecordRole.BLOCKED_DELIVERY, "GSB-LINK-7", "ASSOC VENDOR B",
                   ("ASSOC-VND-B",), ("m-batchb-7",), ("batchb-seg7",),
                   description="另一批关联段之二：只准7，可单独出旧档；联合交割被拦"),
        RecordSpec("auth-jia", "auth_case_model100_jia.dcm",
                   RecordRole.PUBLISH, "GSB-OPT-100", "JIA MEDICAL",
                   ("JIA-DEVICE", "GSB-AUTH-V1", "GSB-AUTH-V2", "TP-WIRE-HOST"),
                   ("m-auth-jia",), ("auth-jia-seg",), wiring_required=True,
                   description="同类型GSB-OPT-100不同创建者原件（甲），含两版授权与碰撞位置"),
        RecordSpec("auth-yi", "auth_case_model100_yi.dcm",
                   RecordRole.PUBLISH, "GSB-OPT-100", "YI INSTRUMENTS",
                   ("YI-DEVICE", "GSB-AUTH-V1", "GSB-AUTH-V2", "TP-WIRE-HOST"),
                   ("m-auth-yi",), ("auth-yi-seg",), wiring_required=True,
                   description="同类型GSB-OPT-100不同创建者原件（乙），含两版授权与碰撞位置"),
        RecordSpec("metrics-dual", "metrics_dual_versions.dcm",
                   RecordRole.PUBLISH, "GSB-METRIC-200", "GSB METRICS",
                   ("METRIC-A", "METRIC-B", "LEGACY-VND", "METRIC-C"),
                   (), (),
                   description="两条度量序列版本独立读回 + 子序列内各自creator + 另一厂商私有项"),
        RecordSpec("new-library-ref", "new_library_position.dcm",
                   RecordRole.REFERENCE, "GSB-NEWLIB-900", "GSB NEW FIRMWARE LIBRARY",
                   ("NEWLIB-DEV",), (), (),
                   description="新库中与旧授权同编号的无关设备属性（碰撞证据）"),
        RecordSpec("unrelated-01", "unrelated_device_01.dcm",
                   RecordRole.UNTOUCHED, "GSB-OTHER-A", "OTHER VENDOR",
                   ("OTHER-SYS-A",), (), (),
                   description="未涉及的其他设备记录，归档不得重写"),
        RecordSpec("unrelated-02", "unrelated_device_02.dcm",
                   RecordRole.UNTOUCHED, "GSB-OTHER-B", "OTHER VENDOR",
                   ("OTHER-SYS-B",), (), (),
                   description="未涉及的其他设备记录，归档不得重写"),
        RecordSpec("license-blocked", "unknown_creator_device.dcm",
                   RecordRole.INSUFFICIENT_LICENSE, "GSB-UNKNOWN-500",
                   "UNREGISTERED VENDOR", ("UNREGISTERED-X",), (), (),
                   license_sufficient=False,
                   license_reason="来源 creator UNREGISTERED-X 未在正式设备单登记，"
                                  "也无签收授权；许可不足，原件保留可查，不生成迁移成品",
                   description="许可不够的来件，连同原件可查"),
    ]

    return ScenarioConfig(
        batch_id=BATCH_ID,
        title="GSB1109-PERSONAL-63021 旧私有设备选项向新标准项双代迁移与归档",
        new_standard={
            "group": "0048",
            "name": "GSB Device Option Standard (fictional, pixel-free)",
            "option_code_vr": "CS",
            "status_vr": "CS",
        },
        mappings=mappings,
        control_policies=policies,
        segments=segments,
        authorizations=authorizations,
        library_positions=library_positions,
        directive=directive,
        records=records,
    )


def build_old_profile() -> TerminalProfile:
    def fields(creator: str, entries: list[tuple[int, str, str]]) -> dict[int, PrivateFieldDecl]:
        return {t: PrivateFieldDecl(t, vr, name) for t, vr, name in entries}

    return TerminalProfile(
        profile_id="old-offline-terminal-63021",
        generation="old",
        description="旧台既有私有声明：按来源件中的 Private Creator 与本声明读回子项",
        creators={
            "JIA-DEVICE": fields("JIA-DEVICE", [
                (0x00211001, "US", "甲设备段旧选项码"),
                (0x00211002, "SH", "甲设备段选项标签"),
                (0x00211003, "SH", "甲设备段控制值"),
                (0x00211011, "US", "甲子配件段旧选项码"),
                (0x00211012, "SH", "甲子配件段选项标签"),
                (0x00211013, "SH", "甲子配件段控制值"),
            ]),
            "YI-DEVICE": fields("YI-DEVICE", [
                (0x00211101, "US", "乙段旧选项码"),
                (0x00211102, "SH", "乙段选项标签"),
                (0x00211103, "SH", "乙段自身控制值"),
            ]),
            "ASSOC-VND-A": fields("ASSOC-VND-A", [
                (0x00231001, "US", "关联段A旧选项码"),
                (0x00231002, "SH", "关联段A控制值"),
            ]),
            "ASSOC-VND-B": fields("ASSOC-VND-B", [
                (0x00231101, "US", "关联段B旧选项码"),
                (0x00231102, "SH", "关联段B控制值"),
            ]),
            "METRIC-A": fields("METRIC-A", [
                (0x00111001, "US", "度量序列A版本"),
                (0x00111002, "SH", "度量A标签"),
                (0x00111003, "DS", "度量A数值"),
            ]),
            "METRIC-B": fields("METRIC-B", [
                (0x00111101, "US", "度量序列B版本"),
                (0x00111102, "SH", "度量B标签"),
                (0x00111103, "DS", "度量B数值"),
            ]),
            "METRIC-C": fields("METRIC-C", [
                (0x00111001, "US", "子序列内度量版本(C)"),
                (0x00111002, "SH", "嵌套度量标签"),
            ]),
            "LEGACY-VND": fields("LEGACY-VND", [
                (0x00131001, "SH", "旧台已有另一厂商私有校准项"),
                (0x00131002, "OB", "另一厂商不透明字节"),
            ]),
            "GSB-AUTH-V1": fields("GSB-AUTH-V1", [
                (0x00312010, "SH", "旧授权令牌"),
                (0x00312077, "OB", "碰撞位置第三方保留字节"),
            ]),
            "GSB-AUTH-V2": fields("GSB-AUTH-V2", [
                (0x00351010, "SH", "新授权令牌"),
            ]),
            "TP-WIRE-HOST": fields("TP-WIRE-HOST", [
                (0x00331001, "SH", "指定位置第三方原有内容1"),
                (0x00331002, "OB", "指定位置第三方原有字节2"),
                (0x00331010, "SH", "签收方指定的补接线位置"),
            ]),
            "NEWLIB-DEV": fields("NEWLIB-DEV", [
                (0x00312001, "SH", "新库无关设备属性"),
            ]),
        },
    )


def build_new_profile() -> TerminalProfile:
    return TerminalProfile(
        profile_id="new-offline-terminal-63021",
        generation="new",
        description="新台按 GSB 新标准项 (0048,xxxx) 读取统一选项与来源/状态",
        creators={
            "GSB-STANDARD-0048": {
                0x00480010: PrivateFieldDecl(0x00480010, "CS", "新标准设备选项码"),
                0x00480012: PrivateFieldDecl(0x00480012, "CS", "迁移状态"),
                0x00480020: PrivateFieldDecl(0x00480020, "SQ", "分段双写细节序列"),
            }
        },
    )


def build_expectations() -> dict[str, list[ReadbackExpectation]]:
    return {
        "jia-doublewrite": [
            ReadbackExpectation(path((0x00211000, 0), 0x00211001), "US", 4,
                                 "甲设备段全档重开共同批准码4"),
            ReadbackExpectation(path((0x00211010, 0), 0x00211011), "US", 4,
                                 "甲配件段虽批准{4,7}，重复实物全档重开只交共同4"),
            ReadbackExpectation(path((0x00211000, 0), 0x00211003), "SH",
                                 "JIA-DEV-FW-3", "甲设备段控制值原样可读"),
            ReadbackExpectation(path((0x00211010, 0), 0x00211013), "SH",
                                 "JIA-ACC-FW-2", "甲配件段控制值原样可读"),
        ],
        "yi-own-control": [
            ReadbackExpectation(path((0x00211100, 0), 0x00211101), "US", 7,
                                 "乙从自己控制值核查后写回7（新值与甲相同）"),
            ReadbackExpectation(path((0x00211100, 0), 0x00211103), "SH",
                                 "YI-CTRL-FW-4", "乙自身控制值可读"),
        ],
        "batchb-seg4": [
            ReadbackExpectation(path((0x00231000, 0), 0x00231001), "US", 4,
                                 "关联段4单独旧档读回4"),
        ],
        "batchb-seg7": [
            ReadbackExpectation(path((0x00231100, 0), 0x00231101), "US", 7,
                                 "关联段7单独旧档读回7"),
        ],
        "auth-jia": [
            ReadbackExpectation(path((0x00211000, 0), 0x00211001), "US", 4,
                                 "同型号甲创建者原件选项读回4"),
            ReadbackExpectation(path(0x00331010), "SH", "GSB-WIRE-OK",
                                "指定位置接线字节可读"),
            ReadbackExpectation(path(0x00310020), "LO", "GSB-AUTH-V1",
                                "碰撞位置旧授权creator声明未被覆盖"),
            ReadbackExpectation(path(0x00312010), "SH", "AUTH-V1-2025",
                                 "旧授权版本字节可读"),
            ReadbackExpectation(path(0x00351010), "SH", "AUTH-V2-2026",
                                 "新授权版本字节可读"),
            ReadbackExpectation(path(0x00331001), "SH", "TP-HOST-KEEP",
                                 "指定位置第三方原有内容可读且未覆盖"),
        ],
        "auth-yi": [
            ReadbackExpectation(path((0x00211100, 0), 0x00211101), "US", 7,
                                 "同型号乙创建者原件选项读回7"),
            ReadbackExpectation(path(0x00331010), "SH", "GSB-WIRE-OK",
                                "指定位置接线字节可读"),
            ReadbackExpectation(path(0x00310020), "LO", "GSB-AUTH-V1",
                                "碰撞位置旧授权creator声明未被覆盖"),
            ReadbackExpectation(path(0x00312010), "SH", "AUTH-V1-2025",
                                 "旧授权版本字节可读"),
            ReadbackExpectation(path(0x00351010), "SH", "AUTH-V2-2026",
                                 "新授权版本字节可读"),
            ReadbackExpectation(path(0x00331001), "SH", "TP-HOST-KEEP",
                                 "指定位置第三方原有内容可读且未覆盖"),
        ],
        "metrics-dual": [
            ReadbackExpectation(path((0x00111000, 0), 0x00111001), "US", 1,
                                 "度量序列A版本独立读回=1"),
            ReadbackExpectation(path((0x00111100, 0), 0x00111101), "US", 2,
                                 "度量序列B版本独立读回=2"),
            ReadbackExpectation(path((0x00111200, 0), 0x00111001), "US", 11,
                                 "子序列第1项自带creator的版本=11"),
            ReadbackExpectation(path((0x00111200, 1), 0x00111001), "US", 22,
                                 "子序列第2项不同creator的版本=22"),
            ReadbackExpectation(path(0x00131001), "SH", "CAL-2026-KEEP",
                                 "旧台另一厂商私有项继续可读"),
            ReadbackExpectation(path(0x00081030), "LO",
                                 "GSB63021 metrics dual versions",
                                 "非迁移标准属性继续可读"),
        ],
    }


def build_export_uids(config: ScenarioConfig) -> dict[str, str]:
    mapping = {
        "jia-doublewrite": f"{T_UID_ROOT}.1.10",
        "yi-own-control": f"{T_UID_ROOT}.2.10",
        "batchb-seg4": f"{T_UID_ROOT}.3.10",
        "batchb-seg7": f"{T_UID_ROOT}.4.10",
        "auth-jia": f"{T_UID_ROOT}.5.10",
        "auth-yi": f"{T_UID_ROOT}.6.10",
        "metrics-dual": f"{T_UID_ROOT}.7.10",
    }
    return mapping


def build_world(root: str | Path, clean: bool = True) -> ScenarioConfig:
    root = Path(root)
    if clean and root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    config = build_config()
    old_profile = build_old_profile()
    new_profile = build_new_profile()
    save_config_bundle(root / "config", config, old_profile, new_profile)
    build_corpus(root / "corpus")
    return config


def run_demo(root: str | Path = DEFAULT_ROOT,
             simulate_interruption: bool = True) -> dict[str, Any]:
    """Build the world, simulate an interrupted archive, then resume it."""
    root = Path(root)
    config = build_world(root, clean=True)
    old_profile = build_old_profile()
    hints = build_vr_hints(config, old_profile)
    expectations = build_expectations()
    uids = build_export_uids(config)

    interruption: dict[str, Any] | None = None
    first = ArchiveCoordinator(root, config, hints, expectations, uids)
    if simulate_interruption:
        try:
            first.run(fault_after="new")
        except MigrationInterrupted as exc:
            interruption = {"phase": exc.phase, "state_path": str(exc.state_path)}
    else:
        first.run()
        receipt = first.receipt_path and __import__("json").loads(
            first.receipt_path.read_text(encoding="utf-8")
        )
        return {
            "root": str(root), "receipt": receipt, "interruption": None,
            "verification": first.verify_all_artifacts(),
        }

    resumed = ArchiveCoordinator(root, config, hints, expectations, uids)
    receipt = resumed.resume()
    verification = resumed.verify_all_artifacts()
    import json

    (root / "archive" / "verification_report.json").write_text(
        json.dumps(verification, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary = {
        "batch_id": BATCH_ID,
        "root": str(root),
        "interruption_simulated": interruption,
        "receipt_id": receipt["receipt_id"],
        "receipt_status": receipt["status"],
        "new_products": receipt["export_sets"]["new_standard"]["count"],
        "legacy_products": receipt["export_sets"]["legacy_terminal"]["count"],
        "blocked_deliveries": [b["delivery_id"] for b in receipt["blocked_deliveries"]],
        "insufficient_license": [r["record_id"] for r in receipt["insufficient_license_records"]],
        "untouched": [r["record_id"] for r in receipt["untouched_records"]],
        "all_verifications_ok": all(
            v["ok"]
            for group in verification.values()
            for v in group
        ),
    }
    (root / "archive" / "demo_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    return {"root": str(root), "receipt": receipt, "interruption": interruption,
            "verification": verification, "summary": summary}
