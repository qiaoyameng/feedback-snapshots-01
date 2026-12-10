"""Tests for the versioned DICOM device archive errata engine.

The scenarios mirror the task statement: a first report with two device
sequence items, a partial erratum targeting only the second item with an
explicit clear receipt, a late stale erratum carrying already-confirmed
old values, checkpoint replay and published-version reopening.
"""

from __future__ import annotations

import json

import pytest

import pydicom
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.device_archive import (
    DEFAULT_DEVICE_ID_TAG,
    DEFAULT_SEQUENCE_TAG,
    ArchiveState,
    DeliveryStatus as S,
    DeviceArchive,
    Erratum,
    UnknownDeviceError,
    apply_errata,
    correct_dataset,
    dataset_to_state,
    normalize_tag,
    state_to_dataset,
    tag_label,
)
from pydicom.sequence import Sequence
from pydicom.tag import Tag
from pydicom.uid import ExplicitVRLittleEndian

MANUFACTURER = normalize_tag("Manufacturer")
STATION_NAME = normalize_tag("StationName")
GANTRY_ID = normalize_tag("GantryID")
SOFTWARE_VERSIONS = normalize_tag("SoftwareVersions")
SERIAL_NUMBER = normalize_tag("DeviceSerialNumber")
DEVICE_ID = normalize_tag("DeviceID")
DEVICE_SEQUENCE = normalize_tag("DeviceSequence")

DEVICE_A = "DEV-A-001"
DEVICE_B = "DEV-B-002"

REG_FIRST = "REG-ERR-2026-001"
REG_STALE = "REG-ERR-2025-009"
REG_SUPPLEMENT = "REG-ERR-2026-002"


def baseline_doc():
    return {
        "devices": [
            {
                "device_id": DEVICE_A,
                "attributes": {
                    DEVICE_ID: DEVICE_A,
                    MANUFACTURER: "ACME Imaging",
                    GANTRY_ID: "GANTRY-A-1",
                    STATION_NAME: "STATION-A-01",
                    SERIAL_NUMBER: "SN-A-0001",
                },
            },
            {
                "device_id": DEVICE_B,
                "attributes": {
                    DEVICE_ID: DEVICE_B,
                    MANUFACTURER: "ACME Imaging",
                    GANTRY_ID: "GANTRY-B-2",
                    STATION_NAME: "STATION-B-02",
                    SOFTWARE_VERSIONS: "SW-1.0",
                    SERIAL_NUMBER: "SN-B-0002",
                },
            },
        ]
    }


def first_erratum():
    return {
        "registration_number": REG_FIRST,
        "revision": 1,
        "base_version": "1",
        "items": [
            {
                "device_id": DEVICE_B,
                "values": {
                    MANUFACTURER: "ACME Imaging GmbH",
                    SOFTWARE_VERSIONS: "SW-2.1",
                },
                "clear_tags": [STATION_NAME],
            }
        ],
    }


def late_stale_erratum():
    return {
        "registration_number": REG_STALE,
        "revision": 1,
        "base_version": "1",
        "items": [
            {
                "device_id": DEVICE_B,
                "values": {
                    MANUFACTURER: "ACME Imaging",
                    SOFTWARE_VERSIONS: "SW-1.0",
                    STATION_NAME: "STATION-B-02",
                },
            }
        ],
    }


def supplement_erratum():
    return {
        "registration_number": REG_SUPPLEMENT,
        "revision": 1,
        "base_version": "2",
        "items": [{"device_id": DEVICE_B, "values": {SERIAL_NUMBER: "SN-B-0002-R2"}}],
    }


class TestTagNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("00080070", "00080070"),
            ("0008,0070", "00080070"),
            ("(0008,0070)", "00080070"),
            ("0x00080070", "00080070"),
            (0x00080070, "00080070"),
            ((0x0008, 0x0070), "00080070"),
            ("Manufacturer", "00080070"),
            (Tag(0x0018, 0x1003), "00181003"),
        ],
    )
    def test_forms(self, raw, expected):
        assert normalize_tag(raw) == expected

    def test_keyword_label(self):
        assert "Manufacturer" in tag_label(MANUFACTURER)

    def test_unknown_keyword_raises(self):
        with pytest.raises(ValueError):
            normalize_tag("NotARealDicomKeyword")


class TestPartialMergeAndClear:
    def test_absent_tags_keep_original_values(self):
        archive = DeviceArchive(baseline=baseline_doc())
        receipt = archive.receive(first_erratum())

        assert receipt.status == S.APPLIED
        device_b = archive.get_device(DEVICE_B)
        assert device_b.attributes[SOFTWARE_VERSIONS] == "SW-2.1"
        assert device_b.attributes[MANUFACTURER] == "ACME Imaging GmbH"
        assert STATION_NAME not in device_b.attributes
        assert device_b.attributes[SERIAL_NUMBER] == "SN-B-0002"
        assert device_b.attributes[GANTRY_ID] == "GANTRY-B-2"

    def test_clear_is_recorded_with_provenance(self):
        archive = DeviceArchive(baseline=baseline_doc())
        archive.receive(first_erratum())
        source = archive.source_of(DEVICE_B, STATION_NAME)
        assert source is not None
        assert source.action == "clear"
        assert source.source == REG_FIRST

    def test_supplement_later_fills_missing_setting(self):
        archive = DeviceArchive(baseline=baseline_doc())
        archive.receive(first_erratum())
        archive.receive(supplement_erratum())
        assert archive.get_attribute(DEVICE_B, SERIAL_NUMBER) == "SN-B-0002-R2"
        assert archive.source_of(DEVICE_B, SERIAL_NUMBER).source == REG_SUPPLEMENT

    def test_clear_wins_over_body_value(self):
        archive = DeviceArchive(
            baseline={
                "devices": [
                    {
                        "device_id": "D1",
                        "attributes": {DEVICE_ID: "D1", STATION_NAME: "OLD"},
                    }
                ]
            }
        )
        doc = {
            "registration_number": "REG-OVERLAP",
            "base_version": "1",
            "items": [
                {
                    "device_id": "D1",
                    "values": {STATION_NAME: "NEW"},
                    "clear_tags": [STATION_NAME],
                }
            ],
        }
        receipt = archive.receive(doc)
        assert receipt.status == S.APPLIED
        assert STATION_NAME not in archive.get_device("D1").attributes
        assert archive.source_of("D1", STATION_NAME).action == "clear"

    def test_plain_merge_function(self):
        from pydicom.device_archive import ItemCorrection, merge_item_attributes

        item = ItemCorrection(
            device_id="D1",
            values={MANUFACTURER: "NEW"},
            clear_tags=[STATION_NAME],
        )
        merged, changes, skipped = merge_item_attributes(
            {MANUFACTURER: "OLD", STATION_NAME: "ST"}, item
        )
        assert merged == {MANUFACTURER: "NEW"}
        assert {change.tag for change in changes} == {MANUFACTURER, STATION_NAME}
        assert skipped == []


class TestSequenceItemIdentity:
    def test_first_item_keeps_same_named_configuration(self):
        archive = DeviceArchive(baseline=baseline_doc())
        archive.receive(first_erratum())

        device_a = archive.get_device(DEVICE_A)
        assert device_a.attributes[MANUFACTURER] == "ACME Imaging"
        assert device_a.attributes[GANTRY_ID] == "GANTRY-A-1"
        assert device_a.attributes[STATION_NAME] == "STATION-A-01"
        assert device_a.attributes[SERIAL_NUMBER] == "SN-A-0001"

        device_b = archive.get_device(DEVICE_B)
        assert device_b.attributes[MANUFACTURER] == "ACME Imaging GmbH"
        assert device_b.attributes[GANTRY_ID] == "GANTRY-B-2"
        assert STATION_NAME not in device_b.attributes

    def test_document_only_contains_second_item(self):
        archive = DeviceArchive(baseline=baseline_doc())
        receipt = archive.receive(first_erratum())
        assert [item.device_id for item in receipt.items] == [DEVICE_B]
        assert set(archive.latest_state().order) == {DEVICE_A, DEVICE_B}
        assert archive.latest_state().order == [DEVICE_A, DEVICE_B]


class TestDeviceExistence:
    def test_unknown_device_is_rejected(self):
        archive = DeviceArchive(baseline=baseline_doc())
        receipt = archive.receive(
            {
                "registration_number": "REG-GHOST",
                "base_version": "1",
                "items": [{"device_id": "DEV-GHOST", "values": {MANUFACTURER: "X"}}],
            }
        )
        assert receipt.status == S.REJECTED_UNKNOWN_DEVICE
        assert receipt.issues[0].code == "unknown_device"
        assert archive.find_rejection("REG-GHOST").kind == "unknown_device"
        assert archive.get_attribute(DEVICE_A, MANUFACTURER) == "ACME Imaging"
        assert archive.get_attribute(DEVICE_B, MANUFACTURER) == "ACME Imaging"

    def test_strict_mode_raises_and_keeps_state(self):
        archive = DeviceArchive(baseline=baseline_doc(), strict=True)
        before = archive.latest_state().to_dict()
        with pytest.raises(UnknownDeviceError) as excinfo:
            archive.receive(
                {
                    "registration_number": "REG-GHOST-STRICT",
                    "base_version": "1",
                    "items": [
                        {"device_id": "DEV-GHOST", "values": {MANUFACTURER: "X"}}
                    ],
                }
            )
        assert excinfo.value.receipt.status == S.REJECTED_UNKNOWN_DEVICE
        assert archive.latest_state().to_dict() == before

    def test_partial_document_applies_existing_item(self):
        archive = DeviceArchive(baseline=baseline_doc())
        receipt = archive.receive(
            {
                "registration_number": "REG-MIX",
                "base_version": "1",
                "items": [
                    {"device_id": DEVICE_A, "values": {MANUFACTURER: "ACME A2"}},
                    {"device_id": "DEV-GHOST", "values": {MANUFACTURER: "G"}},
                ],
            }
        )
        assert receipt.status == S.APPLIED_WITH_ISSUES
        assert archive.get_attribute(DEVICE_A, MANUFACTURER) == "ACME A2"
        assert archive.get_attribute(DEVICE_B, MANUFACTURER) == "ACME Imaging"
        assert any(issue.code == "unknown_device" for issue in receipt.issues)


class TestStaleErrata:
    def test_late_old_erratum_is_rejected_and_links_to_confirming_doc(self):
        archive = DeviceArchive(baseline=baseline_doc())
        first = archive.receive(first_erratum())
        stale = archive.receive(late_stale_erratum())

        assert first.status == S.APPLIED
        assert stale.status == S.REJECTED_STALE
        assert stale.superseded_by == [REG_FIRST]

        rejection = archive.find_rejection(REG_STALE)
        assert rejection is not None
        assert rejection.kind == "stale_value"
        assert rejection.rejected_by == [REG_FIRST]
        stale_tags = {item["tag"] for item in rejection.detail["stale_tags"]}
        assert stale_tags == {MANUFACTURER, SOFTWARE_VERSIONS, STATION_NAME}

        device_b = archive.get_device(DEVICE_B)
        assert device_b.attributes[MANUFACTURER] == "ACME Imaging GmbH"
        assert device_b.attributes[SOFTWARE_VERSIONS] == "SW-2.1"
        assert STATION_NAME not in device_b.attributes

        trace = archive.receipt_for(REG_STALE)
        assert trace is not None and trace.status == S.REJECTED_STALE
        assert archive.source_of(DEVICE_B, SOFTWARE_VERSIONS).source == REG_FIRST

    def test_stale_detection_does_not_block_fresh_correction(self):
        archive = DeviceArchive(baseline=baseline_doc())
        fresh = archive.receive(
            {
                "registration_number": "REG-FRESH",
                "base_version": "1",
                "items": [
                    {
                        "device_id": DEVICE_B,
                        "values": {GANTRY_ID: "GANTRY-B-9"},
                    }
                ],
            }
        )
        assert fresh.status == S.APPLIED
        assert archive.get_attribute(DEVICE_B, GANTRY_ID) == "GANTRY-B-9"


class TestIdempotencyAndReplay:
    def test_redelivery_is_duplicate_and_does_not_change_state(self):
        archive = DeviceArchive(baseline=baseline_doc())
        first = archive.receive(first_erratum())
        again = archive.receive(first_erratum())

        assert first.status == S.APPLIED
        assert again.status == S.DUPLICATE
        assert again.duplicate_of == first.sequence
        assert len(archive.versions) == 2
        assert archive.get_attribute(DEVICE_B, SOFTWARE_VERSIONS) == "SW-2.1"

    def test_checkpoint_breakpoint_redelivery_matches_uninterrupted(self):
        baseline = baseline_doc()

        uninterrupted = DeviceArchive.replay(
            baseline, [first_erratum(), late_stale_erratum()]
        )

        broken = DeviceArchive(baseline=baseline)
        broken.receive(first_erratum())
        checkpoint = json.loads(json.dumps(broken.checkpoint()))
        resumed = DeviceArchive.from_checkpoint(checkpoint)

        redelivered = resumed.receive(first_erratum())
        assert redelivered.status == S.DUPLICATE
        stale_receipt = resumed.receive(late_stale_erratum())
        assert stale_receipt.status == S.REJECTED_STALE

        assert (
            resumed.latest_state().to_dict() == uninterrupted.latest_state().to_dict()
        )

        effective_statuses = [
            (receipt.registration_number, receipt.status)
            for receipt in resumed.receipts
            if receipt.status != S.DUPLICATE
        ]
        expected_statuses = [
            (receipt.registration_number, receipt.status)
            for receipt in uninterrupted.receipts
        ]
        assert effective_statuses == expected_statuses

        assert [
            (record.registration_number, record.kind, tuple(record.rejected_by))
            for record in resumed.rejections
        ] == [
            (record.registration_number, record.kind, tuple(record.rejected_by))
            for record in uninterrupted.rejections
        ]

    def test_reopen_published_versions_from_originals(self):
        archive = DeviceArchive(baseline=baseline_doc())
        archive.receive(first_erratum())
        archive.receive(late_stale_erratum())

        reopened_v1 = archive.reopen("1")
        assert (
            reopened_v1.latest_state().to_dict()
            == ArchiveState.from_dict(baseline_doc()).to_dict()
        )
        assert (
            reopened_v1.version_state("1").to_dict()
            == archive.version_state("1").to_dict()
        )

        reopened_v2 = archive.reopen("2")
        assert (
            reopened_v2.latest_state().to_dict() == archive.version_state("2").to_dict()
        )
        device_b = reopened_v2.get_device(DEVICE_B)
        assert device_b.attributes[SOFTWARE_VERSIONS] == "SW-2.1"
        assert STATION_NAME not in device_b.attributes

        with pytest.raises(KeyError):
            archive.reopen("999")

    def test_replay_classmethod_is_deterministic(self):
        docs = [first_erratum(), late_stale_erratum(), first_erratum()]
        run_a = DeviceArchive.replay(baseline_doc(), docs)
        run_b = DeviceArchive.replay(baseline_doc(), docs)
        assert run_a.latest_state().to_dict() == run_b.latest_state().to_dict()
        assert run_a.find_rejection(REG_STALE) is not None
        assert any(r.status == S.DUPLICATE for r in run_a.receipts)


class TestPendingBaseRevision:
    def test_old_revision_waiting_for_base_keeps_existing_entries_queryable(self):
        archive = DeviceArchive(baseline=baseline_doc())

        rev_new = {
            "registration_number": "DOC-X",
            "revision": 2,
            "base_version": "1",
            "items": [{"device_id": DEVICE_A, "values": {MANUFACTURER: "ACME A2"}}],
        }
        receipt_new = archive.receive(rev_new)
        assert receipt_new.status == S.APPLIED
        assert receipt_new.version_id == "2"

        old_revision = {
            "registration_number": "DOC-X",
            "revision": 1,
            "base_version": "R0",
            "items": [{"device_id": DEVICE_A, "values": {MANUFACTURER: "OLD R0"}}],
        }
        held = archive.receive(old_revision)
        assert held.status == S.PENDING_BASE
        assert len(archive.pending_documents) == 1
        assert archive.holds[0].base_version == "R0"

        held_again = archive.receive(old_revision)
        assert held_again.status == S.PENDING_BASE
        assert len(archive.pending_documents) == 1

        existing = archive.document("DOC-X", revision=2)
        assert existing.items[0].values[MANUFACTURER] == "ACME A2"
        assert (
            archive.version_state("2").devices[DEVICE_A].attributes[MANUFACTURER]
            == "ACME A2"
        )
        assert archive.document("DOC-X").revision == 2

        base_r0 = {
            "devices": [
                {
                    "device_id": DEVICE_A,
                    "attributes": {DEVICE_ID: DEVICE_A, MANUFACTURER: "OLD R0"},
                }
            ]
        }
        flushed = archive.add_base_version("R0", base_r0)
        assert len(flushed) == 1
        assert flushed[0].status == S.REJECTED_STALE
        assert archive.pending_documents == []

        assert archive.get_attribute(DEVICE_A, MANUFACTURER) == "ACME A2"
        rejection = archive.find_rejection("DOC-X", revision=1)
        assert rejection is not None
        assert rejection.kind == "stale_value"
        assert rejection.rejected_by == ["DOC-X"]

    def test_pending_document_flushed_by_later_applied_version(self):
        archive = DeviceArchive(baseline=baseline_doc())
        pending_doc = {
            "registration_number": "DOC-Y",
            "revision": 1,
            "base_version": "3",
            "items": [{"device_id": DEVICE_B, "values": {GANTRY_ID: "G-NEW"}}],
        }
        assert archive.receive(pending_doc).status == S.PENDING_BASE

        base3 = {
            "devices": [
                {
                    "device_id": DEVICE_B,
                    "attributes": {DEVICE_ID: DEVICE_B, GANTRY_ID: "G-BASE3"},
                }
            ]
        }
        archive.add_base_version("3", base3)
        assert archive.receipt_for("DOC-Y").status == S.APPLIED
        assert archive.get_attribute(DEVICE_B, GANTRY_ID) == "G-NEW"


class TestChineseKeyInput:
    def test_chinese_field_names_accepted(self):
        archive = DeviceArchive(baseline=baseline_doc())
        chinese_doc = {
            "登记号": "REG-中文-1",
            "修订号": 1,
            "基础版本": "1",
            "序列项": [
                {
                    "设备编号": DEVICE_B,
                    "正文": {SOFTWARE_VERSIONS: "SW-CN"},
                    "清除属性号": [STATION_NAME],
                }
            ],
        }
        receipt = archive.receive(chinese_doc)
        assert receipt.status == S.APPLIED
        assert receipt.registration_number == "REG-中文-1"
        device_b = archive.get_device(DEVICE_B)
        assert device_b.attributes[SOFTWARE_VERSIONS] == "SW-CN"
        assert STATION_NAME not in device_b.attributes


class TestPydicomBridge:
    def _dataset(self):
        dataset = Dataset()
        sequence = Sequence()
        for device_id, manufacturer, station in [
            (DEVICE_A, "ACME Imaging", "STATION-A-01"),
            (DEVICE_B, "ACME Imaging", "STATION-B-02"),
        ]:
            item = Dataset()
            item.add_new(Tag(0x0018, 0x1003), "LO", device_id)
            item.add_new(Tag(0x0008, 0x0070), "LO", manufacturer)
            item.add_new(Tag(0x0008, 0x1010), "SH", station)
            sequence.append(item)
        dataset.add_new(Tag(0x0050, 0x0010), "SQ", sequence)
        return dataset

    def test_dataset_round_trip(self):
        source = self._dataset()
        state = dataset_to_state(source)
        assert state.order == [DEVICE_A, DEVICE_B]
        assert state.devices[DEVICE_B].attributes[STATION_NAME] == "STATION-B-02"

        archive = DeviceArchive(baseline=source)
        archive.receive(first_erratum())
        exported = archive.to_dataset()

        sequence = exported.DeviceSequence
        assert Tag(0x0008, 0x1010) not in sequence[1]
        assert sequence[1].Manufacturer == "ACME Imaging GmbH"
        assert sequence[1].SoftwareVersions == "SW-2.1"
        assert sequence[0].Manufacturer == "ACME Imaging"
        assert sequence[0].StationName == "STATION-A-01"

        rebuilt = dataset_to_state(exported)
        assert rebuilt.to_dict() == archive.latest_state().to_dict()

    def test_correct_dataset_function(self):
        corrected = correct_dataset(self._dataset(), [first_erratum()])
        assert Tag(0x0008, 0x1010) not in corrected.DeviceSequence[1]

    def test_dicom_file_write_read_round_trip(self, tmp_path):
        dataset = self._dataset()
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.7"
        meta.MediaStorageSOPInstanceUID = "1.2.3.4.5"
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        file_dataset = FileDataset(
            str(tmp_path / "device.dcm"), {}, file_meta=meta, preamble=b"\0" * 128
        )
        file_dataset.DeviceSequence = dataset.DeviceSequence

        path = tmp_path / "device.dcm"
        pydicom.dcmwrite(path, file_dataset)
        reread = pydicom.dcmread(path)

        archive = DeviceArchive(baseline=reread)
        archive.receive(first_erratum())
        out = archive.to_dataset()
        assert Tag(0x0008, 0x1010) not in out.DeviceSequence[1]
        assert out.DeviceSequence[1].SoftwareVersions == "SW-2.1"

    def test_archive_write_dicom_export(self, tmp_path):
        archive = DeviceArchive(baseline=self._dataset())
        archive.receive(first_erratum())
        target = tmp_path / "latest_export.dcm"
        archive.write_dicom(str(target))

        reread = pydicom.dcmread(target)
        assert Tag(0x0008, 0x1010) not in reread.DeviceSequence[1]
        assert reread.DeviceSequence[1].Manufacturer == "ACME Imaging GmbH"
        assert reread.DeviceSequence[0].Manufacturer == "ACME Imaging"

        v1_path = tmp_path / "version1.dcm"
        archive.write_dicom(str(v1_path), version_id="1")
        version_one = pydicom.dcmread(v1_path)
        assert Tag(0x0008, 0x1010) in version_one.DeviceSequence[1]


class TestFunctionalApiAndEntryPoints:
    def test_apply_errata_returns_state_and_receipts(self):
        state, receipts = apply_errata(
            baseline_doc(), [first_erratum(), late_stale_erratum()]
        )
        assert state.devices[DEVICE_B].attributes[SOFTWARE_VERSIONS] == "SW-2.1"
        assert [r.status for r in receipts] == [S.APPLIED, S.REJECTED_STALE]

    def test_root_and_package_entry_points(self):
        import device_archive as root_module
        import errata as root_errata
        from pydicom import errata as package_errata

        assert root_module.DeviceArchive is DeviceArchive
        assert root_errata.DeviceArchive is DeviceArchive
        assert package_errata.DeviceArchive is DeviceArchive
        assert root_module.main is not None
        assert root_module.Errata is Erratum

    def test_cli_demo(self, capsys):
        from pydicom.device_archive import main

        exit_code = main(["demo"])
        captured = capsys.readouterr()
        assert exit_code == 0
        assert "REG-ERR-2025-009" in captured.out
        assert "REG-ERR-2026-001" in captured.out

    def test_cli_run_job(self, tmp_path, capsys):
        from pydicom.device_archive import main

        job_path = tmp_path / "job.json"
        output_path = tmp_path / "export.json"
        job_path.write_text(
            json.dumps({"baseline": baseline_doc(), "errata": [first_erratum()]}),
            encoding="utf-8",
        )
        exit_code = main(["run", str(job_path), "-o", str(output_path)])
        assert exit_code == 0
        export = json.loads(output_path.read_text(encoding="utf-8"))
        assert export["state"]["devices"][1]["device_id"] == DEVICE_B
        attributes = export["state"]["devices"][1]["attributes"]
        assert attributes[SOFTWARE_VERSIONS] == "SW-2.1"
        assert STATION_NAME not in attributes
        capsys.readouterr()

    def test_invalid_erratum_requires_metadata(self):
        with pytest.raises(Exception):
            Erratum(registration_number="", base_version="1", items=[])
        with pytest.raises(Exception):
            DeviceArchive(baseline=baseline_doc()).receive(
                {"registration_number": "REG-NOBASE", "items": []}
            )


class TestEndToEndStory:
    """The complete narrative as one scenario."""

    def test_full_story_with_replay_and_reopen(self, tmp_path):
        archive = DeviceArchive(baseline=baseline_doc())

        first = archive.receive(first_erratum())
        assert first.status == S.APPLIED
        assert first.version_id == "2"

        checkpoint_path = tmp_path / "checkpoint.json"
        archive.save_json(str(checkpoint_path))

        resumed = DeviceArchive.load_json(str(checkpoint_path))
        assert resumed.receive(first_erratum()).status == S.DUPLICATE

        stale = resumed.receive(late_stale_erratum())
        assert stale.status == S.REJECTED_STALE

        supplement = resumed.receive(supplement_erratum())
        assert supplement.status == S.APPLIED
        assert supplement.version_id == "3"

        expected = DeviceArchive.replay(
            baseline_doc(),
            [first_erratum(), late_stale_erratum(), supplement_erratum()],
        )
        assert resumed.latest_state().to_dict() == expected.latest_state().to_dict()

        export = resumed.latest_export()
        rejected_numbers = {
            item["registration_number"] for item in export["rejections"]
        }
        assert REG_STALE in rejected_numbers
        stale_record = next(
            item
            for item in export["rejections"]
            if item["registration_number"] == REG_STALE
        )
        assert stale_record["rejected_by"] == [REG_FIRST]

        reopened_first_report = resumed.reopen("1")
        assert (
            reopened_first_report.latest_state().to_dict()
            == ArchiveState.from_dict(baseline_doc()).to_dict()
        )

        reopened_after_first = resumed.reopen("2")
        assert (
            reopened_after_first.latest_state().to_dict()
            == resumed.version_state("2").to_dict()
        )

        final_ds = resumed.to_dataset()
        assert Tag(0x0008, 0x1010) not in final_ds.DeviceSequence[1]
        assert final_ds.DeviceSequence[0].Manufacturer == "ACME Imaging"
        assert final_ds.DeviceSequence[1].Manufacturer == "ACME Imaging GmbH"
        assert final_ds.DeviceSequence[1].DeviceSerialNumber == "SN-B-0002-R2"

        assert DEFAULT_SEQUENCE_TAG == "00500010"
        assert DEFAULT_DEVICE_ID_TAG == "00181003"
        assert tag_label(DEFAULT_SEQUENCE_TAG).startswith("(0050,0010)")
