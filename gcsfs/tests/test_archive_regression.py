"""Archive regression for the two ``shift.csv.gz`` GCS ingestion entries.

This suite is the usable regression for GSB1109-PERSONAL-63075.  It drives
:mod:`gcsfs.archive` entirely from local re-openable objects, recorded
response records and explicit target generations -- no network, no real GCS.

Covered invariants (see the task statement):

* Object-native gzip incoming containing only the ``id,note`` header is
  archived as a successful zero-record CSV (not as a failure or empty table).
* Transfer gzip incoming (plain CSV compressed by the delivery edge,
  ``Content-Encoding: gzip``) with one record carrying an embedded newline
  note is decoded exactly once and confirms exactly one logical record.
* The two entries share the downstream name ``shift.csv.gz``; the regression
  distinguishes the remote wire ``Content-Encoding`` from the plain CSV body
  persisted for re-reading.
* For two generations of the same name, the complete previous generation's
  artifact and receipt survive while the truncated descendant is recorded as
  a failure with its own generation and is never counted as a second empty
  table.
* A batch of 500 small entries plus one half-sent broken file produces 500
  openable CSVs with queryable real generations and exactly one failure
  receipt for the broken file; the pipeline streams and never accumulates the
  whole batch body in resident memory.
* The legacy reader for uncompressed CSV archives keeps working and can reopen
  every produced artifact.
* A receipt's confirmed generation always matches its artifact location and
  content; a target/confirmed generation mismatch is a failure receipt.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import random
import tracemalloc
import zlib
from pathlib import Path
from typing import Any, Callable

import pytest

from gcsfs.archive import (
    GZIP_MAGIC,
    ArchiveEntry,
    ArchivePipeline,
    LocalObject,
    Receipt,
    ResponseRecord,
    read_csv_archive,
    read_uncompressed_csv,
    slugify_name,
)

NAME = "shift.csv.gz"
HEADER = ["id", "note"]
HEADER_CSV = "id,note\n"
BATCH_SIZE = 500
BATCH_GEN_START = 7000
BROKEN_GENERATION = 7999
VERSION_PREV_GEN = 9001
VERSION_DESC_GEN = 9002


@pytest.fixture(scope="session")
def final_cleanup():
    """Neutralize the package conftest's Docker-backed session cleanup.

    ``gcsfs/tests/conftest.py`` declares an autouse session ``final_cleanup``
    that depends on the docker ``fake-gcs-server`` factory; this regression is
    fully local (objects, response records, generations on disk) and must run
    where no Docker daemon is available.  The override also keeps the suite
    usable under plain ``pytest`` as well as ``pytest --noconftest``.
    """

    yield


def encode_csv(rows: list[tuple[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def gzip_bytes(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=9, mtime=0)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def assert_gzip_stream_raises(data: bytes) -> None:
    with pytest.raises((EOFError, OSError, zlib.error)):
        gzip.GzipFile(fileobj=io.BytesIO(data)).read()


class HalfSentStream:
    """Binary stream that delivers only the first half, then the link dies."""

    def __init__(self, payload: bytes, cut: int | None = None) -> None:
        self._payload = payload
        self._cut = len(payload) // 2 if cut is None else cut
        self._sent = 0

    def read(self, size: int = -1) -> bytes:
        if self._sent >= self._cut:
            raise ConnectionResetError("Connection reset by peer after half body")
        if size is None or size < 0:
            chunk = self._payload[self._sent : self._cut]
            self._sent = self._cut
            return chunk
        end = min(self._sent + size, self._cut)
        chunk = self._payload[self._sent : end]
        self._sent = end
        return chunk

    def close(self) -> None:
        return None


class LocalFixtureWorld:
    """Holds local re-openable objects and recorded wire response bodies."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.objects_dir = base / "objects"
        self.wires_dir = base / "wires"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.wires_dir.mkdir(parents=True, exist_ok=True)

    def write_object(self, name: str, generation: int, data: bytes) -> LocalObject:
        path = self.objects_dir / str(generation) / Path(name).name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return LocalObject(name=name, generation=generation, path=path)

    def write_wire(self, generation: int, data: bytes) -> Path:
        path = self.wires_dir / f"wire-{generation}.bin"
        path.write_bytes(data)
        return path

    def make_entry(
        self,
        name: str,
        generation: int,
        object_data: bytes,
        *,
        headers: dict[str, str] | None = None,
        wire_data: bytes | None = None,
        wire_source: Callable[[], Any] | None = None,
        response_generation: int | None = None,
        target_generation: int | None = None,
    ) -> ArchiveEntry:
        obj = self.write_object(name, generation, object_data)
        wire: Any = None
        if wire_source is not None:
            wire = wire_source
        elif wire_data is not None:
            wire = self.write_wire(generation, wire_data)
        response = ResponseRecord(
            status=200,
            headers=dict(headers or {}),
            generation=generation
            if response_generation is None
            else response_generation,
            wire=wire,
        )
        return ArchiveEntry(
            name=name,
            target_generation=generation
            if target_generation is None
            else target_generation,
            obj=obj,
            response=response,
        )


def receipt_json_path(
    pipeline: ArchivePipeline, receipt: Receipt, *, failed: bool
) -> Path:
    root = pipeline.failures_root if failed else pipeline.artifacts_root
    generation = (
        receipt.generation
        if receipt.generation is not None
        else receipt.target_generation
    )
    return root / slugify_name(receipt.name) / str(generation) / "receipt.json"


def load_receipt_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_object_native_gzip_header_only_confirms_zero_records(tmp_path: Path) -> None:
    """Object body is gzip and contains only ``id,note`` -> zero records, success."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    product_csv = HEADER_CSV.encode("utf-8")
    object_gz = gzip_bytes(product_csv)

    # The local object itself is genuinely gzip bytes (object-native entry).
    assert object_gz[:2] == GZIP_MAGIC
    assert gzip.decompress(object_gz) == product_csv

    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)
    entry = world.make_entry(NAME, 1001, object_gz)

    receipt = pipeline.download(entry)

    assert receipt.status == "archived"
    assert receipt.error is None
    assert receipt.records == 0
    assert receipt.header == HEADER
    assert receipt.generation == 1001
    assert receipt.target_generation == 1001
    assert receipt.remote_content_encoding is None
    assert receipt.object_encoding == "gzip"
    assert receipt.transport_decoded is False
    assert receipt.object_decoded is True

    artifact_path = tmp_path / "archive" / receipt.artifact  # type: ignore[operator]
    assert artifact_path.is_file()
    artifact_bytes = artifact_path.read_bytes()
    assert artifact_bytes == product_csv
    assert artifact_bytes[:2] != GZIP_MAGIC
    assert receipt.artifact_sha256 == sha256_hex(product_csv)
    assert receipt.wire_sha256 == sha256_hex(object_gz)

    header, rows = read_uncompressed_csv(artifact_path)
    assert header == HEADER
    assert rows == []

    saved = load_receipt_json(receipt_json_path(pipeline, receipt, failed=False))
    assert saved["status"] == "archived"
    assert saved["generation"] == 1001
    assert saved["records"] == 0
    assert saved["artifact"] == receipt.artifact
    catalog_receipt = pipeline.get_receipt(NAME, 1001)
    assert catalog_receipt is not None
    assert catalog_receipt.status == "archived"
    assert catalog_receipt.artifact == receipt.artifact


def test_transfer_gzip_quoted_newline_confirms_one_record(tmp_path: Path) -> None:
    """Plain CSV object; delivery edge sends Content-Encoding: gzip.

    The single note contains an embedded newline inside quotes; exactly one
    logical record must be confirmed and the saved body must be plain CSV.
    """

    world = LocalFixtureWorld(tmp_path / "fixtures")
    plain_csv = b'id,note\n1,"first line\nsecond line"\n'
    wire_gz = gzip_bytes(plain_csv)

    # The stored GCS object is plain, re-openable CSV (not gzip).
    assert plain_csv[:2] != GZIP_MAGIC

    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)
    entry = world.make_entry(
        NAME,
        2002,
        plain_csv,
        headers={"Content-Encoding": "gzip", "Content-Type": "text/csv"},
        wire_data=wire_gz,
    )
    stored_object = world.objects_dir / "2002" / NAME
    assert stored_object.read_bytes() == plain_csv
    assert read_uncompressed_csv(stored_object) == (
        HEADER,
        [["1", "first line\nsecond line"]],
    )

    receipt = pipeline.download(entry)

    assert receipt.status == "archived", receipt.error
    assert receipt.records == 1
    assert receipt.header == HEADER
    assert receipt.generation == 2002
    assert receipt.remote_content_encoding == "gzip"
    assert receipt.object_encoding == "plain"
    assert receipt.transport_decoded is True
    assert receipt.object_decoded is False

    artifact_path = tmp_path / "archive" / receipt.artifact  # type: ignore[operator]
    artifact_bytes = artifact_path.read_bytes()
    assert artifact_bytes == plain_csv
    assert artifact_bytes[:2] != GZIP_MAGIC
    assert receipt.artifact_sha256 == sha256_hex(plain_csv)
    assert receipt.wire_sha256 == sha256_hex(wire_gz)

    header, rows = read_uncompressed_csv(artifact_path)
    assert header == HEADER
    assert rows == [["1", "first line\nsecond line"]]

    # The persisted CSV is no longer gzip: the old "only gzip.open worked"
    # failure mode must not reproduce.
    with pytest.raises(OSError):
        gzip.decompress(artifact_bytes)
    # A filename-driven second gzip decode of the already transport-decoded
    # CSV is exactly the historical double-decompression; the pipeline's
    # header/magic-driven layers perform only the one transport decode.
    with pytest.raises(OSError):
        gzip.decompress(plain_csv)


def test_same_filename_two_entries_separate_wire_encoding_from_saved_body(
    tmp_path: Path,
) -> None:
    """Both entries use shift.csv.gz and the same gzip wire shape, but the
    compression belongs to different layers; both products are identical CSV
    and each receipt records the correct remote encoding."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    shared_csv = encode_csv([("1", "shared shift body")])
    shared_gz = gzip_bytes(shared_csv)

    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)

    native_entry = world.make_entry(NAME, 3001, shared_gz)
    transfer_entry = world.make_entry(
        NAME,
        3002,
        shared_csv,
        headers={"Content-Encoding": "gzip"},
        wire_data=shared_gz,
    )

    native_receipt = pipeline.download(native_entry)
    transfer_receipt = pipeline.download(transfer_entry)

    assert native_receipt.status == "archived", native_receipt.error
    assert transfer_receipt.status == "archived", transfer_receipt.error
    assert (native_receipt.records, transfer_receipt.records) == (1, 1)

    assert native_receipt.remote_content_encoding is None
    assert native_receipt.object_encoding == "gzip"
    assert native_receipt.object_decoded is True
    assert transfer_receipt.remote_content_encoding == "gzip"
    assert transfer_receipt.object_encoding == "plain"
    assert transfer_receipt.transport_decoded is True

    native_csv_path = tmp_path / "archive" / native_receipt.artifact  # type: ignore[operator]
    transfer_csv_path = tmp_path / "archive" / transfer_receipt.artifact  # type: ignore[operator]
    assert native_csv_path.read_bytes() == shared_csv
    assert transfer_csv_path.read_bytes() == shared_csv
    assert native_csv_path.parent.name == "3001"
    assert transfer_csv_path.parent.name == "3002"
    assert native_receipt.generation == 3001
    assert transfer_receipt.generation == 3002

    catalog = pipeline.catalog()
    assert catalog[(NAME, 3001)].artifact_sha256 == sha256_hex(shared_csv)
    assert catalog[(NAME, 3002)].artifact_sha256 == sha256_hex(shared_csv)
    assert catalog[(NAME, 3001)].remote_content_encoding is None
    assert catalog[(NAME, 3002)].remote_content_encoding == "gzip"


def test_versioned_same_name_previous_kept_descendant_fails_with_generation(
    tmp_path: Path,
) -> None:
    """Complete previous generation is preserved; truncated descendant gets
    a failed receipt naming its own generation and is not an empty success."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)

    previous_csv = encode_csv([("7", "previous generation complete")])
    previous_gz = gzip_bytes(previous_csv)
    previous_entry = world.make_entry(NAME, VERSION_PREV_GEN, previous_gz)
    previous_receipt = pipeline.download(previous_entry)
    assert previous_receipt.status == "archived", previous_receipt.error
    assert previous_receipt.records == 1

    previous_artifact = tmp_path / "archive" / previous_receipt.artifact  # type: ignore[operator]
    previous_receipt_file = receipt_json_path(pipeline, previous_receipt, failed=False)
    previous_receipt_bytes = previous_receipt_file.read_bytes()

    complete_descendant_gz = gzip_bytes(encode_csv([("8", "descendant body")]))
    truncated_descendant_gz = complete_descendant_gz[
        : max(12, len(complete_descendant_gz) // 2)
    ]
    assert_gzip_stream_raises(truncated_descendant_gz)
    descendant_entry = world.make_entry(NAME, VERSION_DESC_GEN, truncated_descendant_gz)

    descendant_receipt = pipeline.download(descendant_entry)

    # The previous generation's product and receipt are untouched.
    assert previous_artifact.read_bytes() == previous_csv
    assert previous_receipt_file.read_bytes() == previous_receipt_bytes
    previous_saved = load_receipt_json(previous_receipt_file)
    assert previous_saved["status"] == "archived"
    assert previous_saved["generation"] == VERSION_PREV_GEN
    header, rows = pipeline.read_rows(previous_receipt)
    assert header == HEADER
    assert rows == [["7", "previous generation complete"]]

    # The descendant is a recorded failure bound to its own generation.
    assert descendant_receipt.status == "failed"
    assert descendant_receipt.generation == VERSION_DESC_GEN
    assert descendant_receipt.target_generation == VERSION_DESC_GEN
    assert descendant_receipt.artifact is None
    assert descendant_receipt.error_stage == "object_gzip_decode"
    assert descendant_receipt.error and "EOFError" in descendant_receipt.error

    failure_receipt_file = receipt_json_path(pipeline, descendant_receipt, failed=True)
    assert failure_receipt_file.is_file()
    failure_saved = load_receipt_json(failure_receipt_file)
    assert failure_saved["status"] == "failed"
    assert failure_saved["generation"] == VERSION_DESC_GEN
    assert failure_saved["error_stage"] == "object_gzip_decode"

    # No CSV product or leftover temp part for the truncated generation.
    descendant_dir = (
        tmp_path / "archive" / "artifacts" / slugify_name(NAME) / str(VERSION_DESC_GEN)
    )
    assert not descendant_dir.exists()

    with pytest.raises(Exception):
        pipeline.read_rows(descendant_receipt)

    # Ledger/catalog tell the two generations apart; the descendant is never
    # counted as a second header-only empty table.
    name_receipts = [
        receipt for receipt in pipeline.load_receipts() if receipt.name == NAME
    ]
    by_generation = {receipt.generation: receipt for receipt in name_receipts}
    assert set(by_generation) == {VERSION_PREV_GEN, VERSION_DESC_GEN}
    assert by_generation[VERSION_PREV_GEN].status == "archived"
    assert by_generation[VERSION_PREV_GEN].records == 1
    assert by_generation[VERSION_DESC_GEN].status == "failed"
    assert by_generation[VERSION_DESC_GEN].records is None
    successful = [r for r in name_receipts if r.status == "archived"]
    assert [r.generation for r in successful] == [VERSION_PREV_GEN]
    assert pipeline.catalog()[(NAME, VERSION_DESC_GEN)].status == "failed"


def test_batch_500_small_entries_and_one_half_sent_failure_isolated_streaming(
    tmp_path: Path,
) -> None:
    """500 small entries archive with queryable generations; only the
    half-sent file fails; batch memory does not hold all bodies."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)

    rng = random.Random(63075)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789 "
    entries: list[ArchiveEntry] = []
    expected_bodies: dict[int, bytes] = {}
    total_body_bytes = 0

    for index in range(BATCH_SIZE):
        generation = BATCH_GEN_START + index
        name = f"batch/shift-{index:04d}.csv.gz"
        note_a = f"note-{index:04d}-a-" + "".join(
            rng.choice(alphabet) for _ in range(8000)
        )
        note_b = f"note-{index:04d}-b-" + "".join(
            rng.choice(alphabet) for _ in range(8000)
        )
        body = encode_csv([(str(index * 2), note_a), (str(index * 2 + 1), note_b)])
        expected_bodies[generation] = body
        total_body_bytes += len(body)

        if index % 2 == 0:
            # Object-native gzip entry: stored object is gzip, no wire encoding.
            entry = world.make_entry(name, generation, gzip_bytes(body))
        else:
            # Transfer-gzip entry: plain CSV object, edge compresses the wire.
            entry = world.make_entry(
                name,
                generation,
                body,
                headers={"Content-Encoding": "gzip"},
                wire_data=gzip_bytes(body),
            )
        entries.append(entry)

    broken_payload = encode_csv([("broken", "half-sent note")])
    broken_object = world.write_object(
        "batch/broken-shift.csv.gz", BROKEN_GENERATION, broken_payload
    )
    broken_entry = ArchiveEntry(
        name="batch/broken-shift.csv.gz",
        target_generation=BROKEN_GENERATION,
        obj=broken_object,
        response=ResponseRecord(
            status=200,
            headers={"Content-Type": "text/csv"},
            generation=BROKEN_GENERATION,
            wire=lambda: HalfSentStream(broken_payload),
        ),
    )
    entries.append(broken_entry)
    total_body_bytes += len(broken_payload)

    tracemalloc.start(25)
    try:
        report = pipeline.archive_batch(entries)
        _, peak_traced = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert report.total == BATCH_SIZE + 1
    assert report.succeeded == BATCH_SIZE
    assert report.failed == 1

    failed_receipts = [
        receipt for receipt in report.receipts if receipt.status == "failed"
    ]
    assert len(failed_receipts) == 1
    broken_receipt = failed_receipts[0]
    assert broken_receipt.name == "batch/broken-shift.csv.gz"
    assert broken_receipt.generation == BROKEN_GENERATION
    assert broken_receipt.error_stage == "response_body"
    assert "ConnectionResetError" in (broken_receipt.error or "")

    broken_failure_file = receipt_json_path(pipeline, broken_receipt, failed=True)
    assert broken_failure_file.is_file()
    assert load_receipt_json(broken_failure_file)["generation"] == BROKEN_GENERATION
    broken_artifact_dir = (
        tmp_path
        / "archive"
        / "artifacts"
        / slugify_name("batch/broken-shift.csv.gz")
        / str(BROKEN_GENERATION)
    )
    assert not broken_artifact_dir.exists()

    ledger_receipts = pipeline.load_receipts()
    assert len(ledger_receipts) == BATCH_SIZE + 1
    catalog = pipeline.catalog()

    for index in range(BATCH_SIZE):
        generation = BATCH_GEN_START + index
        name = f"batch/shift-{index:04d}.csv.gz"
        receipt = catalog[(name, generation)]
        assert receipt.status == "archived", receipt.error
        assert receipt.generation == generation
        assert receipt.target_generation == generation
        assert receipt.records == 2
        assert receipt.header == HEADER

        artifact_path = tmp_path / "archive" / receipt.artifact  # type: ignore[operator]
        assert artifact_path.is_file()
        # The persisted body is the exact normalized CSV for both entry types.
        assert artifact_path.read_bytes() == expected_bodies[generation]
        assert artifact_path.read_bytes()[:2] != GZIP_MAGIC

        header, rows = read_uncompressed_csv(artifact_path)
        assert header == HEADER
        assert len(rows) == 2
        assert rows[0][0] == str(index * 2)
        assert rows[1][0] == str(index * 2 + 1)
        assert rows[0][1].startswith(f"note-{index:04d}-a-")
        assert rows[1][1].startswith(f"note-{index:04d}-b-")

        saved_receipt = load_receipt_json(
            receipt_json_path(pipeline, receipt, failed=False)
        )
        assert saved_receipt["generation"] == generation
        assert saved_receipt["artifact"] == receipt.artifact

    assert catalog[("batch/broken-shift.csv.gz", BROKEN_GENERATION)].status == "failed"

    # Streaming contract: the traced high-water mark stays below the total
    # batch body.  The pipeline pumps every entry through bounded chunks to
    # disk and keeps only receipt metadata; an implementation that joined or
    # accumulated all entry bodies would retain >= total_body_bytes live and
    # violate this bound.
    assert total_body_bytes > 8_000_000
    assert peak_traced < total_body_bytes, (
        f"batch memory peak {peak_traced} reaches the batch body total "
        f"{total_body_bytes}; bodies appear to be accumulated resident"
    )


def test_legacy_uncompressed_csv_reader_still_works(tmp_path: Path) -> None:
    """The old usage -- reopening a plain (uncompressed) CSV archive -- keeps
    working, including quoted commas and embedded newlines."""

    legacy_path = tmp_path / "legacy-shift.csv"
    legacy_bytes = (
        'id,note\n1,plain legacy note\n2,"quoted, comma"\n3,"line one\nline two"\n'
    ).encode("utf-8")
    legacy_path.write_bytes(legacy_bytes)

    header, rows = read_uncompressed_csv(legacy_path)
    assert header == HEADER
    assert rows == [
        ["1", "plain legacy note"],
        ["2", "quoted, comma"],
        ["3", "line one\nline two"],
    ]

    # The legacy reader is also the mechanism used to reopen every product
    # in the regression scenarios; a gzip legacy archive still reads too.
    legacy_gz = tmp_path / "legacy-shift.csv.gz"
    legacy_gz.write_bytes(gzip_bytes(encode_csv([("9", "legacy gzip archive")])))
    gz_header, gz_rows = read_csv_archive(legacy_gz)
    assert gz_header == HEADER
    assert gz_rows == [["9", "legacy gzip archive"]]


def test_generation_mismatch_is_a_failure_receipt(tmp_path: Path) -> None:
    """A response-confirmed generation different from the target is recorded as
    a failure with the confirmed generation and leaves no CSV product."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)
    body = encode_csv([("1", "must not be archived under wrong generation")])
    entry = world.make_entry(
        NAME,
        4001,
        gzip_bytes(body),
        response_generation=4001,
        target_generation=4242,
    )

    receipt = pipeline.download(entry)

    assert receipt.status == "failed"
    assert receipt.generation == 4001
    assert receipt.target_generation == 4242
    assert receipt.error_stage == "generation_check"
    assert "4242" in (receipt.error or "")
    assert receipt.artifact is None
    assert not (tmp_path / "archive" / "artifacts" / slugify_name(NAME)).exists()
    failure_file = receipt_json_path(pipeline, receipt, failed=True)
    assert load_receipt_json(failure_file)["error_stage"] == "generation_check"


def test_receipts_are_json_records_and_artifacts_are_reopenable(
    tmp_path: Path,
) -> None:
    """Cross-cutting contract: ledger lines are JSON receipts and each
    successful receipt points at a CSV the legacy reader can reopen with the
    same generation recorded in the receipt."""

    world = LocalFixtureWorld(tmp_path / "fixtures")
    pipeline = ArchivePipeline(tmp_path / "archive", expected_header=HEADER)

    entries = [
        world.make_entry(NAME, 5001, gzip_bytes(HEADER_CSV.encode("utf-8"))),
        world.make_entry(
            NAME,
            5002,
            encode_csv([("1", "cross check")]),
            headers={"Content-Encoding": "gzip"},
            wire_data=gzip_bytes(encode_csv([("1", "cross check")])),
        ),
    ]
    receipts = [pipeline.download(entry) for entry in entries]

    ledger_lines = (pipeline.ledger_path).read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 2
    for line, receipt in zip(ledger_lines, receipts):
        decoded = Receipt.from_dict(json.loads(line))
        assert decoded.to_dict() == receipt.to_dict()

    for receipt in receipts:
        header, rows = pipeline.read_rows(receipt)
        assert header == HEADER
        assert receipt.records == len(rows)
        artifact_path = tmp_path / "archive" / receipt.artifact  # type: ignore[operator]
        assert artifact_path.parent.name == str(receipt.generation)
