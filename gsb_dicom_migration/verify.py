"""Independent verification of the two export products.

Every product is re-parsed from the bytes actually written (never from the
in-memory tree), re-read with pydicom as an independent reader, and checked
against the plan.  Legacy products additionally get a global invariant: every
source leaf that was not an authorised edit must survive with byte-identical
encoded bytes in the export -- this is the "unknown parts keep original bytes"
and "third-party content at the two positions is not overwritten" guarantee.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import ScenarioConfig
from .rules import RecordPlan
from .source import SourceDocument
from .stream import iter_leaves
from .tags import TagPath, tag_hex


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class ReadbackExpectation:
    locator: TagPath
    vr: str
    expected: Any
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "locator": [
                tag_hex(s) if isinstance(s, int) else [tag_hex(s[0]), s[1]]
                for s in self.locator
            ],
            "vr": self.vr,
            "expected": self.expected,
        }


@dataclass
class ProductVerification:
    channel: str
    record_id: str
    path: str
    sha256: str
    ok: bool
    checks: list[Check] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "record_id": self.record_id,
            "path": self.path,
            "sha256": self.sha256,
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
        }

    def add(self, name: str, passed: bool, detail: str = "") -> None:
        self.checks.append(Check(name=name, passed=bool(passed), detail=detail))

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]


def leaf_raw_map(doc: SourceDocument) -> dict[TagPath, bytes]:
    return {path: (leaf.raw or b"") for path, leaf in iter_leaves(doc.nodes)}


def verify_legacy_product(
    *,
    channel: str,
    record_id: str,
    source_path: str | Path,
    product_path: str | Path,
    plan: RecordPlan,
    vr_hints: dict[int, str] | None = None,
    expectations: list[ReadbackExpectation] | None = None,
    sha256: str = "",
) -> ProductVerification:
    product_path = Path(product_path)
    result = ProductVerification(
        channel=channel,
        record_id=record_id,
        path=str(product_path),
        sha256=sha256,
        ok=True,
    )

    source = SourceDocument.load(source_path, vr_hints=vr_hints)
    try:
        product = SourceDocument.load(product_path, vr_hints=vr_hints)
        result.add("legacy_bytes_parse", True, f"{len(product.data)} bytes parsed")
    except Exception as exc:  # noqa: BLE001
        result.add("legacy_bytes_parse", False, repr(exc))
        result.ok = False
        return result

    # Independent pydicom read of the actual export bytes.
    try:
        pydicom_ds = product.pydicom_dataset()
        result.add(
            "pydicom_reread",
            True,
            f"TS={pydicom_ds.file_meta.TransferSyntaxUID if pydicom_ds.file_meta else '?'}",
        )
    except Exception as exc:  # noqa: BLE001
        result.add("pydicom_reread", False, repr(exc))
        result.ok = False

    # Every authorised edit reads back the intended value from real bytes.
    for edit in plan.legacy_edits:
        label = f"edit:{edit.kind}:{tag_hex(edit.path[-1][0] if isinstance(edit.path[-1], tuple) else edit.path[-1])}"
        try:
            actual = product.read(edit.path, edit.vr)
            if edit.vr in ("US", "SS", "UL", "SL"):
                passed = int(actual) == int(edit.value)
                detail = f"expected {edit.value}, read {actual}"
            else:
                passed = str(actual).strip() == str(edit.value).strip()
                detail = f"expected {edit.value!r}, read {actual!r}"
            result.add(label, passed, detail)
            if not passed:
                result.ok = False
        except Exception as exc:  # noqa: BLE001
            result.add(label, False, repr(exc))
            result.ok = False

    # Explicit scenario readback expectations (metric versions, controls, etc.).
    for expectation in expectations or []:
        try:
            actual = product.read(expectation.locator, expectation.vr)
            if isinstance(expectation.expected, int):
                passed = int(actual) == expectation.expected
            else:
                passed = str(actual).strip() == str(expectation.expected).strip()
            result.add(f"readback:{expectation.label}", passed,
                       f"expected {expectation.expected!r}, read {actual!r}")
            if not passed:
                result.ok = False
        except Exception as exc:  # noqa: BLE001
            result.add(f"readback:{expectation.label}", False, repr(exc))
            result.ok = False

    # Global byte-preservation invariant for all non-edited leaves.
    source_map = leaf_raw_map(source)
    product_map = leaf_raw_map(product)
    edited_paths = {edit.path for edit in plan.legacy_edits}

    missing = sorted(set(source_map) - set(product_map))
    result.add("no_source_elements_dropped", not missing,
               f"{len(missing)} missing paths" if missing else "all source paths present")
    if missing:
        result.ok = False

    mismatched: list[str] = []
    compared = 0
    for path, raw_source in source_map.items():
        if path in edited_paths:
            continue
        raw_product = product_map.get(path)
        compared += 1
        if raw_product != raw_source:
            mismatched.append(
                ".".join(
                    tag_hex(s[0] if isinstance(s, tuple) else s) for s in path
                )
            )
    result.add(
        "untouched_leaf_bytes_identical",
        not mismatched,
        f"compared {compared} leaves; mismatches={mismatched[:8]}",
    )
    if mismatched:
        result.ok = False

    # Creator declarations that the old console relies on must survive.
    source_creators = {c.creator for c in source.creators}
    product_creators = {c.creator for c in product.creators}
    lost = sorted(source_creators - product_creators)
    result.add(
        "creator_declarations_preserved",
        not lost,
        f"source creators={sorted(source_creators)}; lost={lost}",
    )
    if lost:
        result.ok = False

    return result


def verify_new_product(
    *,
    record_id: str,
    product_path: str | Path,
    config: ScenarioConfig,
    plan: RecordPlan,
    sha256: str = "",
) -> ProductVerification:
    import pydicom

    from . import standard as std

    product_path = Path(product_path)
    result = ProductVerification(
        channel="new", record_id=record_id, path=str(product_path),
        sha256=sha256, ok=True,
    )
    try:
        ds = pydicom.dcmread(str(product_path))
        result.add("new_file_readable", True)
        ts = str(ds.file_meta.TransferSyntaxUID)
        result.add("new_explicit_vr_le", ts == "1.2.840.10008.1.2.1", ts)
        expected_status = std.status_cs(plan.status)
        status = str(ds[std.T_MIGRATION_STATUS].value)
        result.add("migration_status", status == expected_status,
                   f"expected {expected_status} ({plan.status}), read {status}")
        if status != expected_status:
            result.ok = False

        mappings = config.mappings_for_record(record_id)
        if mappings and len({m.new_value for m in mappings}) == 1:
            top_code = str(ds[std.T_OPTION_CODE].value)
            expected = mappings[0].new_value
            result.add("top_level_new_option", top_code == expected,
                       f"expected {expected}, read {top_code}")
            if top_code != expected:
                result.ok = False
            meaning = str(ds[std.T_OPTION_MEANING].value)
            expected_meaning = mappings[0].new_meaning
            result.add("option_meaning_utf8_roundtrip", meaning == expected_meaning,
                       f"meaning round-trip length {len(meaning)}")
            if meaning != expected_meaning:
                result.ok = False

        seg_sq = ds.get(std.T_SEGMENT_SEQUENCE)
        items = list(seg_sq.value) if seg_sq is not None else []
        by_id = {str(item[std.T_SEGMENT_ID].value): item for item in items}
        result.add("segment_sequence_present", len(items) == len(plan.decisions),
                   f"{len(items)} items for {len(plan.decisions)} decisions")
        if len(items) != len(plan.decisions):
            result.ok = False

        mapping_by_locator = {m.locator: m for m in mappings}
        for decision in plan.decisions:
            segment = decision.segment
            item = by_id.get(segment.segment_id)
            label = f"segment:{segment.segment_id}"
            if item is None:
                result.add(label, False, "missing segment item")
                result.ok = False
                continue
            mapping = mapping_by_locator.get(segment.locator)
            if mapping is not None:
                code = str(item[std.T_SEGMENT_OPTION_CODE].value)
                creator = str(item[std.T_SOURCE_CREATOR].value)
                result.add(f"{label}:new_value", code == mapping.new_value,
                           f"{code} == {mapping.new_value}")
                result.add(f"{label}:real_creator", creator == mapping.real_creator,
                           f"{creator} == {mapping.real_creator}")
                if code != mapping.new_value or creator != mapping.real_creator:
                    result.ok = False
            control = str(item[std.T_CONTROL_VALUE].value)
            result.add(f"{label}:own_control", control == decision.control_read,
                       f"control {control!r}")
            if control != decision.control_read:
                result.ok = False
            approved_value = item[std.T_APPROVED_CODES].value
            if isinstance(approved_value, (int, float)):
                approved = [int(approved_value)]
            else:
                approved = [int(v) for v in approved_value]
            result.add(
                f"{label}:approval",
                sorted(approved) == sorted(decision.approved),
                f"read {approved}, expected {sorted(decision.approved)}",
            )
            if sorted(approved) != sorted(decision.approved):
                result.ok = False
            if plan.reconciliation is not None and segment.segment_id in plan.reconciliation.member_segment_ids:
                reconciled = int(item[std.T_RECONCILED_CODE].value)
                result.add(
                    f"{label}:reconciled_common_code",
                    reconciled == plan.reconciliation.code,
                    f"read {reconciled}, expected {plan.reconciliation.code}",
                )
                if reconciled != plan.reconciliation.code:
                    result.ok = False
    except Exception as exc:  # noqa: BLE001
        result.add("new_product_verification_error", False, repr(exc))
        result.ok = False

    return result
