"""Regression tests for timestamp precision and logical pagination.

These tests use real MessagePack history files written through the public
``msgpack`` API.  Precision failures are proven against the actual packed
physical bytes; pagination failures are proven against signed volumes that get
repacked, moved and appended to with late same-instant events.
"""

import datetime
import os
import shutil
import struct
import tracemalloc
from fractions import Fraction

import pytest

import msgpack
from msgpack.ext import Timestamp
from msgpack.journal import (
    ENTRY,
    ENTRY_SIZE,
    Archive,
    InvalidCursor,
    JournalWriter,
    TamperedArchive,
    decode_cursor,
    encode_cursor,
)

SIGNING_KEY = b"unit-test-signing-key"
UTC = datetime.timezone.utc


def make_records():
    """Physical events that collide in the old display channels but not on disk."""
    # Same second and microsecond, different nanoseconds: datetime cannot tell
    # them apart and, this far from the epoch (ulp ~= 2.38e-7 s), neither can a
    # double-precision float.  Their MessagePack bytes still differ.
    same_display_a = Timestamp(1_700_000_000, 0)
    same_display_b = Timestamp(1_700_000_000, 100)
    # Pre-epoch fractional instant.
    pre_epoch = Timestamp(-1, 1)
    # Beyond 2**53 the whole second itself cannot survive a float64 round trip.
    far_future = Timestamp(2**53 + 1, 123_456_789)
    return [
        (same_display_a, "acct-a", 10),
        (same_display_b, "acct-a", 11),
        (pre_epoch, "acct-b", -5),
        (far_future, "acct-b", 99),
    ]


def write_archive(path, records, volume_size):
    with JournalWriter(path, SIGNING_KEY, volume_size=volume_size) as writer:
        for time, account, amount in records:
            writer.append(time, account, amount)
    return Archive(path, SIGNING_KEY)


def walk(archive, page_size, account=None):
    """Full cursor walk, returning (ids_in_order, cursors_seen)."""
    token = archive.first_cursor()
    seen = []
    cursors = []
    while True:
        records, next_token = archive.read_page(token, page_size, account=account)
        cursors.append(token)
        seen.extend(record["id"] for record in records)
        if next_token == token:
            return seen, cursors
        token = next_token


# ---------------------------------------------------------------------------
# Precision: nanosecond original value vs float vs datetime, proven on bytes
# ---------------------------------------------------------------------------


def test_same_display_records_have_distinct_physical_bytes():
    # Above 2**32 both use the 64-bit timestamp form.  At this magnitude the
    # float64 ulp (~9.5e-7 s) is larger than 100 ns, so the double channel
    # collapses the two instants even though their packed bytes differ.
    base = 2**32 + 7
    t1 = Timestamp(base, 0)
    t2 = Timestamp(base, 100)

    packed1 = msgpack.packb(t1)
    packed2 = msgpack.packb(t2)
    assert packed1 != packed2
    assert packed1[:2] == b"\xd7\xff"
    assert packed2[:2] == b"\xd7\xff"

    # Mode 0 keeps the exact nanosecond original value.
    assert msgpack.unpackb(packed1, timestamp=0) == t1
    assert msgpack.unpackb(packed2, timestamp=0) == t2
    # Mode 2 keeps the exact integer nanosecond instant.
    assert msgpack.unpackb(packed1, timestamp=2) == t1.to_unix_nano()
    assert msgpack.unpackb(packed2, timestamp=2) == t2.to_unix_nano()

    # Float channel: the two distinct physical instants collapse to one double.
    f1 = msgpack.unpackb(packed1, timestamp=1)
    f2 = msgpack.unpackb(packed2, timestamp=1)
    assert f1 == f2
    exact2 = t2.seconds + Fraction(t2.nanoseconds, 10**9)
    assert Fraction(f2) != exact2

    # Datetime channel: microsecond resolution collapses them too.
    d1 = msgpack.unpackb(packed1, timestamp=3)
    d2 = msgpack.unpackb(packed2, timestamp=3)
    assert d1 == d2
    assert d1.microsecond == 0


def test_float_channel_loses_whole_seconds_past_2p53():
    ts = Timestamp(2**53 + 1, 123_456_789)
    packed = msgpack.packb(ts)

    # Integer nanosecond channel and Timestamp stay exact.
    assert msgpack.unpackb(packed, timestamp=2) == ts.to_unix_nano()
    assert msgpack.unpackb(packed, timestamp=0) == ts

    # Float64 cannot even hold the whole-second part at this magnitude.
    as_float = msgpack.unpackb(packed, timestamp=1)
    assert int(as_float) == 2**53
    assert Fraction(as_float) != ts.seconds + Fraction(ts.nanoseconds, 10**9)


def test_datetime_channel_keeps_exact_seconds_but_truncates_nanoseconds():
    # Year ~6056: inside datetime's range, far enough that the float ulp is
    # tens of microseconds.  The integer datetime path keeps exact seconds.
    ts = Timestamp(2**37, 123_456_789)
    packed = msgpack.packb(ts)

    as_datetime = msgpack.unpackb(packed, timestamp=3)
    assert as_datetime == ts.to_datetime()
    epoch = datetime.datetime(1970, 1, 1, tzinfo=UTC)
    assert (as_datetime - epoch) // datetime.timedelta(seconds=1) == 2**37
    assert as_datetime.microsecond == 123456
    assert Timestamp.from_datetime(as_datetime).nanoseconds == 123456000
    # The sub-microsecond remainder only survives in the integer channels.
    assert msgpack.unpackb(packed, timestamp=0).nanoseconds == 123456789


def test_pre_epoch_fractional_timestamp_bytes_round_trip():
    ts = Timestamp(-1, 1)
    packed = msgpack.packb(ts)
    # Negative seconds force a 96-bit timestamp; check the actual header bytes.
    assert packed[:3] == b"\xc7\x0c\xff"
    nanoseconds, seconds = struct.unpack("!Iq", packed[3:])
    assert (seconds, nanoseconds) == (-1, 1)

    assert msgpack.unpackb(packed, timestamp=0) == ts
    assert msgpack.unpackb(packed, timestamp=2) == -999_999_999
    assert msgpack.unpackb(packed, timestamp=3) == Timestamp(-1, 0).to_datetime()

    exact = -1 + Fraction(1, 10**9)
    assert Fraction(msgpack.unpackb(packed, timestamp=1)) != exact


def test_timestamp_word_length_switch_bytes():
    cases = [
        (Timestamp(2**32 - 1), b"\xd6\xff", 4),
        (Timestamp(2**32), b"\xd7\xff", 8),
        (Timestamp(2**34, 0), b"\xc7\x0c\xff", 12),
        (Timestamp(2**34, 1), b"\xc7\x0c\xff", 12),
        (Timestamp(-1, 0), b"\xc7\x0c\xff", 12),
        (Timestamp(2**63 - 1, 999_999_999), b"\xc7\x0c\xff", 12),
    ]
    for ts, header, payload_len in cases:
        packed = msgpack.packb(ts)
        assert packed[: len(header)] == header
        assert len(packed) == len(header) + payload_len
        assert msgpack.unpackb(packed) == ts
        assert Timestamp.from_bytes(packed[len(header) :]) == ts


def test_record_bytes_carry_full_nanosecond_precision(tmp_path):
    archive = write_archive(tmp_path / "journal", make_records(), volume_size=4096)
    volume_path = archive.volumes()[0].volume_path
    raw = open(volume_path, "rb").read()

    # Both same-display records are physically present with distinct payloads.
    unpacker = msgpack.Unpacker(None, max_buffer_size=len(raw))
    unpacker.feed(raw)
    records = list(unpacker)
    times = [record["time"] for record in records]
    t1, t2 = times[0], times[1]
    assert t1 != t2
    assert t1.to_unix() == t2.to_unix()
    assert t1.to_datetime() == t2.to_datetime()
    assert t1.to_unix_nano() != t2.to_unix_nano()


# ---------------------------------------------------------------------------
# Pagination: logical, signature-bound cursors over multi-volume archives
# ---------------------------------------------------------------------------


def build_multi_volume_archive(path):
    records = []
    # Interleave accounts, duplicate display instants and a late same-nanosecond pair.
    for index in range(600):
        account = "acct-a" if index % 2 else "acct-b"
        time = Timestamp(1_700_000_000 + index // 50, index % 1000)
        records.append((time, account, index))
    records.append((Timestamp(1_700_000_005, 7), "acct-a", 600))
    records.append((Timestamp(1_700_000_005, 7), "acct-b", 601))
    return write_archive(path, records, volume_size=2048), records


def test_total_count_uses_signed_metadata_without_opening_volumes(tmp_path, monkeypatch):
    archive, records = build_multi_volume_archive(tmp_path / "journal")
    assert len(archive.volumes()) > 1

    import msgpack.journal as journal_module

    opened = []
    real_open = open

    def spy_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(journal_module, "open", spy_open, raising=False)
    # The high-precision total channel only uses already-loaded signed metadata:
    # it must not touch any volume (.mp) or index (.idx) bytes.
    assert archive.total_count() == len(records)
    assert all(not path.endswith((".idx",)) and "vol-" not in path for path in opened)

    monkeypatch.undo()
    token = archive.first_cursor()
    records_page, _ = archive.read_page(token, 8)
    assert len(records_page) == 8


def test_pagination_walks_every_physical_record_once(tmp_path):
    archive, records = build_multi_volume_archive(tmp_path / "journal")
    seen, cursors = walk(archive, page_size=7)
    assert seen == list(range(len(records)))
    assert len(seen) == len(set(seen)) == archive.total_count()
    # Cursors are logical: no physical offsets, only signed identity + sequence.
    for token in cursors:
        assert set(decode_cursor(token)) == {"v", "ord", "seq", "after", "sig"}


def test_account_filter_never_loses_or_duplicates_a_record(tmp_path):
    archive, records = build_multi_volume_archive(tmp_path / "journal")

    for account in ("acct-a", "acct-b"):
        seen, _ = walk(archive, page_size=5, account=account)
        expected = [index for index, item in enumerate(records) if item[1] == account]
        assert seen == expected
        assert len(seen) == len(set(seen))

    # The two same-nanosecond events on different accounts both survive.
    ids_a, _ = walk(archive, 16, account="acct-a")
    ids_b, _ = walk(archive, 16, account="acct-b")
    assert 600 in ids_a
    assert 601 in ids_b

    # Filtered pages never exceed the requested page size.
    token = archive.first_cursor()
    for _ in range(50):
        page, token = archive.read_page(token, 3, account="acct-a")
        assert len(page) <= 3


def test_account_views_reconcile_with_independent_id_channel(tmp_path):
    archive, records = build_multi_volume_archive(tmp_path / "journal")

    # High-precision reference channel: every physical id, in stream order.
    all_ids = archive.scan_ids()
    assert all_ids == list(range(len(records)))

    # Per-account views partition the reference channel exactly, so the
    # "which record disappeared" question always has an exact answer.
    ids_a = archive.scan_ids(account="acct-a")
    ids_b = archive.scan_ids(account="acct-b")
    assert sorted(ids_a + ids_b) == all_ids
    assert set(ids_a).isdisjoint(ids_b)
    assert len(ids_a) + len(ids_b) == archive.total_count()


def test_cursor_at_end_is_stable(tmp_path):
    archive, _ = build_multi_volume_archive(tmp_path / "journal")
    seen, cursors = walk(archive, page_size=13)
    last_token = cursors[-1]
    page, token = archive.read_page(last_token, 13)
    assert page == []
    assert token == last_token


def test_late_same_instant_events_do_not_change_prefix_view(tmp_path):
    archive, records = build_multi_volume_archive(tmp_path / "journal")

    # Page deep into the stream and remember the exact cursor position.
    token = archive.first_cursor()
    delivered = []
    for _ in range(10):
        page, token = archive.read_page(token, 9)
        delivered.extend(record["id"] for record in page)
    saved_cursor = token
    saved_signature = decode_cursor(saved_cursor)["sig"]

    # Late arrivals: timestamps older than the newest event, one sharing an
    # existing nanosecond instant.  They land in new, separately signed volumes.
    with JournalWriter(tmp_path / "journal", SIGNING_KEY, volume_size=2048) as writer:
        writer.append(Timestamp(1_600_000_000, 0), "acct-a", 900)
        writer.append(Timestamp(1_700_000_005, 7), "acct-a", 901)

    reopened = Archive(tmp_path / "journal", SIGNING_KEY).reload_manifest()
    assert reopened.total_count() == len(records) + 2

    # The signed volume the cursor points at is untouched: resume gives only
    # successors, never re-delivers the prefix.
    page, _ = reopened.read_page(saved_cursor, 9)
    assert all(record["id"] not in delivered for record in page)
    assert decode_cursor(saved_cursor)["sig"] == saved_signature

    full_walk, _ = walk(reopened, page_size=11)
    assert len(full_walk) == len(records) + 2
    assert len(full_walk) == len(set(full_walk))
    assert set(full_walk[-2:]) == {602, 603}


def test_stale_cursor_rejected_after_repack_and_new_archive_complete(tmp_path):
    source, records = build_multi_volume_archive(tmp_path / "src")
    token = source.first_cursor()
    for _ in range(7):
        _, token = source.read_page(token, 11)
    stale_cursor = token

    # Repack the same logical stream with a different physical layout (different
    # volume size, hence different offsets and volume boundaries).
    repacked_records = []
    walk_token = source.first_cursor()
    while True:
        page, next_token = source.read_page(walk_token, 64)
        repacked_records.extend(
            (record["time"], record["account"], record["amount"]) for record in page
        )
        if next_token == walk_token:
            break
        walk_token = next_token
    repacked = write_archive(tmp_path / "repacked", repacked_records, volume_size=4096)

    def locate(archive, wanted_id):
        # Physical position (volume ordinal, byte offset) of a logical record id.
        for volume in archive.volumes():
            with open(volume.index_path, "rb") as handle:
                sequence = 0
                while True:
                    entry = handle.read(ENTRY_SIZE)
                    if not entry:
                        break
                    record_id, _seconds, _nanos, offset, _length = ENTRY.unpack(entry)
                    if record_id == wanted_id:
                        return volume.ordinal, offset
                    sequence += 1
        raise AssertionError("id %s not found" % wanted_id)

    # Same logical stream, different physical layout: the record moved volumes.
    assert [volume.records for volume in source.volumes()] != [
        volume.records for volume in repacked.volumes()
    ]
    assert locate(source, 100) != locate(repacked, 100)

    # The old cursor names a signed version that no longer exists: fail loudly
    # instead of silently resuming at the wrong physical position.
    with pytest.raises(InvalidCursor):
        repacked.read_page(stale_cursor, 11)

    # The newly signed archive still pages the complete logical stream once.
    seen, _ = walk(repacked, page_size=11)
    assert seen == list(range(len(records)))


def test_physical_offset_cursor_skips_record_after_layout_change(tmp_path):
    """Anti-example for the old bug: position cursors lose a record on repack."""
    records = [(Timestamp(100, index), "acct-a", index) for index in range(40)]
    source = write_archive(tmp_path / "src", records, volume_size=4096)
    volume = source.volumes()[0]

    def naive_page(path, physical_offset, page_size):
        # The old scheme: remember a byte offset inside the physical volume.
        with open(path, "rb") as handle:
            handle.seek(physical_offset)
            unpacker = msgpack.Unpacker(handle, read_size=128)
            page = [next(unpacker) for _ in range(page_size)]
            return page, handle.tell()

    _, offset = naive_page(volume.volume_path, 0, 10)

    # Shift the whole stream by one byte: the saved offset now points into the
    # middle of a record instead of the next record boundary.
    shifted_path = tmp_path / "shifted.mp"
    with open(volume.volume_path, "rb") as handle:
        original_bytes = handle.read()
    with open(shifted_path, "wb") as handle:
        handle.write(b"\xc0")  # stray byte shifts every later physical offset
        handle.write(original_bytes)

    expected_ids = list(range(10, 20))
    # The position cursor fails: it either raises on the broken framing or
    # silently yields a page that is not the exact successor set.
    try:
        shifted_page, _ = naive_page(shifted_path, offset, 10)
    except Exception:
        pass
    else:
        shifted_ids = [
            item["id"] for item in shifted_page if isinstance(item, dict) and "id" in item
        ]
        assert shifted_ids != expected_ids

    # The logical cursor carries no offset; resuming yields the exact successors.
    logical_token = encode_cursor(0, 10, 9, volume.signature)
    page, _ = source.read_page(logical_token, 10)
    assert [record["id"] for record in page] == expected_ids


def test_cursor_survives_directory_move(tmp_path):
    archive, records = build_multi_volume_archive(tmp_path / "journal")
    token = archive.first_cursor()
    for _ in range(5):
        _, token = archive.read_page(token, 7)
    moved_cursor = token

    moved_dir = tmp_path / "moved-journal"
    shutil.move(str(tmp_path / "journal"), str(moved_dir))
    moved = Archive(moved_dir, SIGNING_KEY)
    page, _ = moved.read_page(moved_cursor, 7)
    assert page  # identity is content-based, not path-based
    seen, _ = walk(moved, page_size=7)
    assert seen == list(range(len(records)))


def test_tampered_volume_and_index_are_rejected(tmp_path):
    archive, _ = build_multi_volume_archive(tmp_path / "journal")
    volume = archive.volumes()[0]

    with open(volume.volume_path, "r+b") as handle:
        handle.seek(0)
        handle.write(b"\xff")
    with pytest.raises(TamperedArchive):
        archive.verify()

    # A separate archive: corrupt the sidecar index instead of the volume.
    fresh, _ = build_multi_volume_archive(tmp_path / "journal2")
    index_path = fresh.volumes()[0].index_path
    with open(index_path, "r+b") as handle:
        handle.seek(0)
        handle.write(b"\xff")
    with pytest.raises(TamperedArchive):
        fresh.verify()


def test_forged_manifest_entry_is_rejected(tmp_path):
    build_multi_volume_archive(tmp_path / "journal")
    forged_dir = tmp_path / "forged"
    shutil.copytree(tmp_path / "journal", forged_dir)

    manifest_path = forged_dir / "manifest.mp"
    unpacker = msgpack.Unpacker(None)
    unpacker.feed(manifest_path.read_bytes())
    descriptor = next(unpacker)
    descriptor["sig"] = b"\x00" * 32
    manifest_path.write_bytes(msgpack.packb(descriptor))

    with pytest.raises(TamperedArchive):
        Archive(forged_dir, SIGNING_KEY)


# ---------------------------------------------------------------------------
# Large volumes: reopening one page must not read earlier volumes
# ---------------------------------------------------------------------------


class CountingFile:
    def __init__(self, raw, counter, opened_paths):
        self._raw = raw
        self._counter = counter
        opened_paths.add(raw.name)

    def read(self, size=-1):
        if size is None or size < 0:
            data = self._raw.read()
        else:
            data = self._raw.read(size)
        self._counter[0] += len(data)
        return data

    def seek(self, offset, whence=0):
        return self._raw.seek(offset, whence)

    def tell(self):
        return self._raw.tell()

    def close(self):
        return self._raw.close()


def test_large_archive_page_read_is_index_seek_and_memory_bounded(tmp_path):
    journal_dir = tmp_path / "large"
    target_total = 300 * 1024 * 1024
    volume_size = 100 * 1024 * 1024
    payload = os.urandom(8000)
    count = 0
    with JournalWriter(journal_dir, SIGNING_KEY, volume_size=volume_size) as writer:
        while (
            os.path.exists(journal_dir)
            and sum(
                os.path.getsize(os.path.join(journal_dir, name))
                for name in os.listdir(journal_dir)
                if name.endswith(".mp")
            )
            < target_total
        ):
            writer.append(Timestamp(1_700_000_000 + count, count % 1000), "acct-a", payload)
            count += 1

    archive = Archive(journal_dir, SIGNING_KEY)
    assert len(archive.volumes()) >= 3
    assert archive.total_count() == count

    last_volume = archive.volumes()[-1]
    cursor = encode_cursor(last_volume.ordinal, 0, -1, last_volume.signature)

    counter = [0]
    opened_paths = set()

    def counting_opener(path, mode):
        return CountingFile(open(path, mode), counter, opened_paths)

    tracemalloc.start()
    try:
        page, next_token = archive.read_page(cursor, 16, opener=counting_opener)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(page) == 16
    assert decode_cursor(next_token)["seq"] == 16
    # Only the target volume and its index are touched, never the earlier volumes.
    assert opened_paths == {last_volume.volume_path, last_volume.index_path}
    # 16 records (~128 KiB) plus index entries: nowhere near a full 100 MiB volume.
    assert counter[0] < 2 * 1024 * 1024
    assert peak < 32 * 1024 * 1024
