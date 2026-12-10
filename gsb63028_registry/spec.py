"""Declarative specification of the fictional GSB63028 registration scenario.

Every fact that the builder, the UTF-8 catalog and the auditor share lives
here.  The scenario is deliberately constructed around the exact invariants
of the task:

* two initial writes display the same alias but use different, legal DICOM
  character-set byte representations and come from different workstations;
* unchanged legacy finished products reopen with byte-identical field bytes;
* one component is renamed to another text inside the *original registered
  code-point range* of the old bench while the single true original record is
  preserved as an immutable generation;
* a parent Specific Character Set update changes the interpretation of the
  sequence item that inherits the parent setting, but not of the item that
  carries its own declaration; only the dependent item has to be re-sent, and
  the two generations of its original bytes can be compared.

All names are fictional.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCENARIO_ID = "GSB1109-PERSONAL-63028"
SCENARIO_TITLE_ZH = "双语校准台 DICOM 设备部件别名登记与字符集溯源"
FICTIONAL_NOTICE_ZH = (
    "本交付物中的设备、站点、工作站、机构与部件名称全部为虚构名称，"
    "不对应任何真实厂商、产品或机构。"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DELIVERABLES_DIR = REPO_ROOT / "deliverables"
CURRENT_CATALOG_DIR = DELIVERABLES_DIR / "current_catalog"
OLD_SAMPLES_DIR = DELIVERABLES_DIR / "old_site_samples"
CROSS_SAMPLES_DIR = DELIVERABLES_DIR / "cross_site_samples"
EVIDENCE_DIR = DELIVERABLES_DIR / "evidence"

# ---------------------------------------------------------------------------
# DICOM constants
# ---------------------------------------------------------------------------

#: Secondary Capture Image Storage - the metadata carrier used by the
#: canonical pydicom Chinese charset fixtures (chrX1/chrX2).
SOP_CLASS_UID = "1.2.840.10008.5.1.4.1.1.7"
#: Explicit VR Little Endian.
TRANSFER_SYNTAX_UID = "1.2.840.10008.1.2.1"
#: Deterministic, clearly fictional UID root for this exercise.
UID_ROOT = "1.2.999.63028"
IMPLEMENTATION_CLASS_UID = f"{UID_ROOT}.9.1"
IMPLEMENTATION_VERSION_NAME = "GSB63028V1"

#: Private creator element (0043,0010); private block 0x10 -> (0043,10xx).
PRIVATE_CREATOR_TAG = 0x00430010
PRIVATE_CREATOR = "GSB63028FIC"

TAG_REGISTRATION_ID = 0x00431001
TAG_WORKSTATION_ID = 0x00431002
#: The audited component alias field (VR=LO, charset-customisable).
TAG_COMPONENT_ALIAS = 0x00431003
TAG_RECORD_GENERATION = 0x00431004
#: The originally registered code-point scope of the writing bench.
TAG_CODEPOINT_SCOPE = 0x00431005
TAG_FICTIONAL_MARK = 0x00431006
#: Private Component Registration Sequence (VR=SQ).
TAG_COMPONENT_SEQUENCE = 0x00431007
#: SHA-256 of the previous generation's complete DICOM sample.
TAG_PREVIOUS_SHA256 = 0x00431008
TAG_CHANGE_REASON = 0x00431009
TAG_ALIAS_EN = 0x0043100A
TAG_COMPONENT_CODE = 0x0043100B

#: Exact DICOM (0008,0005) Specific Character Set values used on disk.
SCS_LEGACY_GB2312 = ["ISO_IR 6", "ISO 2022 IR 58"]
SCS_UTF8 = "ISO_IR 192"
SCS_GB18030 = "GB18030"

#: The old Cangwu bench's original registered code-point range.
LEGACY_SCOPE_LABEL = "GB2312 (ISO 2022 IR 58)"
LEGACY_SCOPE_CODEC = "gb2312"
#: A character outside that registered range, used by the audit to prove the
#: old-bench range guard really rejects out-of-range renames.
OUT_OF_SCOPE_TEXT = "导光𠮷准"  # contains U+20BB7, not representable in GB2312


# ---------------------------------------------------------------------------
# Fictional organisations / workstations / components
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Station:
    station_id: str
    site_code: str
    site_name_zh: str
    bench_name_zh: str
    role_zh: str


STATION_CW = Station(
    station_id="CW-LEGACY-01",
    site_code="CANGWU",
    site_name_zh="苍梧虚构校准站",
    bench_name_zh="MOCKLUMEN BCS-630 双语校准台·旧台",
    role_zh="旧工作站（原登记码位范围 GB2312 / ISO 2022 IR 58）",
)

STATION_QX = Station(
    station_id="QX-UTF8-02",
    site_code="QIXIA",
    site_name_zh="栖霞虚构校准站",
    bench_name_zh="MOCKLUMEN BCS-630 双语校准台·新目录台",
    role_zh="新工作站（统一 ISO_IR 192 / UTF-8 检索）",
)


@dataclass(frozen=True)
class Component:
    code: str
    name_zh: str
    alias_en: str


COMP_HEAD = Component(
    code="CM-H630-HD",
    name_zh="曜衡 H-630 校准头（虚构）",
    alias_en="YAOHENG-CAL-HEAD",
)
COMP_G1 = Component(
    code="CM-H630-G1",
    name_zh="导光校准子件 G-1（虚构）",
    alias_en="LIGHT-GUIDE-CAL-G1",
)
COMP_M2 = Component(
    code="CM-H630-M2",
    name_zh="拾波校准子件 M-2（虚构）",
    alias_en="PICKUP-CAL-CORE-M2",
)
COMP_PX = Component(
    code="CM-H630-PX",
    name_zh="头包·依赖父声明子件 X（虚构）",
    alias_en="PARENT-DEPENDENT-X",
)
COMP_PY = Component(
    code="CM-H630-PY",
    name_zh="头包·自带字符设置子件 Y（虚构）",
    alias_en="OWN-CHARSET-ITEM-Y",
)


# ---------------------------------------------------------------------------
# Artifact / occurrence declarations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldLocator:
    """Coordinates of the audited alias field inside a DICOM file."""

    kind: str  # "top" or "sequence_item"
    tag: int = TAG_COMPONENT_ALIAS
    seq_tag: int | None = None
    item_index: int | None = None

    def machine(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "tag": f"({self.tag >> 16:04X},{self.tag & 0xFFFF:04X})",
            "tag_int": self.tag,
            "seq_tag": (
                f"({self.seq_tag >> 16:04X},{self.seq_tag & 0xFFFF:04X})"
                if self.seq_tag is not None
                else None
            ),
            "item_index": self.item_index,
        }

    def human(self) -> str:
        alias = f"({self.tag >> 16:04X},{self.tag & 0xFFFF:04X}) ComponentAlias"
        if self.kind == "top":
            return f"dataset root -> {alias}"
        seq = f"({self.seq_tag >> 16:04X},{self.seq_tag & 0xFFFF:04X}) ComponentRegistrationSequence"
        return f"{seq} item[{self.item_index}] -> {alias}"


@dataclass(frozen=True)
class OccurrenceSpec:
    """One audited alias write (one field occurrence in one sample)."""

    occ_id: str
    registration_id: str
    component: Component
    alias_zh: str
    station: Station
    generation: str  # "INIT" | "GEN1" | "GEN2"
    catalog_status: str  # "current" | "history"
    #: Declaration that governs this exact field: the file-top SCS for a
    #: root field or an inherited sequence item, or the item's own SCS.
    scs_declared: str | list[str]
    #: Where the declaration lives.
    scs_location: str  # "file-top" | "sequence-item-own"
    locator: FieldLocator
    scenario_group: str
    summary_zh: str
    parent_dependent: bool = False
    record_chain_id: str | None = None
    change_reason: str | None = None


@dataclass(frozen=True)
class ArtifactSpec:
    artifact_id: str
    #: Path relative to ``deliverables/``.
    relative_path: str
    station: Station
    scenario_group: str
    title_zh: str
    sop_suffix: str
    top_scs: str | list[str]
    institution_zh: str
    model_name: str
    serial: str
    study_description: str
    build_kind: str  # "standalone" | "head_package"
    generation_label: str
    occurrence_ids: tuple[str, ...]
    scope_label: str = LEGACY_SCOPE_LABEL
    prev_artifact_id: str | None = None
    change_reason: str | None = None


# The two initial writes that display the same alias.
OCC_HD_CW = OccurrenceSpec(
    occ_id="OCC-01-HD-CW-INIT",
    registration_id="REG-630-HD",
    component=COMP_HEAD,
    alias_zh="曜衡校准",
    station=STATION_CW,
    generation="INIT",
    catalog_status="current",
    scs_declared=SCS_LEGACY_GB2312,
    scs_location="file-top",
    locator=FieldLocator(kind="top"),
    scenario_group="initial_pair",
    summary_zh=(
        "初始件·苍梧旧台写入的同一显示别名；GB2312 经 ISO 2022 IR 58 转义表示，"
        "与栖霞新台的 UTF-8 字节不同但显示相同。"
    ),
)

OCC_HD_QX = OccurrenceSpec(
    occ_id="OCC-02-HD-QX-INIT",
    registration_id="REG-630-HD",
    component=COMP_HEAD,
    alias_zh="曜衡校准",
    station=STATION_QX,
    generation="INIT",
    catalog_status="current",
    scs_declared=SCS_UTF8,
    scs_location="file-top",
    locator=FieldLocator(kind="top"),
    scenario_group="initial_pair",
    summary_zh=(
        "初始件·栖霞新目录台写入的同一显示别名；ISO_IR 192 (UTF-8) 表示，"
        "是新目录 UTF-8 检索的规范来源之一。"
    ),
)

# Unchanged old-bench finished product whose sub-component carries its own
# character setting (GB18030), distinct from the station's GB2312 range.
OCC_M2_FINISHED = OccurrenceSpec(
    occ_id="OCC-03-M2-CW-FINISHED",
    registration_id="REG-630-M2",
    component=COMP_M2,
    alias_zh="拾波校准",
    station=STATION_CW,
    generation="FINISHED",
    catalog_status="current",
    scs_declared=SCS_GB18030,
    scs_location="file-top",
    locator=FieldLocator(kind="top"),
    scenario_group="old_finished",
    summary_zh=(
        "未改的旧台成品：同一校准头的子部件 M-2 自带 GB18030 字符设置；"
        "重新打开后字段原字节必须与原件逐字节相同。"
    ),
)

# Rename chain for G-1: generation 1 is the single true original record.
OCC_G1_GEN1 = OccurrenceSpec(
    occ_id="OCC-04-G1-CW-GEN1-ORIGINAL",
    registration_id="REG-630-G1",
    component=COMP_G1,
    alias_zh="导光校准",
    station=STATION_CW,
    generation="GEN1",
    catalog_status="history",
    scs_declared=SCS_LEGACY_GB2312,
    scs_location="file-top",
    locator=FieldLocator(kind="top"),
    scenario_group="rename",
    summary_zh=(
        "G-1 别名第一次写入（真实原记录，永久保留、不被覆盖）；"
        "字节为原登记码位范围 GB2312 的 ISO 2022 IR 58 表示。"
    ),
    record_chain_id="CHAIN-REG-630-G1",
)

OCC_G1_GEN2 = OccurrenceSpec(
    occ_id="OCC-05-G1-CW-GEN2-RENAMED",
    registration_id="REG-630-G1",
    component=COMP_G1,
    alias_zh="导光定标",
    station=STATION_CW,
    generation="GEN2",
    catalog_status="current",
    scs_declared=SCS_LEGACY_GB2312,
    scs_location="file-top",
    locator=FieldLocator(kind="top"),
    scenario_group="rename",
    summary_zh=(
        "G-1 后来改用旧机能表达的另一个文字“导光定标”；新文字仍严格落在"
        "原登记码位范围 GB2312 内，与 GEN1 同属一条真实登记记录链。"
    ),
    record_chain_id="CHAIN-REG-630-G1",
    change_reason="ALIAS_RENAME_WITHIN_ORIGINAL_CODEPOINT_RANGE",
)

# Head parent-declaration migration package, generation 1.
OCC_PX_GEN1 = OccurrenceSpec(
    occ_id="OCC-06-PKG-X-GEN1-DEPENDENT",
    registration_id="REG-630-PX",
    component=COMP_PX,
    alias_zh="同衡校准",
    station=STATION_CW,
    generation="GEN1",
    catalog_status="history",
    scs_declared=SCS_LEGACY_GB2312,  # inherited: item has no own SCS
    scs_location="inherited-from-file-top",
    locator=FieldLocator(
        kind="sequence_item",
        seq_tag=TAG_COMPONENT_SEQUENCE,
        item_index=0,
    ),
    scenario_group="head_migration",
    summary_zh=(
        "头包 GEN1·子件 X 未自带 SpecificCharacterSet，按 DICOM 7.5.3 "
        "继承父声明 ISO_IR 6 + ISO 2022 IR 58；字段为 GB2312 转义字节。"
    ),
    parent_dependent=True,
    record_chain_id="CHAIN-REG-630-PX",
)

OCC_PY_GEN1 = OccurrenceSpec(
    occ_id="OCC-07-PKG-Y-GEN1-OWNCHARSET",
    registration_id="REG-630-PY",
    component=COMP_PY,
    alias_zh="同衡校准",
    station=STATION_CW,
    generation="GEN1",
    catalog_status="history",
    scs_declared=SCS_UTF8,  # item carries its own SCS
    scs_location="sequence-item-own",
    locator=FieldLocator(
        kind="sequence_item",
        seq_tag=TAG_COMPONENT_SEQUENCE,
        item_index=1,
    ),
    scenario_group="head_migration",
    summary_zh=(
        "头包 GEN1·子件 Y 自带 ISO_IR 192 声明，父声明为 GB2312 也不影响其解释；"
        "字段为 UTF-8 字节。"
    ),
    parent_dependent=False,
    record_chain_id="CHAIN-REG-630-PY",
)

# Head package generation 2 after the parent declaration update to UTF-8.
OCC_PX_GEN2 = OccurrenceSpec(
    occ_id="OCC-08-PKG-X-GEN2-RESENT",
    registration_id="REG-630-PX",
    component=COMP_PX,
    alias_zh="同衡校准",
    station=STATION_CW,
    generation="GEN2",
    catalog_status="current",
    scs_declared=SCS_UTF8,  # inherited from the updated parent
    scs_location="inherited-from-file-top",
    locator=FieldLocator(
        kind="sequence_item",
        seq_tag=TAG_COMPONENT_SEQUENCE,
        item_index=0,
    ),
    scenario_group="head_migration",
    summary_zh=(
        "父声明更新为 ISO_IR 192 后，依赖父设置的 X 解释真正改变，"
        "因此只有 X 被要求重发：GEN2 中 X 以 UTF-8 原字节重写。"
    ),
    parent_dependent=True,
    record_chain_id="CHAIN-REG-630-PX",
    change_reason="PARENT_SCS_UPDATE_IR58_TO_UTF8_RESEND_DEPENDENT_ITEM",
)

OCC_PY_GEN2 = OccurrenceSpec(
    occ_id="OCC-09-PKG-Y-GEN2-UNCHANGED",
    registration_id="REG-630-PY",
    component=COMP_PY,
    alias_zh="同衡校准",
    station=STATION_CW,
    generation="GEN2",
    catalog_status="current",
    scs_declared=SCS_UTF8,  # still its own declaration
    scs_location="sequence-item-own",
    locator=FieldLocator(
        kind="sequence_item",
        seq_tag=TAG_COMPONENT_SEQUENCE,
        item_index=1,
    ),
    scenario_group="head_migration",
    summary_zh=(
        "自带设置的 Y 不受父声明更新影响，无需重发；GEN1/GEN2 两处字段原字节"
        "逐字节相同，仍按自带 UTF-8 读出。"
    ),
    parent_dependent=False,
    record_chain_id="CHAIN-REG-630-PY",
)

OCCURRENCES: tuple[OccurrenceSpec, ...] = (
    OCC_HD_CW,
    OCC_HD_QX,
    OCC_M2_FINISHED,
    OCC_G1_GEN1,
    OCC_G1_GEN2,
    OCC_PX_GEN1,
    OCC_PY_GEN1,
    OCC_PX_GEN2,
    OCC_PY_GEN2,
)

OCCURRENCE_BY_ID: dict[str, OccurrenceSpec] = {o.occ_id: o for o in OCCURRENCES}


# ---------------------------------------------------------------------------
# Artifacts (physical DICOM samples)
# ---------------------------------------------------------------------------

ARTIFACTS: tuple[ArtifactSpec, ...] = (
    ArtifactSpec(
        artifact_id="ART-01-INIT-CW-HD",
        relative_path="old_site_samples/initial_pair/INIT-CW-LEGACY-01_HD-alias_IR58.dcm",
        station=STATION_CW,
        scenario_group="initial_pair",
        title_zh="初始件·苍梧旧台·同显示别名（GB2312/ISO2022 IR58 字节）",
        sop_suffix="63028.1.1.1",
        top_scs=SCS_LEGACY_GB2312,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-BCS-630-LEGACY (FICTIONAL)",
        serial="FIC-SN-H630-CW01",
        study_description="GSB63028 INITIAL PAIR - CW LEGACY WRITE (FICTIONAL)",
        build_kind="standalone",
        generation_label="INIT",
        occurrence_ids=("OCC-01-HD-CW-INIT",),
    ),
    ArtifactSpec(
        artifact_id="ART-02-INIT-QX-HD",
        relative_path="cross_site_samples/initial_pair/INIT-QX-UTF8-02_HD-alias_UTF8.dcm",
        station=STATION_QX,
        scenario_group="initial_pair",
        title_zh="初始件·栖霞新台·同显示别名（UTF-8 字节）",
        sop_suffix="63028.1.2.1",
        top_scs=SCS_UTF8,
        institution_zh=STATION_QX.site_name_zh,
        model_name="MOCKLUMEN-BCS-630-NEWCAT (FICTIONAL)",
        serial="FIC-SN-H630-QX02",
        study_description="GSB63028 INITIAL PAIR - QIXIA UTF8 WRITE (FICTIONAL)",
        build_kind="standalone",
        generation_label="INIT",
        occurrence_ids=("OCC-02-HD-QX-INIT",),
    ),
    ArtifactSpec(
        artifact_id="ART-03-FINISHED-CW-M2",
        relative_path="old_site_samples/old_finished/FIN-CW-LEGACY-01_M2-alias_GB18030.dcm",
        station=STATION_CW,
        scenario_group="old_finished",
        title_zh="未改旧台成品·子件 M-2 自带 GB18030 设置",
        sop_suffix="63028.1.3.1",
        top_scs=SCS_GB18030,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-BCS-630-LEGACY (FICTIONAL)",
        serial="FIC-SN-H630-CW01",
        study_description="GSB63028 UNCHANGED OLD FINISHED PRODUCT - M2 (FICTIONAL)",
        build_kind="standalone",
        generation_label="FINISHED",
        occurrence_ids=("OCC-03-M2-CW-FINISHED",),
    ),
    ArtifactSpec(
        artifact_id="ART-04-RENAME-CW-G1-GEN1",
        relative_path="old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN1_original_IR58.dcm",
        station=STATION_CW,
        scenario_group="rename",
        title_zh="G-1 别名原始真实记录 GEN1（不可覆盖）",
        sop_suffix="63028.1.4.1",
        top_scs=SCS_LEGACY_GB2312,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-BCS-630-LEGACY (FICTIONAL)",
        serial="FIC-SN-H630-CW01",
        study_description="GSB63028 RENAME CHAIN G1 GEN1 ORIGINAL RECORD (FICTIONAL)",
        build_kind="standalone",
        generation_label="GEN1",
        occurrence_ids=("OCC-04-G1-CW-GEN1-ORIGINAL",),
    ),
    ArtifactSpec(
        artifact_id="ART-05-RENAME-CW-G1-GEN2",
        relative_path="old_site_samples/rename/REN-CW-LEGACY-01_G1-GEN2_renamed_IR58.dcm",
        station=STATION_CW,
        scenario_group="rename",
        title_zh="G-1 别名改名 GEN2（仍在原 GB2312 码位范围内）",
        sop_suffix="63028.1.5.1",
        top_scs=SCS_LEGACY_GB2312,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-BCS-630-LEGACY (FICTIONAL)",
        serial="FIC-SN-H630-CW01",
        study_description="GSB63028 RENAME CHAIN G1 GEN2 WITHIN ORIGINAL RANGE (FICTIONAL)",
        build_kind="standalone",
        generation_label="GEN2",
        occurrence_ids=("OCC-05-G1-CW-GEN2-RENAMED",),
        prev_artifact_id="ART-04-RENAME-CW-G1-GEN1",
        change_reason="ALIAS_RENAME_WITHIN_ORIGINAL_CODEPOINT_RANGE",
    ),
    ArtifactSpec(
        artifact_id="ART-06-HEAD-PKG-GEN1",
        relative_path="old_site_samples/head_migration/HEAD-H630-PKG_GEN1_parent-IR58.dcm",
        station=STATION_CW,
        scenario_group="head_migration",
        title_zh="校准头登记包 GEN1·父声明 GB2312/IR58（X 继承，Y 自带 UTF-8）",
        sop_suffix="63028.1.6.1",
        top_scs=SCS_LEGACY_GB2312,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-H630-HEAD-PKG (FICTIONAL)",
        serial="FIC-SN-H630-HEAD",
        study_description="GSB63028 HEAD PACKAGE GEN1 PARENT IR58 (FICTIONAL)",
        build_kind="head_package",
        generation_label="GEN1",
        occurrence_ids=("OCC-06-PKG-X-GEN1-DEPENDENT", "OCC-07-PKG-Y-GEN1-OWNCHARSET"),
    ),
    ArtifactSpec(
        artifact_id="ART-07-HEAD-PKG-GEN2",
        relative_path="old_site_samples/head_migration/HEAD-H630-PKG_GEN2_parent-UTF8.dcm",
        station=STATION_CW,
        scenario_group="head_migration",
        title_zh="校准头登记包 GEN2·父声明更新 UTF-8（仅 X 重发，Y 原样）",
        sop_suffix="63028.1.7.1",
        top_scs=SCS_UTF8,
        institution_zh=STATION_CW.site_name_zh,
        model_name="MOCKLUMEN-H630-HEAD-PKG (FICTIONAL)",
        serial="FIC-SN-H630-HEAD",
        study_description="GSB63028 HEAD PACKAGE GEN2 PARENT UTF8 X RESENT (FICTIONAL)",
        build_kind="head_package",
        generation_label="GEN2",
        occurrence_ids=("OCC-08-PKG-X-GEN2-RESENT", "OCC-09-PKG-Y-GEN2-UNCHANGED"),
        prev_artifact_id="ART-06-HEAD-PKG-GEN1",
        change_reason="PARENT_SCS_UPDATE_IR58_TO_UTF8_RESEND_DEPENDENT_ITEM",
    ),
)

ARTIFACT_BY_ID: dict[str, ArtifactSpec] = {a.artifact_id: a for a in ARTIFACTS}

#: Mapping occurrence -> the artifact that physically contains it.
OCCURRENCE_ARTIFACT: dict[str, str] = {
    occ.occ_id: art.artifact_id
    for art in ARTIFACTS
    for occ_id in art.occurrence_ids
    for occ in [OCCURRENCE_BY_ID[occ_id]]
}

# ---------------------------------------------------------------------------
# Catalog query demos (the deliverable "current search results")
# ---------------------------------------------------------------------------

QUERY_DEMOS: tuple[dict[str, Any], ...] = (
    {
        "query": "曜衡校准",
        "include_history": False,
        "expect_occ_ids": ("OCC-01-HD-CW-INIT", "OCC-02-HD-QX-INIT"),
        "purpose_zh": "两笔同显示别名分别命中苍梧旧台与栖霞新台的当前写入",
    },
    {
        "query": "同衡校准",
        "include_history": False,
        "expect_occ_ids": ("OCC-08-PKG-X-GEN2-RESENT", "OCC-09-PKG-Y-GEN2-UNCHANGED"),
        "purpose_zh": "父声明更新后当前头包中两处同显示（一处重发、一处原样）",
    },
    {
        "query": "导光定标",
        "include_history": False,
        "expect_occ_ids": ("OCC-05-G1-CW-GEN2-RENAMED",),
        "purpose_zh": "改名后的当前别名命中 G-1 GEN2",
    },
    {
        "query": "导光校准",
        "include_history": True,
        "expect_occ_ids": ("OCC-04-G1-CW-GEN1-ORIGINAL",),
        "purpose_zh": "带历史检索可回到 G-1 不可覆盖的原始别名与原字节",
    },
    {
        "query": "拾波校准",
        "include_history": False,
        "expect_occ_ids": ("OCC-03-M2-CW-FINISHED",),
        "purpose_zh": "未改子件 M-2 按自带 GB18030 原字节读出并可检索",
    },
)

#: Real manufacturer names that must never appear in the fictional data.
FORBIDDEN_REAL_VENDOR_TOKENS = (
    "SIEMENS",
    "GE HEALTHCARE",
    "PHILIPS",
    "CANON MEDICAL",
    "TOSHIBA",
    "HITACHI",
    "MINDRAY",
    "联影",
    "迈瑞",
    "东软",
    "万东",
)
