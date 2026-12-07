"""Acceptance checks for GSB1109-PERSONAL-62879.

These tests drive the exact scenario from the task statement:

* a local short CSV with two ordinary rows and one row containing an embedded
  quoted newline (plus trailing rows that live in a later byte interval);
* the first reception stops after the long row is ingested by the business
  sink but before its confirmation is durable, while worker threads have
  already fetched the later interval;
* reopening the ledger shows the same original record ranges and confirmation
  state, the long row is counted once, and the genuinely unconfirmed trailing
  records are handed over in true order;
* a second run switches the partition version of the same path during
  recovery: old range evidence cannot confirm the new version and the published
  old ledger stays traceable;
* every actual fsspec byte-range read, the resulting order and the parsed
  content are audited;
* the ordinary single-threaded entry keeps working.

Run with::

    .venv/bin/python -m pytest fsspec/tests/test_csv_resume.py -v -s
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

import fsspec
from fsspec.csv_resume import (
    CSVRecordFramer,
    InMemoryCSVTable,
    LedgerStore,
    LedgerVersionError,
    ReadRangeRecorder,
    ReceptionStopped,
    RecordingFileSystem,
    ResumableCSVImporter,
    owner_interval,
    plan_intervals,
    read_csv_records,
)

TASK_ID = "GSB1109-PERSONAL-62879"
VERSION_V1 = "partition-v1"
VERSION_V2 = "partition-v2"
LONG_SEQ = 2


def build_core_csv(path: Path) -> bytes:
    """Two ordinary rows, one quoted row with an in-quote newline, two more."""

    rows = [
        "1,alpha,普通一行",
        "2,beta,ordinary-two",
        '3,"long line\nwith ""quoted"" newline and 换行",tail',
        "4,gamma,后一段记录",
        "5,delta,last-row",
    ]
    data = "\r\n".join(rows).encode("utf-8") + b"\r\n"
    path.write_bytes(data)
    return data


CORE_FIELDS = [
    ["1", "alpha", "普通一行"],
    ["2", "beta", "ordinary-two"],
    ["3", 'long line\nwith "quoted" newline and 换行', "tail"],
    ["4", "gamma", "后一段记录"],
    ["5", "delta", "last-row"],
]


def build_v2_csv(path: Path) -> bytes:
    """New partition version content at the same path (LF endings)."""

    rows = [
        "v2-1,新分区,first",
        'v2-2,"quoted\nsecond line",值',
        "v2-3,end,完成",
    ]
    data = "\n".join(rows).encode("utf-8") + b"\n"
    path.write_bytes(data)
    return data


V2_FIELDS = [
    ["v2-1", "新分区", "first"],
    ["v2-2", "quoted\nsecond line", "值"],
    ["v2-3", "end", "完成"],
]


def _boundary_splits_utf8(data: bytes, bound: int) -> bool:
    return 0 < bound < len(data) and (data[bound] & 0xC0) == 0x80


def _boundary_splits_crlf(data: bytes, bound: int) -> bool:
    return 0 < bound < len(data) and data[bound - 1] == 0x0D and data[bound] == 0x0A


def choose_chunk_size(data: bytes, *, need_crlf_split: bool = False) -> int:
    """Pick a chunk width that deliberately cuts UTF-8 and/or CRLF edges."""

    for chunk_size in range(4, 96):
        bounds = list(range(chunk_size, len(data), chunk_size))
        utf8_hit = any(_boundary_splits_utf8(data, bound) for bound in bounds)
        crlf_hit = any(_boundary_splits_crlf(data, bound) for bound in bounds)
        if utf8_hit and (crlf_hit or not need_crlf_split):
            return chunk_size
    raise AssertionError("could not find a chunk size that splits the encodings")


def print_report(lines: list[str], title: str) -> None:
    bar = "=" * 78
    print(f"\n{bar}\n{TASK_ID} {title}\n{bar}")
    for line in lines:
        print(line)
    print(bar)


def assert_exact_range_log(
    recorder: ReadRangeRecorder,
    path: str,
    expected_intervals: list[tuple[int, int]],
) -> None:
    reads = recorder.ranges_for(path)
    actual = [(entry.start, entry.end) for entry in reads]
    assert actual == list(expected_intervals), (
        f"range order/count mismatch:\n actual={actual}\n expected={expected_intervals}"
    )
    assert len(reads) == len(expected_intervals)
    assert all(entry.done for entry in reads)
    assert all(entry.start is not None and entry.end is not None for entry in reads)


def _fresh_file_system(recorder: ReadRangeRecorder) -> RecordingFileSystem:
    return RecordingFileSystem(fsspec.filesystem("file"), recorder)


def _snapshot_ranges(snapshot: dict[str, Any]) -> dict[int, tuple[int, int, int, int]]:
    return {
        int(seq): (
            entry["start"],
            entry["end"],
            entry["interval_start"],
            entry["interval_end"],
        )
        for seq, entry in snapshot["records"].items()
    }


# ---------------------------------------------------------------------------
# Pure framing / single-thread entry checks
# ---------------------------------------------------------------------------


def test_framer_reassembles_chunks_cut_at_every_boundary(tmp_path: Path) -> None:
    csv_path = tmp_path / "split.csv"
    data = build_core_csv(csv_path)
    chunk_size = choose_chunk_size(data, need_crlf_split=True)
    intervals = plan_intervals(len(data), chunk_size)

    whole = CSVRecordFramer()
    expected_spans = whole.feed(data, 0) + whole.finish()

    chunked = CSVRecordFramer()
    chunked_spans = []
    for start, end in intervals:
        chunked_spans.extend(chunked.feed(data[start:end], start))
    chunked_spans.extend(chunked.finish())

    assert [(span.start, span.end) for span in chunked_spans] == [
        (span.start, span.end) for span in expected_spans
    ]
    assert [span.raw for span in chunked_spans] == [span.raw for span in expected_spans]
    assert len(chunked_spans) == len(CORE_FIELDS)

    bounds = list(range(chunk_size, len(data), chunk_size))
    utf8_bounds = [b for b in bounds if _boundary_splits_utf8(data, b)]
    crlf_bounds = [b for b in bounds if _boundary_splits_crlf(data, b)]
    assert utf8_bounds, "fixture must contain a chunk edge inside a UTF-8 sequence"
    assert crlf_bounds, "fixture must contain a chunk edge splitting CRLF"


def test_framer_handles_crlf_cr_and_utf8_split_across_feeds() -> None:
    from fsspec.csv_resume import FramedSpan, parse_record_fields

    framer = CSVRecordFramer()
    assert framer.feed(b"a,b\r", 0) == []
    spans = framer.feed(b"\nc,d\r\n", 4)
    assert spans == [
        FramedSpan(0, 5, b"a,b\r\n"),
        FramedSpan(5, 10, b"c,d\r\n"),
    ]
    assert parse_record_fields(spans[0].raw) == ["a", "b"]
    assert parse_record_fields(spans[1].raw) == ["c", "d"]
    assert framer.finish() == []

    # A deferred CR followed by a non-LF byte is a bare CR record terminator.
    bare_cr = CSVRecordFramer()
    assert bare_cr.feed(b"x,y\r", 0) == []
    bare_spans = bare_cr.feed(b"z", 4)
    assert bare_spans == [FramedSpan(0, 4, b"x,y\r")]
    assert parse_record_fields(bare_spans[0].raw) == ["x", "y"]

    # A multibyte UTF-8 character cut between feeds reassembles and decodes.
    utf8_framer = CSVRecordFramer()
    assert utf8_framer.feed(b"a,\xe6", 0) == []
    utf8_spans = utf8_framer.feed(b"\x99\xae\r\n", 3)
    assert utf8_spans == [FramedSpan(0, 7, "a,普\r\n".encode())]
    assert parse_record_fields(utf8_spans[0].raw) == ["a", "普"]

    # A newline inside quotes never terminates, even across chunk feeds.
    quoted = CSVRecordFramer()
    first = quoted.feed(b'1,"line1\n', 0)
    assert first == []
    second = quoted.feed(b'line2",x\r\n', len(b'1,"line1\n'))
    assert len(second) == 1
    assert parse_record_fields(second[0].raw) == ["1", "line1\nline2", "x"]


def test_single_thread_entry_matches_concurrent_full_run(tmp_path: Path) -> None:
    csv_path = tmp_path / "plain.csv"
    data = build_core_csv(csv_path)
    chunk_size = choose_chunk_size(data, need_crlf_split=True)

    plain_records = read_csv_records(str(csv_path))
    assert [record.fields for record in plain_records] == CORE_FIELDS
    assert plain_records[0].start == 0
    assert plain_records[-1].end == len(data)
    assert all(
        plain_records[i].end == plain_records[i + 1].start
        for i in range(len(plain_records) - 1)
    )

    sink = InMemoryCSVTable()
    recorder = ReadRangeRecorder()
    importer = ResumableCSVImporter(
        str(csv_path),
        state_dir=tmp_path / "state",
        version="v",
        fs=_fresh_file_system(recorder),
        chunk_size=chunk_size,
        max_workers=4,
    )
    report = importer.run(sink)

    assert not report.stopped
    assert [record.fields for record in report.records] == CORE_FIELDS
    assert [(r.start, r.end) for r in report.records] == [
        (r.start, r.end) for r in plain_records
    ]
    assert report.confirmed_seqs == [0, 1, 2, 3, 4]
    assert len(sink) == len(CORE_FIELDS)
    assert_exact_range_log(
        recorder, str(csv_path), plan_intervals(len(data), chunk_size)
    )
    # The concurrent path really issued ranges from worker threads.
    runner_thread = threading.main_thread().ident
    assert any(entry.thread_id != runner_thread for entry in recorder.reads)
    assert len({entry.thread_id for entry in recorder.reads}) >= 2


# ---------------------------------------------------------------------------
# Scenario 1: stop after long-row ingest before confirm, then reopen
# ---------------------------------------------------------------------------


def run_stop_resume_scenario(workdir: Path) -> dict[str, Any]:
    lines: list[str] = []
    csv_path = workdir / "small_table.csv"
    data = build_core_csv(csv_path)
    chunk_size = choose_chunk_size(data, need_crlf_split=True)
    intervals = plan_intervals(len(data), chunk_size)

    ground = read_csv_records(str(csv_path))
    assert [record.fields for record in ground] == CORE_FIELDS
    long_record = ground[LONG_SEQ]
    later_owner = owner_interval(intervals, ground[LONG_SEQ + 1].start)
    long_owner = owner_interval(intervals, long_record.start)
    bounds = list(range(chunk_size, len(data), chunk_size))
    utf8_bounds = [b for b in bounds if _boundary_splits_utf8(data, b)]
    crlf_bounds = [b for b in bounds if _boundary_splits_crlf(data, b)]

    lines.append(f"file={csv_path} bytes={len(data)} chunk_size={chunk_size}")
    lines.append(f"chunk edges splitting UTF-8: {utf8_bounds}")
    lines.append(f"chunk edges splitting CRLF:  {crlf_bounds}")
    lines.append(f"planned intervals ({len(intervals)}): {intervals}")
    for record in ground:
        owner = owner_interval(intervals, record.start)
        lines.append(
            f"  seq={record.seq} range=[{record.start},{record.end}) "
            f"owner_interval={owner} fields={record.fields!r}"
        )
    lines.append(
        f"long row seq={LONG_SEQ} range={long_record.byte_range} "
        f"owner={long_owner}; later interval for seq={LONG_SEQ + 1}: {later_owner}"
    )

    state_dir = workdir / "ledger-state"
    table = InMemoryCSVTable()
    recorder1 = ReadRangeRecorder()
    importer1 = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V1,
        fs=_fresh_file_system(recorder1),
        chunk_size=chunk_size,
        max_workers=4,
    )

    stop_gate = threading.Event()
    holder: dict[str, Any] = {}
    thread_error: list[BaseException] = []

    def before_confirm(record: Any) -> None:
        if record.seq != LONG_SEQ:
            return
        fetched_later = recorder1.wait_for(
            lambda entry: entry.done and (entry.start, entry.end) == later_owner,
            timeout=15.0,
        )
        assert fetched_later is not None, "the later interval was never fetched"
        lines.append(
            "hook: long row ingested; later interval "
            f"{later_owner} fetched on thread={fetched_later.thread_id} "
            f"(order={fetched_later.order}); stopping before confirm"
        )
        stop_gate.set()
        raise ReceptionStopped("simulated stop after long-row ingest, before confirm")

    def first_run() -> None:
        try:
            holder["report"] = importer1.run(table, before_confirm=before_confirm)
        except BaseException as exc:  # noqa: BLE001 - surfaced to main thread
            thread_error.append(exc)

    first_thread = threading.Thread(target=first_run, name="first-reception")
    first_thread.start()
    assert stop_gate.wait(15.0), "stop hook was never reached"
    first_thread.join(timeout=15.0)
    assert not first_thread.is_alive(), "first reception thread did not stop"
    assert not thread_error, f"first run raised: {thread_error!r}"
    report1 = holder["report"]

    assert report1.stopped is True
    assert report1.delivered_seqs == [0, 1, LONG_SEQ]
    assert report1.confirmed_seqs == [0, 1]
    assert table.ingest_calls == 3
    assert len(table) == 3
    long_rows_after_first = [row for row in table.rows() if row["seq"] == LONG_SEQ]
    assert len(long_rows_after_first) == 1
    assert long_rows_after_first[0]["ingest_count"] == 1

    assert_exact_range_log(recorder1, str(csv_path), intervals)
    later_read = next(
        entry
        for entry in recorder1.ranges_for(str(csv_path))
        if (entry.start, entry.end) == later_owner
    )
    assert later_read.done
    assert later_read.thread_id != first_thread.ident
    lines.append(
        "run1 actual reads (completion order): "
        + ", ".join(
            f"#{entry.order} t={entry.thread_id % 100000} {entry.start}:{entry.end}"
            for entry in recorder1.reads
        )
    )
    lines.append(
        f"run1 result: stopped={report1.stopped} delivered={report1.delivered_seqs} "
        f"confirmed={report1.confirmed_seqs}"
    )

    # Reopen: a brand-new store/ledger view over the same state directory.
    reopened_store = LedgerStore(state_dir)
    reopened_ledger = reopened_store.load(str(csv_path), VERSION_V1)
    snapshot_before = reopened_ledger.snapshot()
    ranges_before = _snapshot_ranges(snapshot_before)
    statuses_before = {
        int(seq): entry["status"] for seq, entry in snapshot_before["records"].items()
    }
    assert statuses_before == {0: "confirmed", 1: "confirmed", LONG_SEQ: "archived"}
    assert ranges_before[LONG_SEQ] == (
        long_record.start,
        long_record.end,
        long_owner[0],
        long_owner[1],
    )
    assert ranges_before[0][0:2] == (ground[0].start, ground[0].end)
    assert ranges_before[1][0:2] == (ground[1].start, ground[1].end)
    lines.append(f"ledger after stop (reopened from disk): statuses={statuses_before}")
    lines.append(f"ledger ranges after stop: {ranges_before}")

    # Reopen reception with a fresh recorder/importer and the same business table.
    recorder2 = ReadRangeRecorder()
    importer2 = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V1,
        fs=_fresh_file_system(recorder2),
        chunk_size=chunk_size,
        max_workers=4,
    )
    report2 = importer2.run(table)

    assert not report2.stopped
    assert report2.skipped_confirmed_seqs == [0, 1]
    assert report2.delivered_seqs == [LONG_SEQ, 3, 4]
    assert report2.confirmed_seqs == [LONG_SEQ, 3, 4]
    assert [record.fields for record in report2.records] == CORE_FIELDS
    assert_exact_range_log(recorder2, str(csv_path), intervals)

    # Business table: every record exactly one stored row, original order; the
    # long row was delivered twice across runs but deduplicated by byte range.
    stored_rows = table.rows()
    assert [row["seq"] for row in stored_rows] == [0, 1, 2, 3, 4]
    assert [row["fields"] for row in stored_rows] == CORE_FIELDS
    assert len(table) == len(CORE_FIELDS)
    assert table.ingest_calls == 6
    long_rows = [row for row in stored_rows if row["seq"] == LONG_SEQ]
    assert len(long_rows) == 1
    assert long_rows[0]["fields"] == CORE_FIELDS[LONG_SEQ]
    assert long_rows[0]["ingest_count"] == 2
    assert long_rows[0]["start"] == long_record.start
    assert long_rows[0]["end"] == long_record.end

    # A third reopen reads the final account straight from disk.
    final_store = LedgerStore(state_dir)
    final_ledger = final_store.load(str(csv_path), VERSION_V1)
    snapshot_after = final_ledger.snapshot()
    ranges_after = _snapshot_ranges(snapshot_after)
    statuses_after = {
        int(seq): entry["status"] for seq, entry in snapshot_after["records"].items()
    }
    assert statuses_after == {
        0: "confirmed",
        1: "confirmed",
        2: "confirmed",
        3: "confirmed",
        4: "confirmed",
    }
    for seq in (0, 1, LONG_SEQ):
        assert ranges_after[seq] == ranges_before[seq], (
            f"original range for seq={seq} changed after reopen"
        )
    for record in ground:
        assert ranges_after[record.seq][0:2] == (record.start, record.end)
        assert ranges_after[record.seq][2:4] == owner_interval(intervals, record.start)

    lines.append(
        f"reopen run2: skipped_confirmed={report2.skipped_confirmed_seqs} "
        f"handed_over={report2.delivered_seqs} confirmed={report2.confirmed_seqs}"
    )
    lines.append(f"run2 actual reads: {[(e.start, e.end) for e in recorder2.reads]}")
    lines.append(
        f"business table unique rows={len(table)} ingest_calls={table.ingest_calls}; "
        f"long row stored once with ingest_count={long_rows[0]['ingest_count']}"
    )
    lines.append(f"ledger ranges after recovery: {ranges_after}")
    lines.append("SCENARIO 1 ASSERTIONS PASSED")
    print_report(lines, "scenario 1: stop at long-row ingest / reopen resume")

    return {
        "chunk_size": chunk_size,
        "intervals": intervals,
        "report1": report1,
        "report2": report2,
        "ranges_before": ranges_before,
        "ranges_after": ranges_after,
        "table": table,
        "recorder1": recorder1,
        "recorder2": recorder2,
        "later_read": later_read,
    }


def test_stop_before_confirm_reopen_resumes_in_order(tmp_path: Path) -> None:
    run_stop_resume_scenario(tmp_path)


# ---------------------------------------------------------------------------
# Scenario 2: same path changes partition version during recovery
# ---------------------------------------------------------------------------


def run_version_switch_scenario(workdir: Path) -> dict[str, Any]:
    lines: list[str] = []
    csv_path = workdir / "partition_table.csv"
    data_v1 = build_core_csv(csv_path)
    chunk_v1 = choose_chunk_size(data_v1, need_crlf_split=True)
    intervals_v1 = plan_intervals(len(data_v1), chunk_v1)
    ground_v1 = read_csv_records(str(csv_path))
    assert [r.fields for r in ground_v1] == CORE_FIELDS

    state_dir = workdir / "ledger-state"
    sink_v1 = InMemoryCSVTable()
    recorder_v1 = ReadRangeRecorder()
    importer_v1 = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V1,
        fs=_fresh_file_system(recorder_v1),
        chunk_size=chunk_v1,
        max_workers=4,
    )
    report_v1 = importer_v1.run(sink_v1)
    assert not report_v1.stopped
    assert report_v1.confirmed_seqs == [0, 1, 2, 3, 4]
    assert_exact_range_log(recorder_v1, str(csv_path), intervals_v1)
    published_copy = importer_v1.ledger.publish()
    ledger_v1_file = importer_v1.ledger.file_path
    v1_ledger_bytes = ledger_v1_file.read_bytes()
    v1_published_bytes = published_copy.read_bytes()
    lines.append(
        f"v1: bytes={len(data_v1)} chunk={chunk_v1} records=5 all confirmed; "
        f"published ledger={ledger_v1_file}"
    )
    lines.append(f"v1 read ranges: {[(e.start, e.end) for e in recorder_v1.reads]}")

    # The same path now serves a new partition version with different bytes.
    data_v2 = build_v2_csv(csv_path)
    assert data_v2 != data_v1
    chunk_v2 = choose_chunk_size(data_v2, need_crlf_split=False)
    intervals_v2 = plan_intervals(len(data_v2), chunk_v2)
    ground_v2 = read_csv_records(str(csv_path))
    assert [r.fields for r in ground_v2] == V2_FIELDS
    lines.append(
        f"version switch at same path: {VERSION_V1}({len(data_v1)}B) -> "
        f"{VERSION_V2}({len(data_v2)}B), chunk={chunk_v2}"
    )

    sink_v2 = InMemoryCSVTable()
    recorder_v2 = ReadRangeRecorder()
    importer_v2 = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V2,
        fs=_fresh_file_system(recorder_v2),
        chunk_size=chunk_v2,
        max_workers=4,
    )
    report_v2 = importer_v2.run(sink_v2)
    assert not report_v2.stopped
    assert report_v2.confirmed_seqs == [0, 1, 2]
    assert [r.fields for r in report_v2.records] == V2_FIELDS
    assert len(sink_v2) == len(V2_FIELDS)
    assert_exact_range_log(recorder_v2, str(csv_path), intervals_v2)
    lines.append(f"v2 read ranges: {[(e.start, e.end) for e in recorder_v2.reads]}")
    lines.append(f"v2 delivered order fields: {[r.fields for r in report_v2.records]}")

    # The old published account is untouched and still fully traceable.
    assert ledger_v1_file.read_bytes() == v1_ledger_bytes
    assert published_copy.read_bytes() == v1_published_bytes
    store = LedgerStore(state_dir)
    assert store.list_versions(str(csv_path)) == [VERSION_V1, VERSION_V2]
    history = store.history(str(csv_path))
    lines.append("ledger history (old accounts retained):")
    lines.extend(
        f"  version={entry['version']} published={entry['published']} "
        f"records={entry['record_count']} confirmed={entry['confirmed_seqs']} "
        f"file={entry['ledger_file']}"
        for entry in history
    )
    assert {entry["version"] for entry in history} == {VERSION_V1, VERSION_V2}
    old_ledger = store.load(str(csv_path), VERSION_V1)
    old_snapshot = old_ledger.snapshot()
    assert old_snapshot["published"] is True
    old_ranges = _snapshot_ranges(old_snapshot)
    for record in ground_v1:
        assert old_ranges[record.seq][0:2] == (record.start, record.end)
    assert all(
        entry["status"] == "confirmed" for entry in old_snapshot["records"].values()
    )

    # Old range evidence cannot confirm the new version, and vice versa.
    new_ledger = store.load(str(csv_path), VERSION_V2)
    with pytest.raises(LedgerVersionError):
        new_ledger.confirm(report_v1.records[0])
    with pytest.raises(LedgerVersionError):
        old_ledger.confirm(report_v2.records[0])
    with pytest.raises(LedgerVersionError):
        new_ledger.register(report_v1.records[1])

    # The v2 ledger contains only v2 evidence.
    new_snapshot = new_ledger.snapshot()
    new_ranges = _snapshot_ranges(new_snapshot)
    for record in ground_v2:
        assert new_ranges[record.seq][0:2] == (record.start, record.end)
    assert all(
        int(seq) in new_ranges and new_ranges[seq][0] < len(data_v2)
        for seq in new_ranges
    )

    lines.append("cross-version confirmation guards raise LedgerVersionError: OK")
    lines.append(
        f"old {VERSION_V1} ledger still readable with {len(old_ranges)} records"
    )
    lines.append("SCENARIO 2 ASSERTIONS PASSED")
    print_report(lines, "scenario 2: partition version switch / ledger isolation")

    return {
        "report_v1": report_v1,
        "report_v2": report_v2,
        "store": store,
        "history": history,
        "recorder_v1": recorder_v1,
        "recorder_v2": recorder_v2,
    }


def test_version_switch_isolates_ledger_and_keeps_old_traceable(
    tmp_path: Path,
) -> None:
    run_version_switch_scenario(tmp_path)


def test_stop_then_version_switch_recovery_starts_fresh(tmp_path: Path) -> None:
    """Stop mid-v1, swap the path to v2, reopen under the new version."""

    lines: list[str] = []
    csv_path = tmp_path / "switch_mid_recovery.csv"
    data_v1 = build_core_csv(csv_path)
    chunk_v1 = choose_chunk_size(data_v1, need_crlf_split=True)
    intervals_v1 = plan_intervals(len(data_v1), chunk_v1)
    ground_v1 = read_csv_records(str(csv_path))
    later_owner = owner_interval(intervals_v1, ground_v1[3].start)

    state_dir = tmp_path / "state"
    table = InMemoryCSVTable()
    recorder = ReadRangeRecorder()
    importer = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V1,
        fs=_fresh_file_system(recorder),
        chunk_size=chunk_v1,
    )
    gate = threading.Event()
    holder: dict[str, Any] = {}
    errors: list[BaseException] = []

    def hook(record: Any) -> None:
        if record.seq == LONG_SEQ:
            assert recorder.wait_for(
                lambda e: e.done and (e.start, e.end) == later_owner, 15.0
            )
            gate.set()
            raise ReceptionStopped("stop before v1 long-row confirm")

    def target() -> None:
        try:
            holder["report"] = importer.run(table, before_confirm=hook)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=target)
    thread.start()
    assert gate.wait(15.0)
    thread.join(15.0)
    assert not thread.is_alive() and not errors
    assert holder["report"].stopped
    assert holder["report"].confirmed_seqs == [0, 1]

    v1_ledger_path = LedgerStore(state_dir).ledger_file(str(csv_path), VERSION_V1)
    partial_v1_bytes = v1_ledger_path.read_bytes()

    data_v2 = build_v2_csv(csv_path)
    chunk_v2 = choose_chunk_size(data_v2)
    ground_v2 = read_csv_records(str(csv_path))
    assert [record.fields for record in ground_v2] == V2_FIELDS

    recorder2 = ReadRangeRecorder()
    importer_v2 = ResumableCSVImporter(
        str(csv_path),
        state_dir=state_dir,
        version=VERSION_V2,
        fs=_fresh_file_system(recorder2),
        chunk_size=chunk_v2,
    )
    report_v2 = importer_v2.run(InMemoryCSVTable())
    assert not report_v2.stopped
    assert report_v2.confirmed_seqs == [0, 1, 2]
    assert [r.fields for r in report_v2.records] == V2_FIELDS
    assert_exact_range_log(
        recorder2, str(csv_path), plan_intervals(len(data_v2), chunk_v2)
    )

    # The partial v1 account from the interrupted reception is preserved.
    assert v1_ledger_path.read_bytes() == partial_v1_bytes
    store = LedgerStore(state_dir)
    v1_snapshot = store.load(str(csv_path), VERSION_V1).snapshot()
    assert {int(k): v["status"] for k, v in v1_snapshot["records"].items()} == {
        0: "confirmed",
        1: "confirmed",
        2: "archived",
    }
    assert store.list_versions(str(csv_path)) == [VERSION_V1, VERSION_V2]
    lines.append(
        f"mid-recovery switch OK: partial {VERSION_V1} preserved at "
        f"{v1_ledger_path}; fresh {VERSION_V2} delivered {len(V2_FIELDS)} records"
    )
    print_report(lines, "scenario 3: stop then switch version during recovery")


def test_plan_intervals_partition_file() -> None:
    assert plan_intervals(0, 16) == []
    intervals = plan_intervals(100, 32)
    assert intervals == [(0, 32), (32, 64), (64, 96), (96, 100)]
    assert all(end - start <= 32 for start, end in intervals)
    assert intervals[0][0] == 0 and intervals[-1][1] == 100
    assert all(
        intervals[i][1] == intervals[i + 1][0] for i in range(len(intervals) - 1)
    )
    assert owner_interval(intervals, 0) == (0, 32)
    assert owner_interval(intervals, 31) == (0, 32)
    assert owner_interval(intervals, 32) == (32, 64)
    assert owner_interval(intervals, 99) == (96, 100)


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v", "-s"]))
