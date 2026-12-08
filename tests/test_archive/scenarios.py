#  Copyright 2026-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Archive regression scenarios.

Every scenario is a plain function over a directory so the same logic backs
both the pytest wrappers and the standalone terminal runner.
"""

from __future__ import annotations

import json
from pathlib import Path

from _helpers import (
    CRASHER,
    MEMLOAD,
    RecordSpec,
    assert_roundtrip_order,
    binary_wire,
    crash_batch,
    every_chunk_plan,
    external_wire,
    fixed_chunks,
    lcg_chunks,
    multibyte_cuts,
    near_limit_wire,
    over_limit_wire,
    run_driver,
    sdk_wire,
)
from journal import (
    CLOSED_SUFFIX,
    MAX_RECORD_BYTES,
    OPEN_SUFFIX,
    QUARANTINE_SUFFIX,
    CorruptRecordError,
    Journal,
    RecordTooLargeError,
    split_frames,
)

MEMORY_LIMIT_GROWTH_KIB = 32 * 1024
SCALE_SMALL = 20_000
SCALE_LARGE = 200_000


def mixed_batch() -> list[RecordSpec]:
    chinese = "夜间归档：一行一个结构化 CloudEvent，中文与 emoji 🎉 混排。"
    return [
        sdk_wire(0, "short normal line"),
        sdk_wire(1, {"msg": chinese, "seq": 1}),
        external_wire(2, {"msg": chinese, "seq": 2}),
        external_wire(3, {"msg": chinese, "seq": 3}, crlf=True),
        binary_wire(4, bytes(range(256))),
        near_limit_wire(5),
        external_wire(6, {"msg": chinese, "seq": 6}, crlf=True),
        binary_wire(7, b"\x00\xff\x10" * 200),
        sdk_wire(8, {"nested": {"deep": [1, True, None, "末"]}}),
        sdk_wire(9, None),
        external_wire(10, {"msg": chinese, "seq": 10}),
        sdk_wire(11, "tail short line"),
    ]


def scenario_same_bytes_many_chunkings(root: Path) -> None:
    """The identical byte stream must survive every cut distribution."""
    specs = mixed_batch()
    blob = b"".join(spec.framed for spec in specs)
    for plan_name, chunks in every_chunk_plan(blob).items():
        volume = root / plan_name
        journal = Journal(volume, segment_record_limit=3)
        acknowledged = journal.ingest(iter(chunks))
        journal.close()
        assert acknowledged == len(specs), plan_name
        assert_roundtrip_order(volume, specs)


def scenario_multibyte_and_crlf_cuts(root: Path) -> None:
    """Cuts land inside multibyte sequences and between CR and LF."""
    spec = external_wire(0, {"city": "西安🎉", "note": "原始 UTF-8 字节"})
    for plan_name, chunks in {
        "multibyte": multibyte_cuts(spec.framed),
        "one-byte": fixed_chunks(spec.framed, 1),
        "lcg": lcg_chunks(spec.framed, seed=42),
    }.items():
        volume = root / plan_name
        journal = Journal(volume)
        assert journal.ingest(iter(chunks)) == 1
        journal.close()
        stored = next(Journal(volume, read_only=True).read_all())
        spec.matches(stored)

    crlf_spec = external_wire(1, {"city": "上海"}, crlf=True)
    frames, partial = split_frames(crlf_spec.framed)
    assert partial == b"" and len(frames) == 1
    # Split the stream precisely between CR and LF, then across both bytes.
    cut = crlf_spec.framed.index(b"\r\n")
    halves = [crlf_spec.framed[: cut + 1], crlf_spec.framed[cut + 1 :]]
    volume = root / "crlf-split"
    journal = Journal(volume)
    assert journal.ingest(iter(halves)) == 1
    journal.close()
    crlf_spec.matches(next(Journal(volume, read_only=True).read_all()))


def scenario_closed_json_without_delimiter(root: Path) -> None:
    """A closed JSON object lacking its LF is never acknowledged or exposed."""
    good = sdk_wire(0, "acknowledged")
    dangling = external_wire(1, {"msg": "已闭合但没有分隔符"})
    stream = good.framed + dangling.wire  # note: no trailing LF

    journal = Journal(root)
    # Fragment the tail so the final chunk ends on the closing brace.
    acknowledged = journal.ingest(iter(fixed_chunks(stream, 13)))
    assert acknowledged == 1
    journal.close()

    events = list(Journal(root, read_only=True).read_all())
    assert len(events) == 1
    good.matches(events[0])
    assert Journal(root, read_only=True).audit() == []
    # The undelimited bytes never reached the sealed volume.
    sealed = Journal(root, read_only=True).sealed_segments()
    assert len(sealed) == 1
    assert sealed[0].record_count == 1
    on_disk = sealed[0].path.read_bytes()
    assert dangling.wire not in on_disk
    assert on_disk.endswith(b"\n")


def scenario_truncation_and_retry(root: Path) -> None:
    """A truncated delivery retries only the un-acked tail, in order.

    The cut lands inside a multibyte record body.  The sender can only retry
    whole frames, so it re-sends from the last acknowledged record boundary;
    the partial record itself is never acknowledged.
    """
    specs = mixed_batch()
    full = b"".join(spec.framed for spec in specs)
    cut_at = full.index(b"\xe5")  # first raw UTF-8 continuation lead byte
    prefix = full[:cut_at]
    complete_in_prefix, partial = split_frames(prefix)
    assert partial  # the cut really landed mid-record
    acked_boundary = len(complete_in_prefix)
    assert 0 < acked_boundary < len(specs)

    first = root / "first"
    journal = Journal(first, segment_record_limit=4)
    acked_first = journal.ingest(iter(lcg_chunks(prefix, seed=7)))
    journal.close()
    assert acked_first == acked_boundary

    # Retransmission restarts at the first unacknowledged record, re-cut with
    # a different distribution so the frame reassembler is exercised anew.
    remainder = b"".join(spec.framed for spec in specs[acked_boundary:])
    retry = root / "retry"
    journal = Journal(retry, segment_record_limit=4)
    journal.ingest(iter(lcg_chunks(prefix, seed=7)))
    acked_retry = journal.ingest(iter(lcg_chunks(remainder, seed=99)))
    journal.close()
    assert acked_first + acked_retry == len(specs)

    assert_roundtrip_order(retry, specs)


def scenario_kill_between_save_and_confirm(root: Path) -> dict[str, object]:
    """Hard process exit after fsync but before the confirm-close rename."""
    written = root / "volume"
    result = run_driver(CRASHER, "write", str(written), "--segment-limit", "5")
    assert result.returncode == 0, result.stderr

    # Reopening runs recovery: the saved-but-unconfirmed .open volume is moved
    # to quarantine before any official read can see it.  A writable handle is
    # required to perform the quarantine rename.
    journal = Journal(written)
    assert list(journal.read_all()) == []
    assert journal.sealed_segments() == []
    journal.close()  # closing an empty active segment removes it cleanly

    leftovers = sorted(path.name for path in written.iterdir())
    assert any(name.endswith(QUARANTINE_SUFFIX) for name in leftovers)
    assert not any(name.endswith(OPEN_SUFFIX) for name in leftovers)
    assert not any(name.endswith(CLOSED_SUFFIX) for name in leftovers)

    # Reopen and retry the whole batch through the chunked ingress.
    result = run_driver(CRASHER, "retry", str(written), "--segment-limit", "5")
    assert result.returncode == 0, result.stderr
    assert "acknowledged=12" in result.stdout

    reopened = Journal(written, read_only=True)
    events = list(reopened.read_all())
    specs = crash_batch()
    assert len(events) == len(specs)
    for event, spec in zip(events, specs):
        spec.matches(event)
    assert reopened.audit() == []
    # Quarantined salvage remains on disk but stays invisible to the entry.
    assert any(
        path.name.endswith(QUARANTINE_SUFFIX) for path in written.iterdir()
    )
    assert not any(
        path.name.endswith(OPEN_SUFFIX) for path in written.iterdir()
    )
    return {"records": len(events), "quarantined": leftovers}


def scenario_earlier_volume_independent(root: Path) -> None:
    """Each sealed volume reads on its own, regardless of later volumes."""
    first_specs = [sdk_wire(0, "volume one"), sdk_wire(1, {"v": 1})]
    second_specs = [
        external_wire(2, {"v": 2, "note": "第二卷原始 UTF-8"}),
        near_limit_wire(3),
        binary_wire(4, b"independence"),
    ]

    journal = Journal(root, segment_record_limit=2)
    for spec in first_specs + second_specs:
        journal.ingest([spec.framed])
    journal.close()

    refs = Journal(root, read_only=True).sealed_segments()
    assert [ref.record_count for ref in refs] == [2, 2, 1]

    earliest = Journal(root, read_only=True).read_segment(refs[0].path)
    for event, spec in zip(earliest, first_specs):
        spec.matches(event)

    # A fresh handle pointing only at the first file still parses it alone.
    solo = list(Journal(root, read_only=True).read_segment(refs[0].path))
    assert len(solo) == 2
    assert Journal(root, read_only=True).audit() == []


def scenario_record_size_cap(root: Path) -> None:
    """Legal large bodies are kept; the cap cannot be grown past."""
    exact = near_limit_wire(0)
    assert len(exact.framed) == MAX_RECORD_BYTES
    oversized = over_limit_wire(1)
    assert len(oversized.framed) > MAX_RECORD_BYTES

    accepted = root / "accepted"
    journal = Journal(accepted)
    journal.ingest([sdk_wire(2, "normal").framed])
    assert journal.ingest([exact.framed]) == 1
    journal.ingest([sdk_wire(3, "normal again").framed])
    journal.close()
    events = list(Journal(accepted, read_only=True).read_all())
    assert len(events) == 3
    exact.matches(events[1])

    rejected = root / "rejected"
    journal = Journal(rejected)
    before = journal._active_path.stat().st_size  # noqa: SLF001
    try:
        journal.ingest([oversized.framed])
    except RecordTooLargeError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("oversized frame was accepted")
    after = journal._active_path.stat().st_size  # noqa: SLF001
    assert before == after
    journal.close()
    assert list(Journal(rejected, read_only=True).read_all()) == []

    # A valid object that becomes oversized as binary data_base64 is also cut.
    big_binary = binary_wire(4, b"q" * (MAX_RECORD_BYTES // 4 * 3))
    assert len(big_binary.framed) > MAX_RECORD_BYTES
    with Journal(root / "bin") as journal:
        try:
            journal.stage_frame(big_binary.wire)
        except RecordTooLargeError:
            pass
        else:  # pragma: no cover - defensive
            raise AssertionError("oversized binary frame was accepted")

    # Garbage frames are rejected rather than archived.
    with Journal(root / "bad") as journal:
        try:
            journal.stage_frame(b"{not valid json")
        except CorruptRecordError:
            pass
        else:  # pragma: no cover - defensive
            raise AssertionError("corrupt frame was accepted")


def _run_memload(root: Path, count: int) -> dict[str, int]:
    result = run_driver(MEMLOAD, str(root), str(count))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def scenario_memory_scale(root: Path) -> dict[str, object]:
    """20k -> 200k lines with identical distribution; RSS grows <= 32 MiB."""
    small = _run_memload(root / "small", SCALE_SMALL)
    large = _run_memload(root / "large", SCALE_LARGE)

    expected_large_records = SCALE_LARGE + large["large"]
    expected_small_records = SCALE_SMALL + small["large"]
    assert small["written"] == expected_small_records
    assert large["written"] == expected_large_records
    assert small["readback"] == expected_small_records
    assert large["readback"] == expected_large_records
    assert large["segments"] >= 1

    rss_growth = large["maxrss_kb"] - small["maxrss_kb"]
    heap_growth = large["peak_py_kb"] - small["peak_py_kb"]
    assert rss_growth <= MEMORY_LIMIT_GROWTH_KIB, (
        f"RSS grew {rss_growth} KiB from {SCALE_SMALL} to {SCALE_LARGE} lines, "
        f"limit is {MEMORY_LIMIT_GROWTH_KIB} KiB"
    )
    return {
        "small": small,
        "large": large,
        "rss_growth_kib": rss_growth,
        "heap_growth_kib": heap_growth,
        "limit_kib": MEMORY_LIMIT_GROWTH_KIB,
    }


SCENARIOS = {
    "chunkings": scenario_same_bytes_many_chunkings,
    "utf8-crlf": scenario_multibyte_and_crlf_cuts,
    "no-delimiter": scenario_closed_json_without_delimiter,
    "truncation-retry": scenario_truncation_and_retry,
    "crash-reopen": scenario_kill_between_save_and_confirm,
    "independent-volumes": scenario_earlier_volume_independent,
    "record-cap": scenario_record_size_cap,
    "memory-scale": scenario_memory_scale,
}
