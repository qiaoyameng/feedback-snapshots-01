#  Copyright 2018-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain a
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""End-to-end crash recovery tests at the required 20-source / 200k scale."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cloudevents.core.base import BaseCloudEvent
from cloudevents.settlement.engine import SettlementEngine
from cloudevents.settlement.events import make_event
from cloudevents.settlement.exceptions import (
    ReceiptsPendingError,
    SettlementIncompleteError,
)
from cloudevents.settlement.inbox import EventInbox
from cloudevents.settlement.model import Manifest

SOURCES = 20
PER_SOURCE = 10_000
TOTAL_EVENTS = SOURCES * PER_SOURCE
DAY = "2026-12-08"
SECRET = b"recovery-secret"
FIXED_TS = datetime(2026, 12, 9, 0, 30, tzinfo=timezone.utc)
INGEST_CHUNK = 5_000


class Interrupted(RuntimeError):
    """Raised by the failure hook to simulate a process crash."""


def _source_name(index: int) -> str:
    return f"source-{index:02d}"


def _iter_volume(
    limit: Callable[[str, int], bool] | None = None,
) -> Iterator[BaseCloudEvent]:
    for index in range(SOURCES):
        source = _source_name(index)
        for seq in range(1, PER_SOURCE + 1):
            if limit is not None and not limit(source, seq):
                continue
            yield make_event(
                source,
                seq,
                DAY,
                key=f"{source}-k{seq}",
                qty=(seq % 5) + 1,
                when=FIXED_TS,
            )


def _iter_late_batch() -> Iterator[BaseCloudEvent]:
    source = _source_name(3)
    for seq in range(PER_SOURCE + 1, PER_SOURCE + 51):
        yield make_event(
            source,
            seq,
            DAY,
            key=f"{source}-k{seq}",
            qty=2,
            event_id=f"{source}-{seq}-late",
            when=FIXED_TS,
        )
    yield make_event(
        source,
        7,
        DAY,
        key=f"{source}-k7",
        qty=99,
        rev=1,
        event_id=f"{source}-7-rev1",
        when=FIXED_TS,
    )


def _ingest(inbox: EventInbox, generator: Iterator[BaseCloudEvent]) -> int:
    created = 0
    chunk: list[BaseCloudEvent] = []
    for event in generator:
        chunk.append(event)
        if len(chunk) == INGEST_CHUNK:
            created += inbox.ingest_batch(chunk)
            chunk.clear()
    if chunk:
        created += inbox.ingest_batch(chunk)
    return created


@pytest.fixture()
def expected_counts() -> dict[str, int]:
    return {_source_name(index): PER_SOURCE for index in range(SOURCES)}


def _open(tmp_path: Path, name: str) -> EventInbox:
    return EventInbox(tmp_path / f"{name}.db", clock=lambda: FIXED_TS)


def _engine(
    inbox: EventInbox,
    tmp_path: Path,
    name: str,
    hook: Callable[[str], None] | None = None,
) -> SettlementEngine:
    return SettlementEngine(
        inbox,
        tmp_path / f"archive-{name}",
        SECRET,
        clock=lambda: FIXED_TS,
        failure_hook=hook,
    )


def _comparable(manifest: Manifest) -> dict[str, object]:
    return {
        "valid_count": manifest.valid_count,
        "revision_count": manifest.revision_count,
        "duplicate_skips": manifest.duplicate_skips,
        "statistics": manifest.statistics,
        "sources": sorted(
            (item.source, item.first_seq, item.last_seq) for item in manifest.sources
        ),
        "gaps": sorted(
            (item.source, item.first_seq, item.last_seq) for item in manifest.gaps
        ),
        "event_digest": manifest.event_digest,
    }


def test_clean_baseline(tmp_path: Path, expected_counts: dict[str, int]) -> None:
    inbox = _open(tmp_path, "baseline")
    assert _ingest(inbox, _iter_volume()) == TOTAL_EVENTS
    assert inbox.total_events(DAY) == TOTAL_EVENTS
    manifest = _engine(inbox, tmp_path, "baseline").settle(DAY, expected_counts)
    assert manifest.valid_count == TOTAL_EVENTS
    assert manifest.gaps == ()
    assert _engine(inbox, tmp_path, "baseline").reopen(DAY).verified
    inbox.close()


def test_under_delivery_interrupt_matches_clean_replay(
    tmp_path: Path, expected_counts: dict[str, int]
) -> None:
    withheld_source = _source_name(7)

    def present(source: str, seq: int) -> bool:
        return source != withheld_source or seq <= PER_SOURCE - 200

    inbox = _open(tmp_path, "gap")
    _ingest(inbox, _iter_volume(present))

    def crash_after_replay(stage: str) -> None:
        if stage == "after_replay":
            raise Interrupted("crash before acknowledgements")

    engine = _engine(inbox, tmp_path, "gap", crash_after_replay)
    with pytest.raises(Interrupted):
        engine.settle(DAY, expected_counts)
    assert engine.list_versions(DAY) == []

    engine = _engine(inbox, tmp_path, "gap")
    with pytest.raises(SettlementIncompleteError) as exc:
        engine.settle(DAY, expected_counts)
    assert exc.value.gaps[0].source == withheld_source
    assert exc.value.gaps[0].missing == 200

    def missing_slice() -> Iterator[BaseCloudEvent]:
        for seq in range(PER_SOURCE - 199, PER_SOURCE + 1):
            yield make_event(
                withheld_source,
                seq,
                DAY,
                key=f"{withheld_source}-k{seq}",
                qty=(seq % 5) + 1,
                when=FIXED_TS,
            )

    _ingest(inbox, missing_slice())
    engine = _engine(inbox, tmp_path, "gap")
    recovered = engine.settle(DAY, expected_counts)

    baseline_inbox = _open(tmp_path, "gap-base")
    _ingest(baseline_inbox, _iter_volume())
    baseline = _engine(baseline_inbox, tmp_path, "gap-base").settle(
        DAY, expected_counts
    )

    assert _comparable(recovered) == _comparable(baseline)
    assert engine.reopen(DAY).verified
    inbox.close()
    baseline_inbox.close()


def test_delayed_receipts_after_publish_matches_clean_replay(
    tmp_path: Path, expected_counts: dict[str, int]
) -> None:
    delayed_source = _source_name(12)
    inbox = _open(tmp_path, "receipts")
    _ingest(inbox, _iter_volume())

    def crash_after_ack(stage: str) -> None:
        if stage == "after_ack":
            raise Interrupted("crash with delayed receipts")

    inbox.set_ack_gate(lambda record: record.source != delayed_source)
    engine = _engine(inbox, tmp_path, "receipts", crash_after_ack)
    with pytest.raises(Interrupted):
        engine.settle(DAY, expected_counts)
    assert engine.list_versions(DAY) == []
    assert inbox.unacked_sources(DAY) == {delayed_source: PER_SOURCE}

    engine = _engine(inbox, tmp_path, "receipts")
    with pytest.raises(ReceiptsPendingError) as exc:
        engine.settle(DAY, expected_counts)
    assert exc.value.pending == {delayed_source: PER_SOURCE}

    inbox.set_ack_gate(None)
    engine = _engine(inbox, tmp_path, "receipts")
    recovered = engine.settle(DAY, expected_counts)

    baseline_inbox = _open(tmp_path, "receipts-base")
    _ingest(baseline_inbox, _iter_volume())
    baseline = _engine(baseline_inbox, tmp_path, "receipts-base").settle(
        DAY, expected_counts
    )

    assert _comparable(recovered) == _comparable(baseline)
    receipts = {item.source: item for item in recovered.receipts}
    assert receipts[delayed_source].acked_count == PER_SOURCE
    assert receipts[delayed_source].high_watermark == PER_SOURCE
    assert engine.reopen(DAY).verified
    inbox.close()
    baseline_inbox.close()


def test_adjacent_versions_interrupted_then_chain_verifies(
    tmp_path: Path, expected_counts: dict[str, int]
) -> None:
    inbox = _open(tmp_path, "versions")
    _ingest(inbox, _iter_volume())

    def crash_before_write(stage: str) -> None:
        if stage == "before_manifest_write":
            raise Interrupted("crash before v1 file landed")

    engine = _engine(inbox, tmp_path, "versions", crash_before_write)
    with pytest.raises(Interrupted):
        engine.settle(DAY, expected_counts)
    assert engine.list_versions(DAY) == []

    engine = _engine(inbox, tmp_path, "versions")
    version_one = engine.settle(DAY, expected_counts)
    assert version_one.version == 1

    _ingest(inbox, _iter_late_batch())
    extended_expected = dict(expected_counts)
    extended_expected[_source_name(3)] = PER_SOURCE + 50

    def crash_v2_replay(stage: str) -> None:
        if stage == "after_replay":
            raise Interrupted("crash during v2 replay")

    engine = _engine(inbox, tmp_path, "versions", crash_v2_replay)
    with pytest.raises(Interrupted):
        engine.settle(DAY, extended_expected)
    assert engine.list_versions(DAY) == [1]

    engine = _engine(inbox, tmp_path, "versions")
    version_two = engine.settle(DAY, extended_expected)
    assert version_two.version == 2
    assert version_two.previous_manifest_digest == version_one.digest()
    assert version_two.based_on_version is None

    reopened_one = engine.reopen(DAY, version=1)
    reopened_two = engine.reopen(DAY, version=2)
    assert reopened_one.verified and reopened_two.verified
    assert reopened_two.chain_valid

    clean_inbox = _open(tmp_path, "versions-base")
    _ingest(clean_inbox, _iter_volume())
    _ingest(clean_inbox, _iter_late_batch())
    clean = _engine(clean_inbox, tmp_path, "versions-base").settle(
        DAY, extended_expected
    )
    assert _comparable(version_two) == _comparable(clean)
    inbox.close()
    clean_inbox.close()


def test_narrow_patch_reads_under_one_tenth_and_keeps_signed_stats(
    tmp_path: Path, expected_counts: dict[str, int]
) -> None:
    inbox = _open(tmp_path, "patch")
    _ingest(inbox, _iter_volume())
    engine = _engine(inbox, tmp_path, "patch")
    version_one = engine.settle(DAY, expected_counts)

    _ingest(inbox, _iter_late_batch())
    full_volume_size = inbox.total_events(DAY)

    inbox.reset_read_counter()
    patched = engine.patch(DAY, _source_name(3), PER_SOURCE + 1, PER_SOURCE + 50)
    actual_reads = inbox.reads

    assert actual_reads == 50
    assert actual_reads < full_volume_size / 10

    assert patched.version == 2
    assert patched.based_on_version == 1
    assert patched.carried_statistics == version_one.statistics

    old_ranges = {item.source: item for item in version_one.sources}
    new_ranges = {item.source: item for item in patched.sources}
    for source, old_range in old_ranges.items():
        if source != _source_name(3):
            assert new_ranges[source] == old_range
    assert new_ranges[_source_name(3)].last_seq == PER_SOURCE + 50

    reopened = engine.reopen(DAY)
    assert reopened.verified and reopened.chain_valid
    inbox.close()
