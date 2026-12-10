"""Product writers: byte-preserving legacy exports and new-standard exports."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.dataelem import DataElement
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage

from . import standard as std
from .model import ScenarioConfig
from .rules import LegacyEdit, RecordPlan
from .source import SourceDocument
from .stream import serialize_file
from .tags import tag_hex


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_legacy_bytes(
    source_path: str | Path,
    edits: list[LegacyEdit],
    vr_hints: dict[int, str] | None = None,
    source_doc: SourceDocument | None = None,
) -> bytes:
    """Apply authorised edits to a source and re-emit with byte preservation."""
    doc = source_doc or SourceDocument.load(source_path, vr_hints=vr_hints)
    nodes = doc.nodes
    for edit in edits:
        if edit.kind == "wiring" or not _path_has_leaf(nodes, edit.path):
            from .stream import upsert_leaf

            upsert_leaf(
                nodes, edit.path, edit.vr, edit.value,
                source_implicit=doc.implicit,
            )
        else:
            from .stream import set_leaf_value

            set_leaf_value(nodes, edit.path, edit.vr, edit.value)
    return serialize_file(doc.meta_bytes, nodes, doc.implicit)


def _path_has_leaf(nodes, path) -> bool:
    from .stream import has_path

    return has_path(nodes, path)


def write_legacy_export(
    source_path: str | Path,
    destination: str | Path,
    plan: RecordPlan,
    vr_hints: dict[int, str] | None = None,
) -> dict[str, Any]:
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = build_legacy_bytes(source_path, plan.legacy_edits, vr_hints)
    destination.write_bytes(payload)
    return {
        "path": str(destination),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "edits": [
            {"path": [tag_hex(s) if isinstance(s, int) else [tag_hex(s[0]), s[1]] for s in e.path],
             "vr": e.vr, "value": e.value, "kind": e.kind, "reason": e.reason}
            for e in plan.legacy_edits
        ],
    }


def _copy_known_standard_attributes(source_path: Path, destination: Dataset) -> None:
    """Copy official dictionary attributes (non-private leaves) to the new file."""
    import pydicom.datadict as dd
    import pydicom

    source = pydicom.dcmread(str(source_path))
    for element in source.iterall():
        if element.tag.group == 0x0002:
            continue
        if element.tag.is_private:
            continue
        try:
            dd.get_entry(element.tag)
        except KeyError:
            continue
        if element.VR == "SQ":
            continue
        try:
            destination.add(DataElement(element.tag, element.VR, element.value))
        except Exception:
            # Never let an exotic copied attribute block the new export.
            continue


def write_new_export(
    source_path: str | Path,
    destination: str | Path,
    config: ScenarioConfig,
    record_id: str,
    plan: RecordPlan,
    export_sop_uid: str,
) -> dict[str, Any]:
    """Write the new-generation terminal product with the standard option items."""
    source_path = Path(source_path)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    ds = Dataset()
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = export_sop_uid
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = "1.3.6.1.4.1.63021.1.999"
    file_meta.ImplementationVersionName = "GSBMIG1"
    ds.file_meta = file_meta
    # The governed standard module carries UTF-8 Chinese meaning text.
    ds.SpecificCharacterSet = "ISO_IR 192"

    _copy_known_standard_attributes(source_path, ds)

    ds.add(DataElement(std.T_BATCH_ID, "LO", config.batch_id))
    ds.add(DataElement(std.T_RULE_VERSION, "LO", std.RULE_VERSION))
    ds.add(DataElement(std.T_SOURCE_RECORD_ID, "SH", record_id))
    ds.add(DataElement(std.T_MIGRATION_STATUS, "CS", std.status_cs(plan.status)))

    record_mappings = config.mappings_for_record(record_id)
    canonical_values = {m.new_value for m in record_mappings}
    if len(canonical_values) == 1 and record_mappings:
        canonical = record_mappings[0]
        ds.add(DataElement(std.T_OPTION_CODE, "CS", canonical.new_value))
        ds.add(DataElement(std.T_OPTION_MEANING, "LO", canonical.new_meaning))

    segment_items: list[Dataset] = []
    mapping_by_locator = {m.locator: m for m in record_mappings}
    for decision in plan.decisions:
        segment = decision.segment
        item = Dataset()
        item.add(DataElement(std.T_SEGMENT_ID, "SH", segment.segment_id))
        mapping = mapping_by_locator.get(segment.locator)
        if mapping is not None:
            item.add(DataElement(std.T_SEGMENT_OPTION_CODE, "CS", mapping.new_value))
            item.add(DataElement(std.T_SEGMENT_MEANING, "LO", mapping.new_meaning))
            item.add(DataElement(std.T_SOURCE_CREATOR, "LO", mapping.real_creator))
            item.add(DataElement(std.T_SOURCE_TAG, "SH", mapping.source_tag_display or tag_hex(mapping.locator[-1][0] if isinstance(mapping.locator[-1], tuple) else mapping.locator[-1])))
            item.add(DataElement(std.T_SOURCE_CODE, "US", int(decision.source_code_read or mapping.source_code)))
        else:
            item.add(DataElement(std.T_SOURCE_CREATOR, "LO", segment.creator))
        item.add(DataElement(std.T_CONTROL_VALUE, "SH", decision.control_read))
        item.add(DataElement(std.T_APPROVED_CODES, "US", sorted(decision.approved)))
        if segment.delivery_id:
            item.add(DataElement(std.T_DELIVERY_ID, "SH", segment.delivery_id))
        if plan.reconciliation is not None and segment.segment_id in plan.reconciliation.member_segment_ids:
            item.add(DataElement(std.T_RECONCILED_CODE, "US", plan.reconciliation.code))
        segment_items.append(item)

    if segment_items:
        ds.add(DataElement(std.T_SEGMENT_SEQUENCE, "SQ", segment_items))

    ds.SOPInstanceUID = export_sop_uid
    ds.save_as(str(destination), enforce_file_format=True)
    payload = destination.read_bytes()
    return {
        "path": str(destination),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "status": plan.status,
    }
