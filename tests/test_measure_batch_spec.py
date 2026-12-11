"""Acceptance tests for GSB1109-PERSONAL-63129.

These tests encode every behavior required by the task narrative:
immutable old readings, signed half-degree conversion (10 -> 5),
sourceless quarantine, explicit source supplementation, non-destructive
replay, idempotent redelivery, parallel-batch lineage, registry abort and
three-column CSV row reopening.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

import batch_ledger as bl_alias
import conversion_registry as cr_alias
import measure_batch as mb
import measurement_batch as mb_alias
from measure_batch import (
    ARCHIVE_HEADER,
    ArchiveRow,
    BatchLedger,
    ConversionRegistry,
    ConversionRule,
    DeviceDefinition,
    EntryStatus,
    MeasurementDocument,
    Signer,
    SourceProvenance,
    convert_quantity,
    normalize_unit,
    parse_archive_csv,
    render_archive_csv,
    write_archive_csv,
)
from measure_batch.cli import main as cli_main
from measure_batch.errors import (
    ArchiveFormatError,
    InvalidTransitionError,
    RegistryChangeError,
    SourceRequiredError,
    UnknownUnitError,
)
from measure_batch.scenario import build_story, run_story, verify_story

FIXED_TS = "2026-12-12T08:00:00+00:00"
FIXED_DT = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)


def make_id_factory():
    counters: dict[str, int] = {}

    def factory(prefix: str) -> str:
        counters[prefix] = counters.get(prefix, 0) + 1
        return f"{prefix}-{counters[prefix]:04d}"

    return factory


def make_definition(
    definition_id: str,
    shape: str,
    recording_unit: str,
    factor: float,
    *,
    version: str = "v1",
    signer: Signer | None = None,
    signed_at: str = FIXED_TS,
) -> DeviceDefinition:
    definition = DeviceDefinition(
        definition_id=definition_id,
        version=version,
        shape=shape,
        recording_unit=recording_unit,
        factor_to_base=factor,
        base_unit="摄氏" if recording_unit in {"摄氏", "半度"} else "基准单位",
        signer="test-authority",
        signed_at=signed_at,
        label=f"test definition {definition_id}",
    )
    return definition.signed_copy(signer or Signer("test-secret"), signed_at=signed_at)


@pytest.fixture
def signer() -> Signer:
    return Signer("test-secret")


@pytest.fixture
def ledger(signer: Signer) -> BatchLedger:
    return BatchLedger(
        signer=signer, clock=lambda: FIXED_DT, id_factory=make_id_factory()
    )


@pytest.fixture
def old_def(signer: Signer) -> DeviceDefinition:
    return make_definition(
        "DEV-S1-CELSIUS", "temperature_celsius", "摄氏", 1.0, signer=signer
    )


@pytest.fixture
def new_def(signer: Signer) -> DeviceDefinition:
    return make_definition(
        "DEV-NEW-HALF",
        "new_half_temperature",
        "半度",
        0.5,
        version="2026.12.12-sign1",
        signer=signer,
        signed_at="2026-12-12T01:00:00+00:00",
    )


def signed_source(
    definition: DeviceDefinition, document_id: str | None = None
) -> SourceProvenance:
    return SourceProvenance.from_definition(definition, source_document_id=document_id)


class TestCsvArchiveContract:
    def test_canonical_example_roundtrip(self, tmp_path: Path) -> None:
        csv_path = tmp_path / "S1-archive.csv"
        write_archive_csv([("S1", 10, "摄氏")], csv_path)

        text = csv_path.read_text(encoding="utf-8")
        assert text == "设备号,原量,原单位\nS1,10,摄氏\n"

        rows = parse_archive_csv(text, source_path=str(csv_path))
        assert rows == [
            ArchiveRow(
                device_id="S1",
                raw_quantity=10,
                raw_unit="摄氏",
                line_number=2,
                source_path=str(csv_path),
            )
        ]
        assert rows[0].triple() == ("S1", 10, "摄氏")
        assert rows[0].as_csv_line() == "S1,10,摄氏"

    def test_render_accepts_archive_rows_and_triples(self) -> None:
        text = render_archive_csv(
            [ArchiveRow("S1", 10, "摄氏", line_number=2), ("S2", 1.5, "半度")]
        )
        assert text == ("设备号,原量,原单位\nS1,10,摄氏\nS2,1.5,半度\n")

    def test_bom_and_whitespace_tolerated(self) -> None:
        rows = parse_archive_csv("﻿设备号,原量,原单位\n  S1 , 10 , 摄氏  \n")
        assert rows[0].device_id == "S1"
        assert rows[0].raw_quantity == 10
        assert rows[0].raw_unit == "摄氏"

    def test_headerless_body_option(self) -> None:
        rows = parse_archive_csv("S1,10,摄氏\n", require_header=False)
        assert rows[0].triple() == ("S1", 10, "摄氏")
        assert rows[0].line_number == 1

    @pytest.mark.parametrize(
        "bad_content",
        [
            "",
            "设备号,原量\nS1,10\n",
            "wrong,header,columns\nS1,10,摄氏\n",
            "设备号,原量,原单位\nS1,not-a-number,摄氏\n",
            "设备号,原量,原单位\n,10,摄氏\n",
            "设备号,原量,原单位\nS1,10,\n",
            "设备号,原量,原单位\nS1,10,摄氏,extra\n",
        ],
    )
    def test_malformed_archive_raises(self, bad_content: str) -> None:
        with pytest.raises(ArchiveFormatError):
            parse_archive_csv(bad_content)

    def test_header_constant(self) -> None:
        assert ARCHIVE_HEADER == "设备号,原量,原单位"


class TestUnitsAndRegistry:
    @pytest.mark.parametrize(
        "label,canonical",
        [
            ("摄氏", "摄氏"),
            ("摄氏度", "摄氏"),
            ("°C", "摄氏"),
            ("celsius", "摄氏"),
            ("C", "摄氏"),
            ("半度", "半度"),
            ("半摄氏度", "半度"),
            ("half_degree", "半度"),
            ("Half-Celsius", "半度"),
            ("格", "格"),
        ],
    )
    def test_unit_aliases(self, label: str, canonical: str) -> None:
        assert normalize_unit(label) == canonical

    def test_half_degree_ten_becomes_five(self) -> None:
        assert convert_quantity(10, 0.5) == 5
        assert isinstance(convert_quantity(10, 0.5), int)
        assert convert_quantity(10.0, 0.5) == 5

    def test_default_registry_is_celsius_identity(self) -> None:
        registry = ConversionRegistry()
        rule = registry.rule_for("摄氏")
        assert rule.factor == 1.0
        assert registry.current_version_id == "reg-v1"

    def test_registry_convert_convenience(self, ledger: BatchLedger) -> None:
        ledger.registry.add_rules(
            [
                ConversionRule(
                    rule_id="rule-half", from_unit="半度", to_unit="摄氏", factor=0.5
                )
            ]
        )
        assert ledger.registry.convert(10, "半度") == 5
        assert ledger.registry.convert(10, "摄氏") == 10
        with pytest.raises(UnknownUnitError):
            ledger.registry.convert(3, "格")

    def test_change_commit_and_abort_lifecycle(self, ledger: BatchLedger) -> None:
        registry = ledger.registry
        rule = ConversionRule(
            rule_id="rule-half", from_unit="半度", to_unit="摄氏", factor=0.5
        )
        change = registry.propose_change([rule], change_id="chg-1")
        assert change.is_proposed
        assert registry.current_version_id == "reg-v1"

        change.abort()
        assert change.is_aborted
        assert registry.current_version_id == "reg-v1"
        assert not registry.has_rule_for("半度")

        with pytest.raises(RegistryChangeError):
            change.abort()

    def test_committed_change_abort_rolls_back_pointer(
        self, ledger: BatchLedger
    ) -> None:
        registry = ledger.registry
        change = registry.propose_change(
            [ConversionRule(rule_id="rule-half", from_unit="半度", factor=0.5)],
            change_id="chg-half",
        )
        version = change.commit()
        assert version.version_id == "reg-v2"
        assert registry.has_rule_for("半度")
        assert change.result_version_id == "reg-v2"

        change.abort(reason="中止")
        assert change.status == "aborted"
        assert registry.current_version_id == "reg-v1"
        assert not registry.has_rule_for("半度")
        # The committed history version remains resolvable for old bindings.
        historical = registry.version_by_id("reg-v2")
        assert historical.rule_for("半度") is not None

    def test_version_ids_stay_monotonic_after_rollback(
        self, ledger: BatchLedger
    ) -> None:
        registry = ledger.registry
        first = registry.propose_change(
            [ConversionRule(rule_id="r1", from_unit="半度", factor=0.5)], change_id="c1"
        ).commit()
        assert first.version_id == "reg-v2"
        registry.change_by_id("c1").abort()
        second = registry.propose_change(
            [ConversionRule(rule_id="r2", from_unit="格", factor=2.0)], change_id="c2"
        ).commit()
        assert second.version_id == "reg-v3"
        assert [v.version_id for v in registry.versions] == [
            "reg-v1",
            "reg-v2",
            "reg-v3",
        ]

    def test_cannot_commit_change_twice(self, ledger: BatchLedger) -> None:
        change = ledger.registry.propose_change(
            [ConversionRule(rule_id="r", from_unit="半度")], change_id="c"
        )
        change.commit()
        with pytest.raises(RegistryChangeError):
            change.commit()


class TestSigning:
    def test_sign_and_verify(self, signer: Signer) -> None:
        signature = signer.sign({"a": 1, "b": [2, 3]})
        assert signer.verify({"b": [2, 3], "a": 1}, signature)
        assert not signer.verify({"a": 2}, signature)
        assert not signer.verify({"a": 1}, None)

    def test_definition_signature_binds_canonical_fields(self, signer: Signer) -> None:
        definition = make_definition("D", "shape", "半度", 0.5, signer=signer)
        assert definition.verify_signature(signer)
        tampered = DeviceDefinition(**{**definition.to_dict(), "factor_to_base": 0.25})
        assert not tampered.verify_signature(signer)

    def test_provenance_matches_only_exact_definition(
        self, new_def: DeviceDefinition
    ) -> None:
        source = signed_source(new_def)
        assert source.matches(new_def)
        other = make_definition(
            "DEV-NEW-HALF",
            "new_half_temperature",
            "半度",
            0.5,
            version="9.9.9",
            signer=Signer("other"),
        )
        assert not source.matches(other)


class TestIngestionGate:
    def test_old_celsius_entry_keeps_unit_value_and_report(
        self, ledger: BatchLedger, old_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(old_def, commit_change=False)
        report = "原报告 RPT-S1-0001：摄氏原值 10，照旧可读。"
        document = MeasurementDocument(
            document_id="ORIG-S1-0001",
            device_id="S1",
            shape="temperature_celsius",
            value=10,
            unit="摄氏",
            report=report,
            batch_id="BATCH-OLD",
            version="v1",
            source=signed_source(old_def, "ORIG-S1-0001"),
        )

        entry = ledger.publish_legacy_entry(document)
        assert entry.status is EntryStatus.PUBLISHED
        assert entry.raw_triple() == ("S1", 10, "摄氏")
        assert entry.report == report
        assert entry.finished_value == 10
        assert entry.conversion is not None
        assert entry.conversion.factor == 1.0
        assert entry.conversion.registry_version == "reg-v1"

        output = ledger.issue_output(entry.entry_id)
        assert output.finished_value == 10
        assert output.finished_unit == "摄氏"
        assert output.original_version == "v1"
        assert output.signing is not None
        assert output.signing.definition_id == "DEV-S1-CELSIUS"
        assert output.signing.signature == old_def.signature

        lineage = ledger.lineage(entry.entry_id)
        assert lineage.document is not None
        assert lineage.document.report == report
        assert len(lineage.outputs) == 1

    def test_signed_new_half_degree_record_finishes_as_five(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        _, change = ledger.register_definition(new_def, change_id="CHG-HALF")
        document = MeasurementDocument(
            document_id="ORIG-NEW-SIGNED-1",
            device_id="S2",
            shape="new_half_temperature",
            value=10,
            unit="半度",
            report={"text": "带明确新设备签名"},
            batch_id="BATCH-NEW",
            source=signed_source(new_def, "ORIG-NEW-SIGNED-1"),
        )

        entry = ledger.submit_document(document)
        assert entry.status is EntryStatus.WAREHOUSED
        assert entry.raw_value == 10
        assert entry.raw_unit == "半度"
        assert entry.finished_value == 5
        assert isinstance(entry.finished_value, int)
        assert entry.finished_unit == "摄氏"
        assert entry.conversion is not None
        assert entry.conversion.factor == 0.5
        assert entry.conversion.from_unit == "半度"
        assert entry.conversion.registry_version == change.result_version_id
        assert entry.conversion.definition_id == "DEV-NEW-HALF"

        output = ledger.issue_output(entry.entry_id)
        assert output.finished_value == 5
        assert output.conversion.description == "半度 x 0.5 -> 摄氏"
        assert output.signing.definition_version == "2026.12.12-sign1"
        assert output.signing.signer == "test-authority"

    def test_value_only_record_takes_unit_from_signed_definition(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(new_def, change_id="CHG-UNIT-FROM-DEF")
        signed = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-VALUE-ONLY-SIGNED",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit=None,
                source=signed_source(new_def),
            )
        )
        assert signed.raw_unit is None
        assert signed.status is EntryStatus.WAREHOUSED
        assert signed.finished_value == 5
        assert signed.conversion.from_unit == "半度"

        unsourced = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-VALUE-ONLY-NOSOURCE",
                device_id="S3",
                shape="new_half_temperature",
                value=10,
                unit=None,
            )
        )
        assert unsourced.status is EntryStatus.PENDING_REVIEW
        assert unsourced.raw_value == 10
        assert unsourced.raw_unit is None
        assert unsourced.conversion is None

    def test_same_shape_without_source_stays_pending_with_raw_fields(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(new_def)
        document = MeasurementDocument(
            document_id="ORIG-NEW-NOSOURCE-2",
            device_id="S3",
            shape="new_half_temperature",
            value=10,
            unit="半度",
            report={"text": "没有来源的同形条"},
            batch_id="BATCH-NEW",
        )

        entry = ledger.submit_document(document)
        assert entry.status is EntryStatus.PENDING_REVIEW
        assert entry.reason == "missing_source"
        assert entry.raw_triple() == ("S3", 10, "半度")
        assert entry.report == {"text": "没有来源的同形条"}
        assert entry.source is None
        assert entry.conversion is None
        assert entry.finished_value is None
        assert ledger.pending_entries()[0].entry_id == entry.entry_id

        with pytest.raises(SourceRequiredError):
            ledger.issue_output(entry.entry_id)

    def test_unknown_incoming_waits_for_explicit_source(
        self, ledger: BatchLedger, signer: Signer
    ) -> None:
        document = MeasurementDocument(
            document_id="ORIG-UNKNOWN-1",
            device_id="S4",
            shape="future_unknown_shape",
            value=7,
            unit="格",
            report="未知来件 7 格",
            batch_id="BATCH-UNKNOWN",
        )
        entry = ledger.submit_document(document)
        assert entry.status is EntryStatus.PENDING_REVIEW
        assert entry.reason == "unknown_incoming_type"
        assert entry.raw_triple() == ("S4", 7, "格")

        # Replaying the batch must not auto-confirm the unknown record.
        report = ledger.replay_batch("BATCH-UNKNOWN")
        assert report.total == 1
        assert report.pending[0].entry_id == entry.entry_id
        assert ledger.get_entry(entry.entry_id).status is EntryStatus.PENDING_REVIEW

        unknown_def = make_definition(
            "DEV-FUTURE-GE", "future_unknown_shape", "格", 2.0, signer=signer
        )
        admitted = ledger.supplement_source(
            entry.entry_id, definition=unknown_def, actor="reviewer"
        )
        assert admitted.status is EntryStatus.WAREHOUSED
        assert admitted.finished_value == 14
        # Original fields survive the transition untouched.
        assert admitted.raw_triple() == ("S4", 7, "格")
        assert admitted.report == "未知来件 7 格"
        assert admitted.revision == entry.revision + 1
        assert admitted.source is not None
        assert admitted.source.definition_id == "DEV-FUTURE-GE"

        events = ledger.audit_events(entity_id=entry.entry_id)
        kinds = {event.kind for event in events}
        assert "source_supplemented" in kinds
        assert "entry_warehoused" in kinds

        output = ledger.issue_output(admitted.entry_id)
        assert output.finished_value == 14

    def test_forged_signature_is_quarantined_then_can_be_supplemented(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(new_def)
        forged = SourceProvenance(
            definition_id=new_def.definition_id,
            definition_version=new_def.version,
            signature="0" * 64,
            signer="attacker",
        )
        document = MeasurementDocument(
            document_id="ORIG-FORGED-1",
            device_id="S5",
            shape="new_half_temperature",
            value=10,
            unit="半度",
            source=forged,
        )
        entry = ledger.submit_document(document)
        assert entry.status is EntryStatus.PENDING_REVIEW
        assert entry.reason == "unverified_source"

        admitted = ledger.supplement_source(
            entry.entry_id, provenance=signed_source(new_def, "ORIG-FORGED-1")
        )
        assert admitted.status is EntryStatus.WAREHOUSED
        assert admitted.finished_value == 5

    def test_source_referencing_unregistered_definition_pends(
        self, ledger: BatchLedger
    ) -> None:
        source = SourceProvenance(
            definition_id="GHOST", definition_version="v1", signature="abc"
        )
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-GHOST",
                device_id="S6",
                shape="x",
                value=1,
                unit="摄氏",
                source=source,
            )
        )
        assert entry.status is EntryStatus.PENDING_REVIEW
        assert entry.reason == "unverified_source"

    def test_supplement_rejected_for_warehoused_entry(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(new_def)
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-DONE",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        with pytest.raises(InvalidTransitionError):
            ledger.supplement_source(entry.entry_id, definition=new_def)

    def test_supplement_requires_explicit_source(self, ledger: BatchLedger) -> None:
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-EMPTY", device_id="S7", shape="y", value=1, unit="格"
            )
        )
        with pytest.raises(SourceRequiredError):
            ledger.supplement_source(entry.entry_id)


class TestReplayAndIdempotency:
    def test_same_document_id_redelivery_writes_nothing_new(
        self, ledger: BatchLedger, old_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(old_def, commit_change=False)
        document = MeasurementDocument(
            document_id="ORIG-DUP-1",
            device_id="S1",
            shape="temperature_celsius",
            value=10,
            unit="摄氏",
            report="报告原文",
            source=signed_source(old_def),
        )
        first = ledger.submit_document(document)
        ledger.issue_output(first.entry_id)
        counts_after_first = ledger.counts()

        second = ledger.submit_document(document)
        assert second.entry_id == first.entry_id
        counts_after_second = ledger.counts()
        # A redelivery writes only an audit event; no duplicate business row.
        assert counts_after_second["documents"] == counts_after_first["documents"]
        assert counts_after_second["entries"] == counts_after_first["entries"]
        assert counts_after_second["outputs"] == counts_after_first["outputs"]
        assert counts_after_second["events"] == counts_after_first["events"] + 1
        redeliveries = ledger.audit_events(kind="document_redelivered")
        assert len(redeliveries) == 1

    def test_content_fingerprint_dedup_without_document_id(
        self, ledger: BatchLedger
    ) -> None:
        doc = MeasurementDocument(
            device_id="S1",
            shape="temperature_celsius",
            value=10,
            unit="摄氏",
            report="r",
        )
        first = ledger.submit_document(doc)
        second = ledger.submit_document(
            MeasurementDocument(
                device_id="S1",
                shape="temperature_celsius",
                value=10,
                unit="摄氏",
                report="r",
            )
        )
        assert first.entry_id == second.entry_id
        assert ledger.counts()["entries"] == 1

        different_report = ledger.submit_document(
            MeasurementDocument(
                device_id="S1",
                shape="temperature_celsius",
                value=10,
                unit="摄氏",
                report="different",
            )
        )
        assert different_report.entry_id != first.entry_id
        assert ledger.counts()["entries"] == 2

    def test_replay_never_rewrites_published_or_pending(
        self, ledger: BatchLedger, old_def: DeviceDefinition, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(old_def, commit_change=False)
        _, half_change = ledger.register_definition(new_def, change_id="CHG-HALF")

        old_doc = MeasurementDocument(
            document_id="ORIG-OLD",
            device_id="S1",
            shape="temperature_celsius",
            value=10,
            unit="摄氏",
            report="旧报告不可变",
            batch_id="B",
            source=signed_source(old_def),
        )
        old_entry = ledger.publish_legacy_entry(old_doc)
        new_signed = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-NEW",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                batch_id="B",
                source=signed_source(new_def),
            )
        )
        pending = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-PENDING",
                device_id="S3",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                batch_id="B",
            )
        )

        old_snapshot = old_entry.to_dict()
        new_snapshot = new_signed.to_dict()
        pending_snapshot = pending.to_dict()

        report = ledger.replay_batch("B")
        assert report.total == 3
        assert len(report.duplicates) == 3

        # Registry changes and an abort must not touch stored entries.
        half_change.abort()
        ledger.replay_batch("B")

        assert ledger.get_entry(old_entry.entry_id).to_dict() == old_snapshot
        assert ledger.get_entry(new_signed.entry_id).to_dict() == new_snapshot
        assert ledger.get_entry(pending.entry_id).to_dict() == pending_snapshot
        assert ledger.get_entry(old_entry.entry_id).finished_value == 10
        assert ledger.get_entry(new_signed.entry_id).finished_value == 5
        assert ledger.get_entry(pending.entry_id).status is EntryStatus.PENDING_REVIEW
        assert ledger.counts()["entries"] == 3

    def test_replay_all_includes_archive_rows_without_duplicates(
        self, ledger: BatchLedger, tmp_path: Path
    ) -> None:
        csv_path = tmp_path / "a.csv"
        write_archive_csv([("S1", 10, "摄氏")], csv_path)
        entries = ledger.reopen_archive_csv(csv_path)
        assert len(entries) == 1
        ledger.replay_batch()
        ledger.replay_batch()
        assert ledger.counts()["entries"] == 1
        assert ledger.counts()["documents"] == 1


class TestLineageParallelAndAudit:
    def test_abort_preserves_historical_conversion_binding(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        _, change = ledger.register_definition(new_def, change_id="CHG-HALF")
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-LINEAGE",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        output = ledger.issue_output(entry.entry_id)
        binding_snapshot = output.conversion.to_dict()

        change.abort()

        current_entry = ledger.get_entry(entry.entry_id)
        current_output = ledger.get_output(output.output_id)
        assert current_entry.finished_value == 5
        assert current_entry.conversion.to_dict() == binding_snapshot
        assert current_output.finished_value == 5
        assert current_output.conversion.registry_version == "reg-v2"
        assert ledger.registry.current_version_id == "reg-v1"

        lineage = ledger.lineage(entry.entry_id)
        assert lineage.definition is not None
        assert lineage.definition.definition_id == "DEV-NEW-HALF"
        assert {event.kind for event in lineage.events} >= {
            "entry_warehoused",
            "output_issued",
        }

    def test_parallel_batches_with_different_declarations(
        self, ledger: BatchLedger, old_def: DeviceDefinition, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(old_def, commit_change=False)
        ledger.register_definition(new_def, change_id="CHG-PARALLEL")
        barrier = threading.Barrier(8)
        results: dict[tuple[str, int], object] = {}
        errors: list[BaseException] = []

        def worker(kind: str, index: int) -> None:
            try:
                barrier.wait()
                if kind == "celsius":
                    document = MeasurementDocument(
                        document_id=f"ORIG-PAR-C-{index}",
                        device_id=f"SC{index}",
                        shape="temperature_celsius",
                        value=10,
                        unit="摄氏",
                        batch_id="BATCH-PARALLEL-C",
                        source=signed_source(old_def),
                    )
                else:
                    document = MeasurementDocument(
                        document_id=f"ORIG-PAR-H-{index}",
                        device_id=f"SH{index}",
                        shape="new_half_temperature",
                        value=10,
                        unit="半度",
                        batch_id="BATCH-PARALLEL-H",
                        source=signed_source(new_def),
                    )
                entry = ledger.submit_document(document)
                results[(kind, index)] = ledger.issue_output(entry.entry_id)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("celsius", i)) for i in range(4)
        ]
        threads += [threading.Thread(target=worker, args=("half", i)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors

        for index in range(4):
            c_output = results[("celsius", index)]
            h_output = results[("half", index)]
            assert c_output.finished_value == 10
            assert c_output.conversion.factor == 1.0
            assert c_output.signing.definition_id == "DEV-S1-CELSIUS"
            assert h_output.finished_value == 5
            assert h_output.conversion.factor == 0.5
            assert h_output.signing.definition_id == "DEV-NEW-HALF"

        assert ledger.counts()["outputs"] == 8
        c_batch = ledger.outputs_for_batch("BATCH-PARALLEL-C")
        h_batch = ledger.outputs_for_batch("BATCH-PARALLEL-H")
        assert len(c_batch) == 4 and len(h_batch) == 4
        assert all(
            output.original_version == "original" for output in c_batch + h_batch
        )

    def test_audit_events_are_queryable_by_kind(
        self, ledger: BatchLedger, new_def: DeviceDefinition
    ) -> None:
        ledger.register_definition(new_def)
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-AUDIT",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        ledger.issue_output(entry.entry_id)
        kinds = {event.kind for event in ledger.events}
        assert {"definition_registered", "entry_warehoused", "output_issued"} <= kinds
        output_events = ledger.audit_events(kind="output_issued")
        assert len(output_events) == 1
        assert output_events[0].detail["finished_value"] == 5


class TestCsvReopenAfterAbort:
    def test_prompt_exact_sequence(self, tmp_path: Path, signer: Signer) -> None:
        csv_path = tmp_path / "S1-old-archive.csv"
        csv_path.write_text("设备号,原量,原单位\nS1,10,摄氏\n", encoding="utf-8")

        registry = ConversionRegistry()
        ledger = BatchLedger(signer=signer, registry=registry, clock=lambda: FIXED_DT)

        new_def = make_definition(
            "DEV-NEW-HALF", "new_half_temperature", "半度", 0.5, signer=signer
        )
        _, change = ledger.register_definition(new_def, change_id="CHG-HALF-63129")
        signed = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-NEW-SIGNED",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        assert signed.finished_value == 5

        # The conversion registration change is aborted: current version restores.
        change.abort()
        assert ledger.registry.current_version_id == "reg-v1"
        assert not ledger.registry.has_rule_for("半度")

        reopened = ledger.reopen_archive_csv(csv_path)
        assert len(reopened) == 1
        row_entry = reopened[0]
        assert row_entry.status is EntryStatus.REOPENED
        assert row_entry.raw_triple() == ("S1", 10, "摄氏")
        assert row_entry.report["row"] == ("S1", 10, "摄氏")
        assert row_entry.conversion is not None
        assert row_entry.conversion.registry_version == "reg-v1"
        assert row_entry.conversion.factor == 1.0
        assert row_entry.finished_value == 10

        output = ledger.issue_output(row_entry.entry_id)
        assert output.finished_value == 10
        assert output.conversion.description == "摄氏 x 1 -> 摄氏"

        # Reopening the same archived file is idempotent.
        again = ledger.reopen_archive_csv(csv_path)
        assert [entry.entry_id for entry in again] == [row_entry.entry_id]
        assert ledger.counts()["entries"] == 2  # signed new row + reopened S1 row

        # The aborted half rule must not have been applied to the reopened row,
        # and the earlier signed record keeps its historical 5.
        assert ledger.get_entry(signed.entry_id).finished_value == 5
        assert ledger.get_entry(row_entry.entry_id).finished_value == 10

    def test_reopen_inline_triple_and_text(self, ledger: BatchLedger) -> None:
        entry = ledger.reopen_archive_row(("S1", 10, "摄氏"))
        assert entry.raw_triple() == ("S1", 10, "摄氏")
        assert entry.finished_value == 10

        entries = ledger.reopen_archive_text(
            "设备号,原量,原单位\nS9,3,半度\n", source_name="inline.csv"
        )
        # Default registry has no half rule, so the row is preserved raw but
        # carries no guessed conversion.
        assert entries[0].raw_triple() == ("S9", 3, "半度")
        assert entries[0].conversion is None

    def test_reopen_archive_row_with_archive_row_object(
        self, ledger: BatchLedger
    ) -> None:
        row = ArchiveRow("S1", 10, "摄氏", line_number=2)
        entry = ledger.reopen_archive_row(row)
        assert entry.archive_source is not None
        assert entry.raw_value == 10


class TestPersistence:
    def test_snapshot_roundtrip(self, tmp_path: Path, signer: Signer) -> None:
        ledger = BatchLedger(signer=signer, clock=lambda: FIXED_DT)
        new_def = make_definition("DEV-NEW-HALF", "shape-h", "半度", 0.5, signer=signer)
        _, change = ledger.register_definition(new_def, change_id="CHG-H")
        entry = ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-PERSIST",
                device_id="S2",
                shape="shape-h",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        ledger.submit_document(
            MeasurementDocument(
                document_id="ORIG-PENDING",
                device_id="S3",
                shape="shape-h",
                value=10,
                unit="半度",
            )
        )
        ledger.issue_output(entry.entry_id)
        change.abort()

        snapshot_path = tmp_path / "ledger.json"
        ledger.save_json(snapshot_path)
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert data["format"] == "measure_batch-ledger"

        restored = BatchLedger.load_json(snapshot_path, signer=signer)
        assert restored.counts()["entries"] == 2
        restored_entry = restored.get_entry(entry.entry_id)
        assert restored_entry.status is EntryStatus.WAREHOUSED
        assert restored_entry.finished_value == 5
        assert restored_entry.conversion.registry_version == "reg-v2"
        assert restored.registry.current_version_id == "reg-v1"
        assert len(restored.outputs) == 1

        # Idempotency survives reload.
        redelivered = restored.submit_document(
            MeasurementDocument(
                document_id="ORIG-PERSIST",
                device_id="S2",
                shape="shape-h",
                value=10,
                unit="半度",
                source=signed_source(new_def),
            )
        )
        assert redelivered.entry_id == entry.entry_id
        assert restored.counts()["entries"] == 2


class TestStatusAliasesAndModuleSurface:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("待核", EntryStatus.PENDING_REVIEW),
            ("已入仓", EntryStatus.WAREHOUSED),
            ("已发布", EntryStatus.PUBLISHED),
            ("归档重开", EntryStatus.REOPENED),
            ("pending", EntryStatus.PENDING_REVIEW),
        ],
    )
    def test_status_chinese_aliases(self, raw: str, expected: EntryStatus) -> None:
        assert EntryStatus.normalize(raw) is expected

    def test_alias_modules_share_implementation(self) -> None:
        assert mb_alias.BatchLedger is BatchLedger
        assert bl_alias.BatchLedger is BatchLedger
        assert cr_alias.ConversionRegistry.__name__ == "ConversionRegistry"

    def test_public_api_surface(self) -> None:
        for name in [
            "BatchLedger",
            "ConversionRegistry",
            "ConversionRule",
            "DeviceDefinition",
            "Signer",
            "SourceProvenance",
            "MeasurementDocument",
            "BatchEntry",
            "EntryStatus",
            "FinishedOutput",
            "parse_archive_csv",
            "write_archive_csv",
            "build_story",
            "run_story",
        ]:
            assert hasattr(mb, name), name


class TestStoryEndToEndAndCli:
    def test_build_and_verify_story_with_tmp_dir(self, tmp_path: Path) -> None:
        world = build_story(tmp_path)
        verify_story(world)
        facts = world.facts
        assert facts["signed_finished"] == 5
        assert facts["old_finished"] == 10
        assert facts["unsourced_status"] == "pending_review"
        assert facts["reopened_triple"] == ("S1", 10, "摄氏")
        assert facts["reopened_finished"] == 10
        assert facts["unknown_after_finished"] == 14

    def test_run_story_passes(self) -> None:
        world = run_story(verbose=False)
        assert world.facts["counts"]["pending"] == 1

    def test_cli_story_command(self, capsys: pytest.CaptureFixture[str]) -> None:
        exit_code = cli_main(["story"])
        output = capsys.readouterr().out
        assert exit_code == 0
        assert "全部恢复不变量校验通过" in output
        assert "S1,10,摄氏" in output

    def test_cli_reopen_csv_command(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        csv_path = tmp_path / "cli-archive.csv"
        csv_path.write_text("设备号,原量,原单位\nS1,10,摄氏\n", encoding="utf-8")
        exit_code = cli_main(["reopen-csv", str(csv_path)])
        captured = capsys.readouterr()
        assert exit_code == 0, captured.err
        payload = json.loads(captured.out)
        assert payload[0]["csv_row"]["设备号"] == "S1"
        assert payload[0]["entry"]["raw_value"] == 10
        assert payload[0]["entry"]["raw_unit"] == "摄氏"
        assert payload[0]["output"]["finished_value"] == 10

    def test_cli_no_command_prints_help(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli_main([]) == 0
        assert "measure_batch" in capsys.readouterr().out
