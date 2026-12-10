"""Acceptance tests for GSB-1109-PERSONAL-63021.

These tests are the executable form of the task narrative: private-option
migration from old DICOM private items to the GSB new standard, dual-terminal
readback, per-segment approval intersection, associated-batch delivery gating,
firmware authorization collision handling, byte-preserving export, and
interruption-safe archive receipts.

All data is fictional and pixel-free; every DICOM sample is generated inside
``tmp_path`` (the module-scoped demo builds one shared world).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import pydicom
from pydicom.dataelem import DataElement
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ImplicitVRLittleEndian

from gsb_dicom_migration.archive import (
    ArchiveCoordinator,
    MigrationInterrupted,
)
from gsb_dicom_migration.catalog import (
    build_vr_hints,
    load_config,
    load_old_profile,
)
from gsb_dicom_migration.cli import main as cli_main
from gsb_dicom_migration.rules import (
    RuleError,
    evaluate_delivery_gate,
    reconcile_physical_object,
)
from gsb_dicom_migration.scenario import (
    BATCH_ID,
    build_config,
    build_expectations,
    build_export_uids,
    build_old_profile,
    build_world,
    run_demo,
)
from gsb_dicom_migration.source import SourceDocument
from gsb_dicom_migration.stream import (
    Leaf,
    discover_creators,
    parse_dataset,
    serialize_file,
    set_leaf_value,
    split_file,
)
from gsb_dicom_migration.tags import path, tag

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


# --------------------------------------------------------------------------
# Shared world
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def demo_result(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = tmp_path_factory.mktemp("gsb63021_demo") / "artifact"
    result = run_demo(root, simulate_interruption=True)
    return result


@pytest.fixture(scope="module")
def root(demo_result: dict) -> Path:
    return Path(demo_result["root"])


@pytest.fixture(scope="module")
def config(root: Path):
    return load_config(root / "config" / "device_sheet.json")


@pytest.fixture(scope="module")
def hints(config, root: Path) -> dict[int, str]:
    profile = load_old_profile(root / "config" / "old_station_profile.json")
    return build_vr_hints(config, profile)


def _doc(root: Path, name: str, hints: dict[int, str]) -> SourceDocument:
    return SourceDocument.load(root / "corpus" / name, vr_hints=hints)


def _legacy(root: Path, rid: str, hints: dict[int, str]) -> SourceDocument:
    return SourceDocument.load(root / "exports" / "legacy" / f"{rid}.legacy.dcm", hints)


def _standalone(root: Path, rid: str, hints: dict[int, str]) -> SourceDocument:
    return SourceDocument.load(
        root / "exports" / "standalone" / f"{rid}.segment.legacy.dcm", hints
    )


def _new_ds(root: Path, rid: str) -> pydicom.Dataset:
    return pydicom.dcmread(root / "exports" / "new" / f"{rid}.new.dcm")


# --------------------------------------------------------------------------
# 1. Corpus shape: implicit VR, fictional, pixel-free
# --------------------------------------------------------------------------


def test_corpus_has_eleven_pixel_free_implicit_samples(root: Path) -> None:
    corpus = sorted((root / "corpus").glob("*.dcm"))
    assert len(corpus) == 11
    for path in corpus:
        data = path.read_bytes()
        assert data[128:132] == b"DICM"
        ds = pydicom.dcmread(str(path))
        assert str(ds.file_meta.TransferSyntaxUID) == ImplicitVRLittleEndian
        assert not hasattr(ds, "PixelData")
        assert tag(0x7FE0, 0x0010) not in ds
        # Every sample is fictional device data with no image pixel module.
        assert ds.Modality == "OT"


def test_config_json_roundtrip(root: Path) -> None:
    config = build_config()
    restored = load_config(root / "config" / "device_sheet.json")
    assert restored.batch_id == BATCH_ID
    assert len(restored.mappings) == len(config.mappings) == 7
    assert len(restored.segments) == 7
    assert len(restored.records) == 11
    assert restored.directive is not None
    # JSON bundle is directly inspectable by an external grader/operator.
    sheet = json.loads((root / "config" / "device_sheet.json").read_text("utf-8"))
    assert sheet["directive"]["wiring_tag"] == "0033,1010"


# --------------------------------------------------------------------------
# 2. Byte stream engine unit behaviour
# --------------------------------------------------------------------------


def _make_implicit_file(tmp_path: Path) -> Path:
    ds = Dataset()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.7"
    meta.MediaStorageSOPInstanceUID = "1.3.6.1.4.1.63021.test.1"
    meta.TransferSyntaxUID = ImplicitVRLittleEndian
    ds.file_meta = meta
    ds.add(DataElement(tag(0x0021, 0x0010), "LO", "UNIT-CREATOR"))
    item = Dataset()
    item.add(DataElement(tag(0x0021, 0x1001), "US", 4))
    item.add(DataElement(tag(0x0021, 0x1002), "SH", "LABEL"))
    ds.add(DataElement(tag(0x0021, 0x1000), "SQ", [item]))
    ds.add(DataElement(tag(0x0021, 0x10F0), "OB", b"UNKNOWN-\x00\xFF"))
    unit_path = tmp_path / "unit.dcm"
    ds.save_as(str(unit_path), enforce_file_format=True)
    return unit_path


def test_stream_parses_wire_tags_in_packed_convention(tmp_path: Path) -> None:
    unit_path = _make_implicit_file(tmp_path)
    data = unit_path.read_bytes()
    start, meta_bytes, ts = split_file(data)
    assert ts == ImplicitVRLittleEndian
    assert start > 132
    nodes = parse_dataset(data[start:], implicit=True)
    tags = {n.tag for n in nodes}
    assert tag(0x0021, 0x0010) in tags
    assert tag(0x0021, 0x1000) in tags
    assert tag(0x0021, 0x10F0) in tags


def test_stream_edit_preserves_untouched_raw_bytes(tmp_path: Path) -> None:
    unit_path = _make_implicit_file(tmp_path)
    doc = SourceDocument.load(unit_path)
    locator = path((tag(0x0021, 0x1000), 0), tag(0x0021, 0x1001))
    assert doc.read(locator, "US") == 4

    source_unknown_raw = doc.raw_element((tag(0x0021, 0x10F0),))
    set_leaf_value(doc.nodes, locator, "US", 7)
    rebuilt = serialize_file(doc.meta_bytes, doc.nodes, implicit=True)
    out = tmp_path / "unit.out.dcm"
    out.write_bytes(rebuilt)

    reread = SourceDocument.load(out)
    assert reread.read(locator, "US") == 7
    assert reread.raw_element((tag(0x0021, 0x10F0),)) == source_unknown_raw
    # The rebuilt file is a valid DICOM object for pydicom too.
    pydicom.dcmread(str(out))


def test_creator_discovery_odd_groups_and_nested_items(root: Path, hints) -> None:
    metrics = _doc(root, "metrics_dual_versions.dcm", hints)
    creators = {(c.group, c.slot, c.creator) for c in metrics.creators}
    assert (0x0011, 0x10, "METRIC-A") in creators
    assert (0x0011, 0x11, "METRIC-B") in creators
    assert (0x0013, 0x10, "LEGACY-VND") in creators
    nested = [c for c in metrics.creators if len(c.path) >= 2 and isinstance(c.path[0], tuple)]
    nested_creators = {c.creator for c in nested}
    assert {"METRIC-A", "METRIC-C"} <= nested_creators
    # Standard even-group date/name tags must not be mistaken for creators.
    assert not any(c.group == 0x0008 for c in metrics.creators)
    assert not any(c.group == 0x0010 for c in metrics.creators)


# --------------------------------------------------------------------------
# 3. Source-grounded disambiguation of implicit private sub-items
# --------------------------------------------------------------------------


def test_implicit_private_leaf_is_raw_un_to_pydicom_but_catalog_decodes(root: Path, hints) -> None:
    raw_ds = pydicom.dcmread(str(root / "corpus" / "jia_device_doublewrite.dcm"))
    # A top-level unknown private component is exposed as UN raw bytes because
    # the implicit header carries no VR and no private dictionary is loaded.
    unknown = raw_ds[tag(0x0021, 0x10F0)]
    assert unknown.VR == "UN"
    # pydicom even-pads the odd-length OB value on write.
    assert unknown.value.startswith(b"JIA-UNKNOWN-COMPONENT-RAW-\x00\xff\xfe")
    assert len(unknown.value) % 2 == 0
    # The nested option code lives inside a private SQ that pydicom also
    # treats as opaque UN; the toolkit decodes it via source declaration+sheet.
    doc = _doc(root, "jia_device_doublewrite.dcm", hints)
    assert doc.read(path((0x00211000, 0), 0x00211001), "US") == 4
    assert doc.creator_at(0x0021, 0x10).creator == "JIA-DEVICE"


# --------------------------------------------------------------------------
# 4. 甲: duplicate physical object -> common approval {4}
# --------------------------------------------------------------------------


def test_jia_full_reopen_only_delivers_common_code_4(root: Path, config, hints) -> None:
    legacy = _legacy(root, "jia-doublewrite", hints)
    device_code = legacy.read(path((0x00211000, 0), 0x00211001), "US")
    accessory_code = legacy.read(path((0x00211010, 0), 0x00211011), "US")
    assert device_code == 4
    assert accessory_code == 4  # was 7 in the source; reconciliation forces 4

    report = json.loads((root / "archive" / "run_report.json").read_text("utf-8"))
    jia = next(r for r in report["records"] if r["record_id"] == "jia-doublewrite")
    assert jia["reconciliation"]["common_codes"] == [4]
    assert jia["reconciliation"]["code"] == 4
    by_segment = {d["segment_id"]: d for d in jia["decisions"]}
    assert by_segment["jia-device"]["approved"] == [4]
    assert by_segment["jia-accessory"]["approved"] == [4, 7]
    assert by_segment["jia-device"]["creator_matches_source"] is True
    # The new export carries the same canonical value in both segments and the
    # reconciled code provenance on each item.
    new_ds = _new_ds(root, "jia-doublewrite")
    assert str(new_ds[0x00480010].value) == "GSB_HIGH_PERF"
    items = list(new_ds[0x00480020].value)
    assert len(items) == 2
    for item in items:
        assert str(item[0x00480022].value) == "GSB_HIGH_PERF"
        assert int(item[0x0048002B].value) == 4


def test_reconcile_intersection_pure_rule() -> None:
    config = build_config()
    segments = {s.segment_id: s for s in config.segments}

    class _Decision:
        def __init__(self, segment_id, approved, preferred=None):
            self.segment_id = segment_id
            self.segment = segments[segment_id]
            self.approved = frozenset(approved)

    decisions = [
        _Decision("jia-device", {4}),
        _Decision("jia-accessory", {4, 7}),
    ]
    result = reconcile_physical_object("PHYS-JIA-OPT-1", decisions)  # type: ignore[arg-type]
    assert result.common_codes == frozenset({4})
    assert result.code == 4
    disjoint = [_Decision("batchb-seg4", {4}), _Decision("batchb-seg7", {7})]
    with pytest.raises(Exception):
        reconcile_physical_object("NO-COMMON", disjoint)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 5. 乙: identical new value but own control value decides
# --------------------------------------------------------------------------


def test_yi_resolved_from_own_control(root: Path, hints) -> None:
    legacy = _legacy(root, "yi-own-control", hints)
    assert legacy.read(path((0x00211100, 0), 0x00211101), "US") == 7
    assert legacy.read(path((0x00211100, 0), 0x00211103), "SH") == "YI-CTRL-FW-4"

    new_ds = _new_ds(root, "yi-own-control")
    assert str(new_ds[0x00480010].value) == "GSB_HIGH_PERF"  # same display as 甲
    item = list(new_ds[0x00480020].value)[0]
    assert str(item[0x00480025].value) == "YI-DEVICE"
    approved = item[0x0048002A].value
    approved = [approved] if isinstance(approved, int) else list(approved)
    assert [int(v) for v in approved] == [7]
    assert str(item[0x00480028].value) == "YI-CTRL-FW-4"

    report = json.loads((root / "archive" / "run_report.json").read_text("utf-8"))
    yi = next(r for r in report["records"] if r["record_id"] == "yi-own-control")
    decision = yi["decisions"][0]
    assert decision["control_read"] == "YI-CTRL-FW-4"
    assert decision["chosen_code"] == 7
    assert "own control" in decision["basis"]


# --------------------------------------------------------------------------
# 6. Second batch: standalone old archives vs joint delivery prohibition
# --------------------------------------------------------------------------


def test_associated_batch_standalone_ok_but_joint_delivery_blocked(root: Path, config, hints) -> None:
    seg4 = _standalone(root, "batchb-seg4", hints)
    seg7 = _standalone(root, "batchb-seg7", hints)
    assert seg4.read(path((0x00231000, 0), 0x00231001), "US") == 4
    assert seg7.read(path((0x00231100, 0), 0x00231101), "US") == 7

    report = json.loads((root / "archive" / "run_report.json").read_text("utf-8"))
    gates = {g["delivery_id"]: g for g in report["gates"]}
    assert "D-ASSOC" in gates
    assoc = gates["D-ASSOC"]
    assert assoc["publishable_joint"] is False
    assert assoc["common_codes"] == []
    assert assoc["standalone_allowed"] is True
    assert "cannot publish both" in assoc["reason"]

    receipt = json.loads((root / "archive" / "receipt.json").read_text("utf-8"))
    blocked = {b["delivery_id"]: b for b in receipt["blocked_deliveries"]}
    assert "D-ASSOC" in blocked
    assert len(blocked["D-ASSOC"]["standalone_archives"]) == 2
    # No joint delivery package was ever published.
    delivery_files = list((root / "exports" / "deliveries").rglob("*"))
    assert all(p.is_dir() for p in delivery_files) or delivery_files == []

    # New terminal can still read explicit per-source provenance + unfinished state.
    for rid, code in (("batchb-seg4", "GSB_OPT_MODE_A"), ("batchb-seg7", "GSB_OPT_MODE_B")):
        ds = _new_ds(root, rid)
        assert str(ds[0x00480012].value) == "BLOCKED_CONFLICT"
        assert str(ds[0x00480010].value) == code
        item = list(ds[0x00480020].value)[0]
        assert str(item[0x00480029].value) == "D-ASSOC"


def test_delivery_gate_pure_rule() -> None:
    config = build_config()
    segments = [s for s in config.segments if s.delivery_id == "D-ASSOC"]

    class _D:
        def __init__(self, segment):
            self.segment_id = segment.segment_id
            self.segment = segment
            self.approved = frozenset(segment.approved_codes)

    result = evaluate_delivery_gate(
        "D-ASSOC", "associated_exclusive", [_D(s) for s in segments]  # type: ignore[arg-type]
    )
    assert result.publishable_joint is False


# --------------------------------------------------------------------------
# 7. Firmware authorization collision + designated wiring + third-party bytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("rid,source_file,creator,code,slot,block", [
    ("auth-jia", "auth_case_model100_jia.dcm", "JIA-DEVICE", 4, 0x10, 0x1000),
    ("auth-yi", "auth_case_model100_yi.dcm", "YI-DEVICE", 7, 0x11, 0x1100),
])
def test_auth_cases_process_two_same_model_diff_creators(
    root: Path, hints, rid: str, source_file: str, creator: str,
    code: int, slot: int, block: int,
) -> None:
    source = _doc(root, source_file, hints)
    legacy = _legacy(root, rid, hints)
    assert source.creator_at(0x0021, slot).creator == creator
    assert legacy.read(path((tag(0x0021, block), 0), tag(0x0021, block + 0x0001)), "US") == code

    # The collision position keeps the OLD authorization creator and bytes.
    assert legacy.read(path(0x00310020), "LO") == "GSB-AUTH-V1"
    assert legacy.read(path(0x00312010), "SH") == "AUTH-V1-2025"
    assert legacy.read(path(0x00351010), "SH") == "AUTH-V2-2026"

    # Wiring appears ONLY at the sign-off-designated tag.
    assert legacy.read(path(0x00331010), "SH") == "GSB-WIRE-OK"

    # Third-party content at both positions is byte-identical to the original.
    assert legacy.raw_element((0x00312077,)) == source.raw_element((0x00312077,))
    assert legacy.raw_element((0x00331002,)) == source.raw_element((0x00331002,))
    assert legacy.read(path(0x00331001), "SH") == "TP-HOST-KEEP"
    assert legacy.raw_element((0x00331001,)) == source.raw_element((0x00331001,))

    # The colliding slot is never relabelled with the new-library creator.
    assert "NEWLIB-DEV" not in legacy.creator_strings()

    new_ds = _new_ds(root, rid)
    assert str(new_ds[0x00480012].value) == "MIGRATED"
    item = list(new_ds[0x00480020].value)[0]
    assert str(item[0x00480025].value) == creator


def test_collision_is_identified_against_new_library(root: Path, config, hints) -> None:
    reference = _doc(root, "new_library_position.dcm", hints)
    assert reference.read(path(0x00310020), "LO") == "NEWLIB-DEV"
    assert reference.read(path(0x00312001), "LO") == "UNRELATED-DEVICE-CLASS-7"
    directive = config.directive
    assert directive is not None
    assert directive.colliding_key == (0x0031, 0x20)
    assert directive.designated_key == (0x0033, 0x10)
    assert directive.wiring_tag == 0x00331010


# --------------------------------------------------------------------------
# 8. Independent metric versions + other vendor + standard attributes
# --------------------------------------------------------------------------


def test_two_metric_sequences_versions_read_back_independently(root: Path, hints) -> None:
    metrics = _legacy(root, "metrics-dual", hints)
    assert metrics.read(path((0x00111000, 0), 0x00111001), "US") == 1
    assert metrics.read(path((0x00111100, 0), 0x00111101), "US") == 2
    # Nested sub-sequence items keep their own creators' versions.
    assert metrics.read(path((0x00111200, 0), 0x00111001), "US") == 11
    assert metrics.read(path((0x00111200, 1), 0x00111001), "US") == 22

    other = metrics.read(path(0x00131001), "SH")
    assert other == "CAL-2026-KEEP"
    # pydicom can also see the other-vendor bytes as UN raw.
    ds = pydicom.dcmread(str(root / "exports" / "legacy" / "metrics-dual.legacy.dcm"))
    assert b"CAL-2026-KEEP" in ds[tag(0x0013, 0x1001)].value
    assert str(ds.StudyDescription) == "GSB63021 metrics dual versions"
    assert str(ds.Manufacturer) == "GSB METRICS"


# --------------------------------------------------------------------------
# 9. Global byte preservation across every legacy product
# --------------------------------------------------------------------------


def test_every_legacy_product_preserves_all_untouched_leaf_bytes(root: Path, hints) -> None:
    report = json.loads((root / "archive" / "verification_report.json").read_text("utf-8"))
    for channel in ("legacy", "standalone"):
        for item in report[channel]:
            assert item["ok"] is True, item["record_id"]
            by_name = {c["name"]: c for c in item["checks"]}
            assert by_name["untouched_leaf_bytes_identical"]["passed"]
            assert by_name["no_source_elements_dropped"]["passed"]
            assert by_name["creator_declarations_preserved"]["passed"]


# --------------------------------------------------------------------------
# 10. Archive scope: insufficient license queryable; unrelated untouched
# --------------------------------------------------------------------------


def test_insufficient_license_record_stays_queryable_with_original(root: Path) -> None:
    coordinator = ArchiveCoordinator(
        root, load_config(root / "config" / "device_sheet.json"),
        build_vr_hints(load_config(root / "config" / "device_sheet.json"),
                       load_old_profile(root / "config" / "old_station_profile.json")),
        build_expectations(), build_export_uids(build_config()),
    )
    entry = coordinator.query_record("license-blocked")
    assert entry["role"] == "insufficient_license"
    assert entry["license_sufficient"] is False
    original = root / entry["original_path"]
    assert original.exists()
    import hashlib

    assert hashlib.sha256(original.read_bytes()).hexdigest() == entry["source_sha256"]
    assert not (root / "exports" / "new" / "license-blocked.new.dcm").exists()
    assert not (root / "exports" / "legacy" / "license-blocked.legacy.dcm").exists()
    receipt = json.loads((root / "archive" / "receipt.json").read_text("utf-8"))
    assert [r["record_id"] for r in receipt["insufficient_license_records"]] == ["license-blocked"]


def test_unrelated_records_are_never_rewritten(root: Path) -> None:
    for rid, name in (("unrelated-01", "unrelated_device_01.dcm"),
                       ("unrelated-02", "unrelated_device_02.dcm")):
        original = root / "corpus" / name
        before = original.read_bytes()
        # Re-run verification/planning against the world; corpus must be untouched.
        coordinator = ArchiveCoordinator(
            root, load_config(root / "config" / "device_sheet.json"),
            build_vr_hints(load_config(root / "config" / "device_sheet.json")),
        )
        coordinator.verify_all_artifacts()
        assert original.read_bytes() == before
        assert not (root / "exports" / "new" / f"{rid}.new.dcm").exists()
    receipt = json.loads((root / "archive" / "receipt.json").read_text("utf-8"))
    assert {r["record_id"] for r in receipt["untouched_records"]} == {
        "unrelated-01", "unrelated-02",
    }


# --------------------------------------------------------------------------
# 11. Receipt gate and interruption / resume semantics
# --------------------------------------------------------------------------


def test_receipt_requires_both_export_sets(tmp_path: Path) -> None:
    root = tmp_path / "gate"
    config = build_world(root, clean=True)
    coordinator = ArchiveCoordinator(root, config, build_vr_hints(config, build_old_profile()))
    with pytest.raises(RuntimeError, match="both export sets"):
        coordinator.issue_receipt()
    assert not (root / "archive" / "receipt.json").exists()


def test_interruption_then_resume_produces_exactly_one_receipt(tmp_path: Path) -> None:
    root = tmp_path / "recover"
    config = build_world(root, clean=True)
    hints = build_vr_hints(config, build_old_profile())
    expectations = build_expectations()
    uids = build_export_uids(config)

    first = ArchiveCoordinator(root, config, hints, expectations, uids)
    with pytest.raises(MigrationInterrupted):
        first.run(fault_after="new")
    assert not (root / "archive" / "receipt.json").exists()
    state = json.loads((root / "archive" / "state.json").read_text("utf-8"))
    assert state["phase"] == "INTERRUPTED"
    assert any(k.startswith("new:") for k in state["products"])
    assert not list((root / "exports" / "legacy").glob("*.dcm"))

    resumed = ArchiveCoordinator(root, config, hints, expectations, uids)
    receipt = resumed.resume()
    assert receipt["status"] == "SUCCESS"
    assert receipt["export_sets"]["new_standard"]["count"] == 5
    assert receipt["export_sets"]["legacy_terminal"]["count"] == 5
    receipt_files = list((root / "archive").glob("receipt*.json"))
    assert len(receipt_files) == 1
    # Resuming again is idempotent and returns the same receipt.
    again = ArchiveCoordinator(root, config, hints, expectations, uids).resume()
    assert again["receipt_id"] == receipt["receipt_id"]
    verification = resumed.verify_all_artifacts()
    assert all(item["ok"] for group in verification.values() for item in group)


def test_demo_receipt_is_single_and_complete(demo_result: dict, root: Path) -> None:
    assert demo_result["summary"]["all_verifications_ok"] is True
    receipt = json.loads((root / "archive" / "receipt.json").read_text("utf-8"))
    assert receipt["single_receipt"] is True
    assert receipt["receipt_id"].startswith("RCP-")
    assert len(receipt["export_sets"]["new_standard"]["products"]) == 5
    assert len(receipt["export_sets"]["legacy_terminal"]["products"]) == 5
    for product in receipt["export_sets"]["new_standard"]["products"] + \
                  receipt["export_sets"]["legacy_terminal"]["products"]:
        artifact = root / product["path"]
        assert artifact.exists()
        import hashlib

        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == product["sha256"]


# --------------------------------------------------------------------------
# 12. CLI end-to-end
# --------------------------------------------------------------------------


def test_cli_demo_and_query(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "cli_world"
    exit_code = cli_main(["demo", "--root", str(root)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "Receipt issued: RCP-" in out
    assert (root / "archive" / "receipt.json").exists()

    exit_code = cli_main(["verify", "--root", str(root)])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "All products verified." in captured.out

    exit_code = cli_main(["query", "--root", str(root), "license-blocked"])
    assert exit_code == 0
    queried = json.loads(capsys.readouterr().out)
    assert queried["record_id"] == "license-blocked"
    assert queried["role"] == "insufficient_license"
