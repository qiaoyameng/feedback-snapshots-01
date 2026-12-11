"""The canonical recovery story, encoded as a runnable scenario.

Run with ``python -m measure_batch story`` or call :func:`run_story`.  The
scenario mirrors the task statement one clause at a time and asserts the
recovery invariants; it is also the shared fixture for the acceptance tests.
"""

from __future__ import annotations

import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .csv_archive import write_archive_csv
from .ledger import BatchLedger
from .models import EntryStatus, MeasurementDocument
from .signing import DeviceDefinition, Signer, SourceProvenance
from .units import ConversionRegistry

FIXED_NOW = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)


def fixed_clock() -> datetime:
    return FIXED_NOW


def deterministic_id_factory():
    counters: dict[str, int] = {}

    def factory(prefix: str) -> str:
        counters[prefix] = counters.get(prefix, 0) + 1
        return f"{prefix}-{counters[prefix]:04d}"

    return factory


@dataclass
class StoryWorld:
    ledger: BatchLedger
    signer: Signer
    csv_path: Path
    old_def: DeviceDefinition
    new_def: DeviceDefinition
    half_change: Any
    registry_version_after_abort: str
    doc_old: MeasurementDocument
    entry_old: Any
    output_old: Any
    doc_signed: MeasurementDocument
    entry_signed: Any
    output_signed: Any
    doc_unsourced: MeasurementDocument
    entry_unsourced: Any
    replay_report: Any
    reopened: tuple[Any, ...]
    output_reopened: Any
    doc_unknown: Optional[MeasurementDocument] = None
    entry_unknown: Optional[Any] = None
    entry_unknown_admitted: Optional[Any] = None
    unknown_def: Optional[DeviceDefinition] = None
    thread_outputs: tuple[Any, ...] = field(default_factory=tuple)
    facts: dict[str, Any] = field(default_factory=dict)


def build_story(csv_dir: Optional[Path | str] = None) -> StoryWorld:
    """Construct and execute the full narrative sequence."""

    workdir = (
        Path(csv_dir)
        if csv_dir is not None
        else Path(tempfile.mkdtemp(prefix="measure-batch-story-"))
    )
    workdir.mkdir(parents=True, exist_ok=True)

    signer = Signer(secret="gsb1109-personal-63129-authority")  # noqa: S106 - demo HMAC key
    clock = fixed_clock
    registry = ConversionRegistry(clock=clock)
    ledger = BatchLedger(
        registry=registry,
        signer=signer,
        clock=clock,
        id_factory=deterministic_id_factory(),
    )

    # ---- Old batch: S1 declared in Celsius raw value 10, already published.
    old_def = DeviceDefinition(
        definition_id="DEV-S1-CELSIUS",
        version="1.0.0",
        shape="temperature_celsius",
        recording_unit="摄氏",
        factor_to_base=1.0,
        base_unit="摄氏",
        signer="legacy-device-authority",
        signed_at="2026-12-01T00:00:00+00:00",
        label="旧设备定义：摄氏原值",
    ).signed_copy(signer, signed_at="2026-12-01T00:00:00+00:00")
    ledger.register_definition(old_def, commit_change=False)

    old_report = "原报告 RPT-S1-OLD-0001：设备 S1 旧温度声明，摄氏原值 10。"
    doc_old = MeasurementDocument(
        document_id="ORIG-S1-20261211-0001",
        device_id="S1",
        shape="temperature_celsius",
        value=10,
        unit="摄氏",
        report=old_report,
        batch_id="BATCH-OLD-20261211",
        version="v1",
        received_at="2026-12-11T10:00:00+00:00",
        source=SourceProvenance.from_definition(
            old_def, source_document_id="ORIG-S1-20261211-0001"
        ),
    )
    entry_old = ledger.publish_legacy_entry(doc_old)
    output_old = ledger.issue_output(entry_old.entry_id)

    # ---- Mid-batch new incoming shape: signed definition records half degrees.
    new_def = DeviceDefinition(
        definition_id="DEV-NEW-HALF",
        version="2026.12.12-sign1",
        shape="new_half_temperature",
        recording_unit="半度",
        factor_to_base=0.5,
        base_unit="摄氏",
        signer="new-device-authority",
        signed_at="2026-12-12T01:00:00+00:00",
        label="中途新增来件类型：新设备按半度记录",
    ).signed_copy(signer, signed_at="2026-12-12T01:00:00+00:00")
    _, half_change = ledger.register_definition(
        new_def, change_id="CHG-HALF-UNIT-63129"
    )

    doc_signed = MeasurementDocument(
        document_id="ORIG-NEW-SIGNED-0001",
        device_id="S2",
        shape="new_half_temperature",
        value=10,
        unit="半度",
        report={
            "report_id": "RPT-NEW-0001",
            "text": "新形状来件一：带明确的新设备签名，value=10，按半度记录",
        },
        batch_id="BATCH-NEW-20261212",
        version="v1",
        received_at="2026-12-12T02:00:00+00:00",
        source=SourceProvenance.from_definition(
            new_def, source_document_id="ORIG-NEW-SIGNED-0001"
        ),
    )
    entry_signed = ledger.submit_document(doc_signed)
    output_signed = ledger.issue_output(entry_signed.entry_id)

    # ---- Same shape, no source: must stay pending with original fields.
    doc_unsourced = MeasurementDocument(
        document_id="ORIG-NEW-NOSOURCE-0002",
        device_id="S3",
        shape="new_half_temperature",
        value=10,
        unit="半度",
        report={
            "report_id": "RPT-NEW-0002",
            "text": "新形状来件二：与签名条同形，但没有来源",
        },
        batch_id="BATCH-NEW-20261212",
        version="v1",
        received_at="2026-12-12T02:05:00+00:00",
    )
    entry_unsourced = ledger.submit_document(doc_unsourced)

    # ---- Replay the whole new batch plus a redelivery of the old original.
    replay_report = ledger.replay_batch("BATCH-NEW-20261212")
    redelivered_old = ledger.submit_document(doc_old)
    assert redelivered_old.entry_id == entry_old.entry_id

    # ---- Parallel batches with different declarations issuing outputs.
    parallel_outputs: list[Any] = []
    errors: list[BaseException] = []

    def emit_old_style() -> None:
        try:
            doc = MeasurementDocument(
                document_id="ORIG-PARALLEL-OLD-A",
                device_id="S1",
                shape="temperature_celsius",
                value=10,
                unit="摄氏",
                report="并行旧声明批次 A：摄氏 10",
                batch_id="BATCH-PARALLEL-A",
                version="v1",
                source=SourceProvenance.from_definition(old_def),
            )
            entry = ledger.submit_document(doc)
            parallel_outputs.append(ledger.issue_output(entry.entry_id))
        except BaseException as exc:  # pragma: no cover - surfaced by test
            errors.append(exc)

    def emit_new_style() -> None:
        try:
            doc = MeasurementDocument(
                document_id="ORIG-PARALLEL-NEW-B",
                device_id="S2",
                shape="new_half_temperature",
                value=10,
                unit="半度",
                report="并行新声明批次 B：半度 10",
                batch_id="BATCH-PARALLEL-B",
                version="v1",
                source=SourceProvenance.from_definition(new_def),
            )
            entry = ledger.submit_document(doc)
            parallel_outputs.append(ledger.issue_output(entry.entry_id))
        except BaseException as exc:  # pragma: no cover - surfaced by test
            errors.append(exc)

    thread_a = threading.Thread(target=emit_old_style)
    thread_b = threading.Thread(target=emit_new_style)
    thread_a.start()
    thread_b.start()
    thread_a.join()
    thread_b.join()
    if errors:
        raise errors[0]

    # ---- Abort the conversion registry change; the old current version returns.
    half_change.abort(reason="转换登记变更中止：半度登记撤回，恢复旧版转换登记")
    registry_version_after_abort = ledger.registry.current_version_id

    # ---- Old archived CSV (three columns) reopens the original S1 row.
    csv_path = workdir / "S1-old-archive.csv"
    write_archive_csv([("S1", 10, "摄氏")], csv_path)
    reopened = ledger.reopen_archive_csv(csv_path)
    output_reopened = ledger.issue_output(reopened[0].entry_id)
    reopened_again = ledger.reopen_archive_csv(csv_path)
    assert len(reopened_again) == 1
    assert reopened_again[0].entry_id == reopened[0].entry_id

    # ---- Unknown incoming type can only enter after explicit source fill-in.
    doc_unknown = MeasurementDocument(
        document_id="ORIG-UNKNOWN-0003",
        device_id="S4",
        shape="future_unknown_shape",
        value=7,
        unit="格",
        report="未知来件：7 格，无定义无来源",
        batch_id="BATCH-UNKNOWN",
        version="v1",
    )
    entry_unknown = ledger.submit_document(doc_unknown)
    ledger.replay_batch("BATCH-UNKNOWN")
    unknown_def = DeviceDefinition(
        definition_id="DEV-FUTURE-GE",
        version="v1",
        shape="future_unknown_shape",
        recording_unit="格",
        factor_to_base=2.0,
        base_unit="标准格基准",
        signer="future-authority",
        signed_at="2026-12-12T03:00:00+00:00",
        label="补齐来源后签发的未知来件定义",
    ).signed_copy(signer, signed_at="2026-12-12T03:00:00+00:00")
    entry_unknown_admitted = ledger.supplement_source(
        entry_unknown.entry_id, definition=unknown_def, actor="reviewer-63129"
    )

    world = StoryWorld(
        ledger=ledger,
        signer=signer,
        csv_path=csv_path,
        old_def=old_def,
        new_def=new_def,
        half_change=half_change,
        registry_version_after_abort=registry_version_after_abort,
        doc_old=doc_old,
        entry_old=entry_old,
        output_old=output_old,
        doc_signed=doc_signed,
        entry_signed=entry_signed,
        output_signed=output_signed,
        doc_unsourced=doc_unsourced,
        entry_unsourced=entry_unsourced,
        replay_report=replay_report,
        reopened=reopened,
        output_reopened=output_reopened,
        doc_unknown=doc_unknown,
        entry_unknown=entry_unknown,
        entry_unknown_admitted=entry_unknown_admitted,
        unknown_def=unknown_def,
        thread_outputs=tuple(parallel_outputs),
    )
    world.facts = collect_facts(world)
    return world


def collect_facts(world: StoryWorld) -> dict[str, Any]:
    ledger = world.ledger
    reopened_entry = world.reopened[0]
    return {
        "old_raw_triple": world.entry_old.raw_triple(),
        "old_report": world.entry_old.report,
        "old_finished": world.output_old.finished_value,
        "old_binding_version": world.output_old.conversion.registry_version,
        "signed_status": world.entry_signed.status.value,
        "signed_raw_triple": world.entry_signed.raw_triple(),
        "signed_finished": world.entry_signed.finished_value,
        "signed_binding": world.entry_signed.conversion.to_dict(),
        "signed_signing": world.output_signed.signing.to_dict(),
        "unsourced_status": world.entry_unsourced.status.value,
        "unsourced_reason": world.entry_unsourced.reason,
        "unsourced_raw_triple": world.entry_unsourced.raw_triple(),
        "unsourced_conversion": world.entry_unsourced.conversion,
        "replay_total": world.replay_report.total,
        "replay_duplicates": len(world.replay_report.duplicates),
        "registry_current_after_abort": world.registry_version_after_abort,
        "registry_current_final": ledger.registry.current_version_id,
        "half_rule_active_after_abort": ledger.registry.version_by_id(
            world.registry_version_after_abort
        ).rule_for("半度")
        is not None,
        "half_change_status": world.half_change.status,
        "csv_text": world.csv_path.read_text(encoding="utf-8"),
        "reopened_triple": reopened_entry.raw_triple(),
        "reopened_status": reopened_entry.status.value,
        "reopened_finished": world.output_reopened.finished_value,
        "reopened_binding_version": world.output_reopened.conversion.registry_version,
        "signed_still_5_after_abort": world.entry_signed.finished_value,
        "unknown_before_status": world.entry_unknown.status.value,
        "unknown_after_status": world.entry_unknown_admitted.status.value,
        "unknown_after_finished": world.entry_unknown_admitted.finished_value,
        "counts": ledger.counts(),
        "parallel": [
            {
                "batch": output.batch_id,
                "device": output.device_id,
                "raw": [output.raw_value, output.raw_unit],
                "finished": [output.finished_value, output.finished_unit],
                "conversion": output.conversion.description
                if output.conversion
                else None,
                "version": output.conversion.registry_version
                if output.conversion
                else None,
                "definition": output.signing.definition_id if output.signing else None,
                "signature": output.signing.signature if output.signing else None,
            }
            for output in world.thread_outputs
        ],
    }


def verify_story(world: StoryWorld) -> None:
    """Assert every requirement clause against the built story world."""

    f = world.facts
    assert f["old_raw_triple"] == ("S1", 10, "摄氏"), f["old_raw_triple"]
    assert f["old_report"] == world.doc_old.report
    assert f["old_finished"] == 10
    assert f["signed_status"] == EntryStatus.WAREHOUSED.value
    assert f["signed_raw_triple"] == ("S2", 10, "半度")
    assert f["signed_finished"] == 5, f["signed_finished"]
    assert f["signed_binding"]["factor"] == 0.5
    assert f["signed_signing"]["definition_id"] == "DEV-NEW-HALF"
    assert f["signed_signing"]["signature"] == world.new_def.signature
    assert f["unsourced_status"] == EntryStatus.PENDING_REVIEW.value
    assert f["unsourced_reason"] == "missing_source"
    assert f["unsourced_raw_triple"] == ("S3", 10, "半度")
    assert f["unsourced_conversion"] is None
    assert f["replay_total"] == 2
    assert f["replay_duplicates"] == 2
    assert f["half_change_status"] == "aborted"
    assert f["half_rule_active_after_abort"] is False
    assert f["registry_current_after_abort"] == "reg-v1"
    assert f["csv_text"] == "设备号,原量,原单位\nS1,10,摄氏\n", repr(f["csv_text"])
    assert f["reopened_triple"] == ("S1", 10, "摄氏")
    assert f["reopened_status"] == EntryStatus.REOPENED.value
    assert f["reopened_finished"] == 10
    assert f["reopened_binding_version"] == "reg-v1"
    assert f["signed_still_5_after_abort"] == 5
    assert f["unknown_before_status"] == EntryStatus.PENDING_REVIEW.value
    assert f["unknown_after_status"] == EntryStatus.WAREHOUSED.value
    assert f["unknown_after_finished"] == 14
    assert f["counts"]["entries"] == f["counts"]["documents"]
    assert f["counts"]["pending"] == 1  # the sourceless S3 row remains 待核
    assert f["counts"]["published"] == 1
    assert f["counts"]["reopened"] == 1
    assert f["counts"]["outputs"] == 5


def run_story(verbose: bool = True) -> StoryWorld:
    world = build_story()
    verify_story(world)
    if verbose:
        print(format_report(world))  # noqa: T201 - scenario report is the CLI output
    return world


def format_report(world: StoryWorld) -> str:
    f = world.facts
    lines = [
        "=== GSB1109-PERSONAL-63129 设备测量批恢复场景 ===",
        f"旧条目 S1 原始三元组: {f['old_raw_triple']}  原报告可读: {bool(f['old_report'])}  成品: {f['old_finished']}",
        f"新签名条 S2: 状态={f['signed_status']} 原字段={f['signed_raw_triple']} 成品={f['signed_finished']} "
        f"转换={f['signed_binding']['description']} 登记版本={f['signed_binding']['registry_version']}",
        f"新签名签发: {f['signed_signing']['definition_id']}@{f['signed_signing']['definition_version']} "
        f"签名={f['signed_signing']['signature'][:16]}...",
        f"无来源条 S3: 状态={f['unsourced_status']} 原因={f['unsourced_reason']} 原字段保住={f['unsourced_raw_triple']} "
        f"转换={f['unsourced_conversion']}",
        f"整批重放: 处理 {f['replay_total']} 条, 幂等重复 {f['replay_duplicates']} 条",
        f"并行出件: {[(item['batch'], item['finished'], item['conversion'], item['version']) for item in f['parallel']]}",
        f"转换变更中止: change={f['half_change_status']} 当前版本={f['registry_current_after_abort']} "
        f"半度规则仍活动={f['half_rule_active_after_abort']}",
        f"旧归档 CSV:\n{f['csv_text']}".rstrip(),
        f"CSV 重开原行: {f['reopened_triple']} 状态={f['reopened_status']} 成品={f['reopened_finished']} "
        f"采用版本={f['reopened_binding_version']}",
        f"中止后已签新条仍为 {f['signed_still_5_after_abort']}（未被重解释）",
        f"未知来件 S4: 补齐前={f['unknown_before_status']} 补齐来源后={f['unknown_after_status']} 成品={f['unknown_after_finished']}",
        f"台账计数: {f['counts']}",
        "=== 全部恢复不变量校验通过 ===",
    ]
    return "\n".join(lines)
