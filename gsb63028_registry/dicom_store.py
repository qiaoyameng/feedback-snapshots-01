"""DICOM sample construction and byte-exact field inspection.

The samples are written with pydicom as Explicit VR Little Endian DICOM
files (Part 10 preamble + ``DICM`` + file meta).  The audited alias bytes
are always read back out of the *written file* through
:meth:`Dataset.get_item`, which returns the stored ``RawDataElement`` bytes
without re-encoding, so the evidence records the actual on-disk field bytes
recognised by a DICOM reader.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydicom import dcmread
from pydicom.charset import convert_encodings, encode_string
from pydicom.dataelem import DataElement
from pydicom.dataset import Dataset, FileMetaDataset

from . import spec


class CodePointScopeError(ValueError):
    """Raised when an alias uses code points outside a bench's registered range."""


def deterministic_sop_uid(suffix: str) -> str:
    return f"{spec.UID_ROOT}.{suffix}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_field_bytes(alias: str, scs_declared: str | list[str]) -> bytes:
    """Return the exact value bytes pydicom's writer puts in the alias field.

    This mirrors ``filewriter.write_text`` -> ``charset.encode_string`` with
    the encodings converted from the field-governing Specific Character Set.
    """
    return encode_string(alias, convert_encodings(scs_declared))


def assert_in_registered_scope(text: str, codec: str = spec.LEGACY_SCOPE_CODEC) -> None:
    """Enforce the old bench's original registered code-point range.

    The legacy Cangwu bench only ever registered GB2312 (ISO 2022 IR 58)
    code points for alias writes.  A later rename is accepted only when every
    character is encodable in that same registered range; otherwise the old
    workstation must refuse the write rather than silently extend its set.
    """
    try:
        text.encode(codec, errors="strict")
    except UnicodeEncodeError as exc:
        bad = text[exc.start] if exc.start < len(text) else "?"
        raise CodePointScopeError(
            f"Alias {text!r} contains {bad!r} (U+{ord(bad):04X}) outside the "
            f"originally registered code-point range {codec.upper()} "
            f"({spec.LEGACY_SCOPE_LABEL}); old bench refuses the write"
        ) from exc


def build_file_meta(sop_uid: str) -> FileMetaDataset:
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = spec.SOP_CLASS_UID
    meta.MediaStorageSOPInstanceUID = sop_uid
    meta.TransferSyntaxUID = spec.TRANSFER_SYNTAX_UID
    meta.ImplementationClassUID = spec.IMPLEMENTATION_CLASS_UID
    meta.ImplementationVersionName = spec.IMPLEMENTATION_VERSION_NAME
    return meta


def _add_private_registration(
    ds: Dataset,
    *,
    registration_id: str,
    workstation_id: str,
    generation: str,
    scope_label: str,
    prev_sha256: str | None = None,
    change_reason: str | None = None,
) -> None:
    ds.add(DataElement(spec.PRIVATE_CREATOR_TAG, "LO", spec.PRIVATE_CREATOR))
    ds.add(DataElement(spec.TAG_REGISTRATION_ID, "LO", registration_id))
    ds.add(DataElement(spec.TAG_WORKSTATION_ID, "LO", workstation_id))
    ds.add(DataElement(spec.TAG_RECORD_GENERATION, "SH", generation))
    ds.add(DataElement(spec.TAG_CODEPOINT_SCOPE, "LO", scope_label))
    ds.add(DataElement(spec.TAG_FICTIONAL_MARK, "LO", "FICTIONAL-ONLY"))
    if prev_sha256 is not None:
        ds.add(DataElement(spec.TAG_PREVIOUS_SHA256, "LO", prev_sha256))
    if change_reason:
        ds.add(DataElement(spec.TAG_CHANGE_REASON, "LO", change_reason))


def _add_identity(ds: Dataset, artifact: spec.ArtifactSpec, component_code: str) -> None:
    ds.file_meta = build_file_meta(deterministic_sop_uid(artifact.sop_suffix))
    ds.SpecificCharacterSet = artifact.top_scs
    ds.Manufacturer = "MOCKLUMEN MEDICAL (FICTIONAL)"
    ds.ManufacturerModelName = artifact.model_name
    ds.StationName = artifact.station.station_id
    ds.InstitutionName = artifact.institution_zh
    ds.DeviceSerialNumber = artifact.serial
    ds.DeviceID = component_code
    ds.StudyID = spec.SCENARIO_ID.split("-")[-1]  # "63028"
    ds.StudyDescription = artifact.study_description
    ds.SoftwareVersions = "FIC-BCS630-REG/1.0"


def _alias_item(occ: spec.OccurrenceSpec) -> Dataset:
    """Build one sequence item carrying one component alias write."""
    item = Dataset()
    if occ.scs_location == "sequence-item-own":
        item.SpecificCharacterSet = occ.scs_declared
    item.add(DataElement(spec.TAG_REGISTRATION_ID, "LO", occ.registration_id))
    item.add(DataElement(spec.TAG_COMPONENT_CODE, "LO", occ.component.code))
    item.add(DataElement(spec.TAG_WORKSTATION_ID, "LO", occ.station.station_id))
    item.add(DataElement(spec.TAG_RECORD_GENERATION, "SH", occ.generation))
    item.add(DataElement(spec.TAG_CODEPOINT_SCOPE, "LO", spec.LEGACY_SCOPE_LABEL))
    item.add(DataElement(spec.TAG_FICTIONAL_MARK, "LO", "FICTIONAL-ONLY"))
    item.add(DataElement(spec.TAG_ALIAS_EN, "LO", occ.component.alias_en))
    item.add(DataElement(spec.TAG_COMPONENT_ALIAS, "LO", occ.alias_zh))
    return item


def build_dataset(
    artifact: spec.ArtifactSpec,
    *,
    previous_sha256: str | None = None,
) -> Dataset:
    """Construct the in-memory DICOM dataset for an artifact declaration."""
    if artifact.build_kind == "standalone":
        occ = spec.OCCURRENCE_BY_ID[artifact.occurrence_ids[0]]
        assert artifact.occurrence_ids == (occ.occ_id,)
        ds = Dataset()
        _add_identity(ds, artifact, occ.component.code)
        _add_private_registration(
            ds,
            registration_id=occ.registration_id,
            workstation_id=artifact.station.station_id,
            generation=artifact.generation_label,
            scope_label=artifact.scope_label,
            prev_sha256=previous_sha256,
            change_reason=artifact.change_reason or occ.change_reason,
        )
        ds.add(DataElement(spec.TAG_COMPONENT_CODE, "LO", occ.component.code))
        ds.add(DataElement(spec.TAG_ALIAS_EN, "LO", occ.component.alias_en))
        ds.add(DataElement(spec.TAG_COMPONENT_ALIAS, "LO", occ.alias_zh))
        return ds

    if artifact.build_kind == "head_package":
        occ_x = spec.OCCURRENCE_BY_ID[artifact.occurrence_ids[0]]
        occ_y = spec.OCCURRENCE_BY_ID[artifact.occurrence_ids[1]]
        ds = Dataset()
        _add_identity(ds, artifact, spec.COMP_HEAD.code)
        _add_private_registration(
            ds,
            registration_id="REG-630-HD-PKG",
            workstation_id=artifact.station.station_id,
            generation=artifact.generation_label,
            scope_label=spec.LEGACY_SCOPE_LABEL,
            prev_sha256=previous_sha256,
            change_reason=artifact.change_reason,
        )
        ds.add(
            DataElement(
                spec.TAG_COMPONENT_SEQUENCE,
                "SQ",
                [_alias_item(occ_x), _alias_item(occ_y)],
            )
        )
        return ds

    raise ValueError(f"Unknown build_kind {artifact.build_kind!r}")


def write_dicom(ds: Dataset, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(
        str(path),
        enforce_file_format=True,
        implicit_vr=False,
        little_endian=True,
        overwrite=True,
    )


@dataclass(frozen=True)
class FieldEvidence:
    raw_bytes: bytes
    raw_hex: str
    stored_length: int
    declared_scs: Any
    scs_resolution: str
    decoded_alias: str
    effective_python_encodings: list[str]


def _normalize_scs(value: Any) -> str | list[str] | None:
    """Turn a read-back CS value (str or pydicom MultiValue) into JSON-native data."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return [str(part) for part in value]


def _declared_scs_value(ds: Dataset, item: Dataset | None) -> tuple[Any, str]:
    if item is not None and 0x00080005 in item:
        return _normalize_scs(item[0x00080005].value), "sequence-item-own"
    top = ds[0x00080005] if 0x00080005 in ds else None
    if top is not None:
        return (
            _normalize_scs(top.value),
            "inherited-from-file-top" if item is not None else "file-top",
        )
    return None, "default-iso-ir-6"


def extract_field(path: Path, locator: spec.FieldLocator) -> FieldEvidence:
    """Reopen a sample from disk and extract the audited field's raw bytes."""
    ds = dcmread(str(path), force=True)

    item: Dataset | None = None
    if locator.kind == "top":
        raw_element = ds.get_item(locator.tag)
        if raw_element is None:
            raise KeyError(f"{path}: raw element {locator.tag:#010x} missing")
        raw_bytes = bytes(raw_element.value)
        declared, resolution = _declared_scs_value(ds, None)
    elif locator.kind == "sequence_item":
        if locator.seq_tag is None or locator.item_index is None:
            raise ValueError("sequence_item locator requires seq_tag and item_index")
        sequence = ds[locator.seq_tag].value
        item = sequence[locator.item_index]
        raw_element = item.get_item(locator.tag)
        if raw_element is None:
            raise KeyError(
                f"{path}: item {locator.item_index} raw element {locator.tag:#010x} missing"
            )
        raw_bytes = bytes(raw_element.value)
        declared, resolution = _declared_scs_value(ds, item)
    else:
        raise ValueError(f"Unknown locator kind {locator.kind!r}")

    ds.decode()
    if locator.kind == "top":
        decoded = ds[locator.tag].value
    else:
        decoded = item[locator.tag].value

    effective = convert_encodings(declared if declared is not None else ["ISO_IR 6"])
    return FieldEvidence(
        raw_bytes=raw_bytes,
        raw_hex=raw_bytes.hex(" "),
        stored_length=len(raw_bytes),
        declared_scs=declared,
        scs_resolution=resolution,
        decoded_alias=str(decoded),
        effective_python_encodings=effective,
    )


def reopen_decoded_alias(path: Path, locator: spec.FieldLocator) -> str:
    """Convenience wrapper used by tests and the catalog CLI checks."""
    return extract_field(path, locator).decoded_alias
