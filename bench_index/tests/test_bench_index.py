"""Validation of the two bench indexes against the batch requirements."""

from __future__ import annotations

from pathlib import Path

from bench_index import BenchIndexer, DescriptionState, ReadLedger
from bench_index.ledger import CountingReader
from bench_index.synth import MISSING, PIXEL_ELEMENT_HEADER, write_dicom

GIB = 1024**3
MIB = 1024**2

SELECTED = {"CT"}


def pixel_region_read(ledger: ReadLedger, synth) -> int:
    """Bytes read from the pixel value region (past the element header)."""
    return ledger.bytes_read_beyond(synth.path, synth.pixel_offset + PIXEL_ELEMENT_HEADER)


def make_batch(root: Path, count: int, pixel_size: int, **kwargs):
    files = []
    for i in range(count):
        files.append(
            write_dicom(
                root / f"file{i:03d}.dcm",
                patient_id=f"PAT-{i % 3}",
                study_date=f"202612{i:02d}"[-8:] if i % 2 else "20261211",
                modality="CT" if i % 2 == 0 else "MR",
                sop_instance_uid=f"1.2.3.4.{i}",
                description=f"study {i}",
                detail_item_texts=("padding-item-zero", f"indexed-text-{i}"),
                pixel_size=pixel_size,
                **kwargs,
            )
        )
    return files


def test_gigabyte_batch_zero_pixel_reads_and_reconcile(tmp_path):
    root = tmp_path / "batch"
    files = make_batch(root, count=8, pixel_size=GIB // 8)
    assert sum(f.pixel_size for f in files) == GIB
    metadata_bytes = sum(f.pixel_offset for f in files)
    assert metadata_bytes < 8 * MIB, "metadata must stay under 8 MiB"

    ledger = ReadLedger()
    indexer = BenchIndexer(root, SELECTED, ledger=ledger)
    delivery = indexer.deliver()

    # The two indexes reconcile.
    assert delivery.report.ok, delivery.report.mismatches
    # Pixel region reads are exactly zero for every file.
    for f in files:
        assert pixel_region_read(ledger, f) == 0
    # Peak read volume stays within the metadata budget (two passes over
    # control information plus the one indexed item per selected file).
    assert ledger.total_bytes() < 8 * MIB
    # Partitions are keyed by identity and date.
    assert ("PAT-0", "20261211") in delivery.normal.partitions
    # Detail index only covers the selected device kind.
    ct_uids = {f.sop_instance_uid for i, f in enumerate(files) if i % 2 == 0}
    assert set(delivery.detail.entries) == ct_uids
    entry = delivery.detail.entries["1.2.3.4.0"]
    assert entry.text == "indexed-text-0"


def test_empty_absent_and_not_requested_descriptions(tmp_path):
    root = tmp_path / "batch"
    write_dicom(root / "empty.dcm", sop_instance_uid="1.0.1", description="")
    write_dicom(root / "full.dcm", sop_instance_uid="1.0.2", description="real")
    write_dicom(root / "none.dcm", sop_instance_uid="1.0.3", description=MISSING)

    indexer = BenchIndexer(root, SELECTED, ledger=ReadLedger())
    normal = indexer.deliver().normal
    states = {
        key: (e.description_state, e.description)
        for entries in normal.partitions.values()
        for key, e in entries.items()
    }
    assert states["1.0.1"] == (DescriptionState.EMPTY, "")
    assert states["1.0.2"] == (DescriptionState.PRESENT, "real")
    assert states["1.0.3"] == (DescriptionState.ABSENT, None)

    blind = BenchIndexer(root, SELECTED, want_description=False, ledger=ReadLedger())
    blind_normal = blind.deliver().normal
    for entries in blind_normal.partitions.values():
        for entry in entries.values():
            assert entry.description_state == DescriptionState.NOT_REQUESTED
            assert entry.description is None


def test_replacement_between_passes_uses_single_generation(tmp_path):
    root = tmp_path / "batch"
    target = write_dicom(
        root / "target.dcm",
        sop_instance_uid="2.0.1",
        description="old description",
        detail_item_texts=("pad", "old indexed text"),
    )
    write_dicom(root / "other.dcm", sop_instance_uid="2.0.2")

    def replace():
        write_dicom(
            target.path,
            sop_instance_uid="2.0.1",
            description="new description",
            detail_item_texts=("pad", "new indexed text"),
        )

    indexer = BenchIndexer(root, SELECTED, ledger=ReadLedger())
    delivery = indexer.deliver(between=replace)

    assert delivery.report.ok, delivery.report.mismatches
    normal_entry = delivery.normal.entry_for("2.0.1")
    detail_entry = delivery.detail.entries["2.0.1"]
    # Both related entries come from the same (new) generation.
    assert normal_entry.generation == detail_entry.generation
    assert not normal_entry.pending and not detail_entry.pending
    assert normal_entry.description == "new description"
    assert detail_entry.text == "new indexed text"


class _RewritingReader(CountingReader):
    """Rewrites the file on close so no read is ever generation-stable."""

    def close(self):
        super().close()
        if self._key in self._ledger.rewrites:  # type: ignore[attr-defined]
            self._ledger.rewrites[self._key]()  # type: ignore[attr-defined]


class _RewritingLedger(ReadLedger):
    def __init__(self):
        super().__init__()
        self.rewrites = {}

    def open(self, path):
        key = str(path)
        self.open_count[key] += 1
        return _RewritingReader(open(path, "rb"), self, key)


def test_unstable_replacement_is_flagged_pending(tmp_path):
    root = tmp_path / "batch"
    target = write_dicom(
        root / "target.dcm",
        sop_instance_uid="3.0.1",
        description="version zero",
        detail_item_texts=("pad", "text zero"),
    )

    ledger = _RewritingLedger()
    indexer = BenchIndexer(root, SELECTED, ledger=ledger, stability_retries=2)

    counter = {"n": 0}

    def arm_instability():
        def rewrite():
            counter["n"] += 1
            write_dicom(
                target.path,
                sop_instance_uid="3.0.1",
                description=f"version {counter['n']}",
                detail_item_texts=("pad", f"text {counter['n']}"),
            )

        ledger.rewrites[str(target.path)] = rewrite
        rewrite()

    delivery = indexer.deliver(between=arm_instability)

    # No stable generation exists, so the item is flagged pending (待核)
    # instead of picking an arbitrary version - and reconciliation holds.
    assert delivery.report.ok, delivery.report.mismatches
    assert "3.0.1" in delivery.report.pending
    assert delivery.normal.entry_for("3.0.1").pending
    assert delivery.detail.entries["3.0.1"].pending


def test_pixel_only_replacement_reemits_nothing(tmp_path):
    root = tmp_path / "batch"
    target = write_dicom(
        root / "target.dcm",
        sop_instance_uid="4.0.1",
        description="stable",
        detail_item_texts=("pad", "stable text"),
        pixel_size=64 * MIB,
    )
    indexer = BenchIndexer(root, SELECTED, ledger=ReadLedger())
    first = indexer.deliver()
    assert first.changed == ["4.0.1"]

    # Replace the file with a new version differing only in the pixel
    # region (which no index reads).
    write_dicom(
        target.path,
        sop_instance_uid="4.0.1",
        description="stable",
        detail_item_texts=("pad", "stable text"),
        pixel_size=64 * MIB,
    )
    second = indexer.deliver()
    assert second.report.ok
    assert second.changed == [], "unaffected replacement must not re-emit items"


def test_redeliver_one_partition_reads_nothing_elsewhere(tmp_path):
    root = tmp_path / "batch"
    # Partition A: ordinary files. Partition B: includes a file carrying
    # 100k long private texts.
    write_dicom(
        root / "a1.dcm", patient_id="PA", study_date="20260101",
        sop_instance_uid="5.0.1", description="a1",
    )
    write_dicom(
        root / "a2.dcm", patient_id="PA", study_date="20260101",
        sop_instance_uid="5.0.2", description="a2",
    )
    heavy = write_dicom(
        root / "b1.dcm", patient_id="PB", study_date="20260202",
        sop_instance_uid="5.0.3", description="heavy",
        extra_long_text_count=100_000,
    )
    write_dicom(
        root / "b2.dcm", patient_id="PB", study_date="20260202",
        sop_instance_uid="5.0.4", description="b2",
    )

    ledger = ReadLedger()
    store = tmp_path / "store.json"
    indexer = BenchIndexer(root, SELECTED, ledger=ledger, store_path=store)
    indexer.deliver()
    assert ledger.opens_for(heavy.path) >= 1  # scanned once, long texts skipped
    # Only element headers are read to walk past the 100k long texts;
    # their payload (100k x 128 bytes) is never expanded.
    assert ledger.bytes_for(heavy.path) < (100_000 * 128) // 8

    # A fresh indexer over the persisted store re-delivers one partition.
    ledger2 = ReadLedger()
    reindexer = BenchIndexer(root, SELECTED, ledger=ledger2, store_path=store)
    write_dicom(
        root / "a1.dcm", patient_id="PA", study_date="20260101",
        sop_instance_uid="5.0.1", description="a1 revised",
    )
    delivery = reindexer.deliver(partitions=[("PA", "20260101")])

    assert delivery.report.ok, delivery.report.mismatches
    assert delivery.changed == ["5.0.1"]
    assert delivery.normal.entry_for("5.0.1").description == "a1 revised"
    # Files in other partitions were never opened, let alone read - even
    # the one with 100k long texts.
    assert ledger2.opens_for(heavy.path) == 0
    assert ledger2.bytes_for(heavy.path) == 0
    assert ledger2.opens_for(root / "b2.dcm") == 0
    assert ledger2.total_bytes() < 64 * 1024


def test_detail_index_reads_only_the_second_item(tmp_path):
    root = tmp_path / "batch"
    long_a = "A" * 200_000
    long_b = "B" * 200_000
    item0 = "0" * 100_000
    item2 = "2" * 100_000
    target = write_dicom(
        root / "match.dcm",
        modality="CT",
        sop_instance_uid="6.0.1",
        long_texts=(long_a, long_b),
        detail_item_texts=(item0, "the indexed text", item2),
        pixel_size=32 * MIB,
    )
    other = write_dicom(
        root / "nomatch.dcm",
        modality="MR",
        sop_instance_uid="6.0.2",
        long_texts=(long_a, long_b),
        detail_item_texts=(item0, "not indexed", item2),
        pixel_size=32 * MIB,
    )

    ledger = ReadLedger()
    indexer = BenchIndexer(root, SELECTED, ledger=ledger)
    delivery = indexer.deliver()

    assert delivery.report.ok
    assert delivery.detail.entries["6.0.1"].text == "the indexed text"
    assert "6.0.2" not in delivery.detail.entries

    # Neither the two long private texts nor the other sequence items are
    # ever read: only control elements plus the second item's text.
    for f in (target, other):
        assert pixel_region_read(ledger, f) == 0
    assert ledger.bytes_for(target.path) < 32 * 1024
    assert ledger.bytes_for(other.path) < 16 * 1024
