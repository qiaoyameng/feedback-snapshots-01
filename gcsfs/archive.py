"""Regression-safe normalization and archiving for ``shift.csv.gz``.

Two GCS archive entries hand downstream the same logical name
``shift.csv.gz`` while the compression lives at a different layer:

* ``object`` gzip -- the stored GCS object bytes are gzip-compressed CSV;
* ``transfer`` gzip -- the stored object is plain CSV and the delivery edge
  compresses the HTTP response (``Content-Encoding: gzip``) while sending.

The historical failures were layer confusion:

* the transfer-gzip body was gunzipped twice (transport decode followed by a
  filename-driven ``.gz`` wrap);
* the object-native gzip body was never decoded, so gzip bytes were saved as
  the CSV product: ``gzip.open`` could still open it but the persisted body
  was not a re-openable CSV.

This module decodes every compression layer at most once and decides which
layers exist from the recorded response headers and the actual byte
signature, never from the file name suffix.  The persisted product is always
plain UTF-8 CSV that the legacy :func:`read_uncompressed_csv` reader can
reopen.  Each run writes a receipt bound to the confirmed object generation,
so an artifact and its receipt always agree on the generation.

The core is stdlib-only and consumes locally re-openable object files plus
:class:`ResponseRecord` records; it is exercised by
``gcsfs/tests/test_archive_regression.py``.
"""

from __future__ import annotations

import contextlib
import csv
import dataclasses
import gzip
import hashlib
import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Mapping, Sequence

SCHEMA_VERSION = "gcsfs.shift-archive.receipt/v1"

GZIP_MAGIC = b"\x1f\x8b"
DEFAULT_CHUNK_SIZE = 64 * 1024

STATUS_ARCHIVED = "archived"
STATUS_FAILED = "failed"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ArchiveError(Exception):
    """An entry could not be archived at a named pipeline stage."""

    def __init__(
        self,
        stage: str,
        message: str,
        *,
        name: str | None = None,
        generation: int | None = None,
    ) -> None:
        super().__init__(f"[{stage}] {message}")
        self.stage = stage
        self.name = name
        self.generation = generation


@dataclasses.dataclass(frozen=True)
class LocalObject:
    """A locally re-openable copy of a GCS object at one generation."""

    name: str
    generation: int
    path: Path

    def open_binary(self) -> BinaryIO:
        return self.path.open("rb")


@dataclasses.dataclass(frozen=True)
class ResponseRecord:
    """Recorded HTTP response for one archive fetch.

    ``headers`` keeps the remote response headers, in particular
    ``Content-Encoding``: this is the *actual remote wire encoding*, which is
    deliberately recorded separately from the encoding of the body that the
    archive persists for re-reading.

    ``generation`` is the generation reported by the response/object
    metadata.  ``wire`` is the exact response body source -- a path,
    ``bytes``, or a zero-argument callable returning a binary stream.  When
    ``wire`` is ``None`` the stored local object bytes are used as the wire
    body, modelling a direct GCS GET with no edge transformation.
    """

    status: int = 200
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    generation: int | None = None
    wire: Any = None

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None

    @property
    def content_encoding(self) -> str | None:
        value = self.header("Content-Encoding")
        if value is None:
            return None
        token = value.split(",", 1)[0].strip().lower()
        return token or None


@dataclasses.dataclass(frozen=True)
class ArchiveEntry:
    """One archive input: logical name, requested target generation, the
    locally re-openable object and its recorded response."""

    name: str
    target_generation: int
    obj: LocalObject
    response: ResponseRecord


@dataclasses.dataclass
class Receipt:
    """Outcome of archiving one entry.  Successful and failed entries both
    produce a receipt; ``generation`` is the confirmed generation that the
    artifact directory and the receipt share."""

    schema: str
    name: str
    target_generation: int | None
    generation: int | None
    status: str
    artifact: str | None = None
    artifact_name: str | None = None
    records: int | None = None
    header: list[str] | None = None
    remote_content_encoding: str | None = None
    object_encoding: str | None = None
    transport_decoded: bool = False
    object_decoded: bool = False
    wire_bytes: int | None = None
    artifact_bytes: int | None = None
    wire_sha256: str | None = None
    artifact_sha256: str | None = None
    error_stage: str | None = None
    error: str | None = None
    created_at: str = dataclasses.field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Receipt:
        known = {field.name for field in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclasses.dataclass
class BatchReport:
    """Outcome of a batch run; one receipt per entry, failures isolated."""

    receipts: list[Receipt]

    @property
    def total(self) -> int:
        return len(self.receipts)

    @property
    def succeeded(self) -> int:
        return sum(receipt.status == STATUS_ARCHIVED for receipt in self.receipts)

    @property
    def failed(self) -> int:
        return sum(receipt.status == STATUS_FAILED for receipt in self.receipts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }


def slugify_name(name: str) -> str:
    """Turn an object name into a single safe filesystem directory segment."""

    cleaned = name.replace("\\", "/").strip("/")
    segments: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", ".", ".."):
            continue
        segments.append(re.sub(r"[^A-Za-z0-9._-]+", "_", part))
    return "__".join(segments) or "unnamed"


def artifact_filename(name: str) -> str:
    """Normalize a downstream object name to its CSV product file name."""

    base = name.replace("\\", "/").rstrip("/").split("/")[-1]
    if base.lower().endswith(".gz"):
        stem = base[:-3]
        return stem if stem.lower().endswith(".csv") else f"{stem}.csv"
    if base.lower().endswith(".csv"):
        return base
    return f"{base}.csv"


def read_uncompressed_csv(
    path: str | os.PathLike[str], encoding: str = "utf-8"
) -> tuple[list[str], list[list[str]]]:
    """Legacy reader for an *uncompressed* CSV archive.

    Returns ``(header, data_rows)``.  Uses ``newline=""`` so quoted fields
    containing embedded newlines are parsed as one logical record.
    """

    with Path(path).open("r", encoding=encoding, newline="") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        raise ValueError(f"CSV archive has no header row: {path}")
    return rows[0], rows[1:]


def read_csv_archive(
    path: str | os.PathLike[str], encoding: str = "utf-8"
) -> tuple[list[str], list[list[str]]]:
    """Read a CSV archive, transparently decompressing legacy ``.gz`` files."""

    path = Path(path)
    if path.name.lower().endswith(".gz"):
        with gzip.open(path, "rt", encoding=encoding, newline="") as handle:
            rows = list(csv.reader(handle))
    else:
        return read_uncompressed_csv(path, encoding)
    if not rows:
        raise ValueError(f"CSV archive has no header row: {path}")
    return rows[0], rows[1:]


def entry_from_local_object(
    name: str,
    generation: int,
    object_path: str | os.PathLike[str],
    *,
    response: ResponseRecord | None = None,
    target_generation: int | None = None,
    headers: Mapping[str, str] | None = None,
    wire: Any = None,
) -> ArchiveEntry:
    """Build an :class:`ArchiveEntry` from a local re-openable object."""

    obj = LocalObject(name=name, generation=generation, path=Path(object_path))
    if response is None:
        response = ResponseRecord(
            headers=dict(headers or {}), generation=generation, wire=wire
        )
    return ArchiveEntry(
        name=name,
        target_generation=generation
        if target_generation is None
        else target_generation,
        obj=obj,
        response=response,
    )


class _TaggedReader:
    """Tag every read failure with the pipeline stage it occurred in."""

    def __init__(self, stream: BinaryIO, stage: str) -> None:
        self._stream = stream
        self.stage = stage

    def read(self, size: int = -1) -> bytes:
        try:
            return self._stream.read(size)
        except ArchiveError:
            raise
        except Exception as exc:  # transport reset, truncation, ...
            raise ArchiveError(self.stage, f"{type(exc).__name__}: {exc}") from exc

    def close(self) -> None:
        self._stream.close()


class _HashingReader:
    """Count wire bytes and hash the exact bytes received from the remote."""

    def __init__(self, stream: BinaryIO, digest: Any) -> None:
        self._stream = stream
        self._digest = digest
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        if chunk:
            self.bytes_read += len(chunk)
            self._digest.update(chunk)
        return chunk

    def close(self) -> None:
        self._stream.close()


class _PrefixReader:
    """Replay a sniffed prefix before delegating to the underlying stream."""

    def __init__(self, stream: BinaryIO, prefix: bytes) -> None:
        self._stream = stream
        self._prefix = bytes(prefix)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            if self._prefix:
                data = self._prefix + self._stream.read(-1)
                self._prefix = b""
                return data
            return self._stream.read(-1)
        if size == 0:
            return b""
        if self._prefix:
            head = self._prefix[:size]
            self._prefix = self._prefix[len(head) :]
            if len(head) < size:
                head += self._stream.read(size - len(head))
            return head
        return self._stream.read(size)

    def close(self) -> None:
        self._stream.close()


class _GzipLayer:
    """Exactly one gzip decode layer with stage-tagged failures."""

    def __init__(self, stream: BinaryIO, stage: str) -> None:
        self._gzip = gzip.GzipFile(fileobj=stream)
        self.stage = stage

    def read(self, size: int = -1) -> bytes:
        try:
            return self._gzip.read(size)
        except ArchiveError:
            raise
        except Exception as exc:
            raise ArchiveError(self.stage, f"{type(exc).__name__}: {exc}") from exc

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._gzip.close()


@contextlib.contextmanager
def _open_wire(response: ResponseRecord, obj: LocalObject):
    wire = response.wire
    if wire is None:
        stream: BinaryIO = obj.open_binary()
    elif isinstance(wire, (str, os.PathLike)):
        stream = Path(wire).open("rb")
    elif isinstance(wire, (bytes, bytearray)):
        stream = io.BytesIO(bytes(wire))
    elif callable(wire):
        stream = wire()
        if not hasattr(stream, "read"):
            raise ArchiveError(
                "response_body",
                "response.wire callable must return a binary stream with read()",
            )
    else:
        raise ArchiveError(
            "response_body", f"unsupported response wire source: {type(wire).__name__}"
        )
    try:
        yield stream
    finally:
        with contextlib.suppress(Exception):
            stream.close()


def _validate_csv(
    path: Path, expected_header: Sequence[str] | None
) -> tuple[list[str], int]:
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise ArchiveError(
                    "csv_validation", "persisted artifact is empty; no CSV header"
                ) from exc
            record_count = 0
            for row in reader:
                if row:
                    record_count += 1
    except csv.Error as exc:
        raise ArchiveError("csv_validation", f"invalid CSV content: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ArchiveError(
            "csv_validation", f"persisted artifact is not UTF-8 CSV: {exc}"
        ) from exc
    if expected_header is not None and header != list(expected_header):
        raise ArchiveError(
            "csv_schema",
            f"unexpected header {header!r}; expected {list(expected_header)!r}",
        )
    return header, record_count


class ArchivePipeline:
    """Archive local GCS objects into re-openable CSV products and receipts.

    Parameters
    ----------
    output_dir:
        Root for ``artifacts/`` (one CSV per name/generation), ``failures/``
        (failure receipts) and ``receipts/receipts.jsonl`` (append-only
        ledger).
    expected_header:
        Optional exact header row that every product must have.
    chunk_size:
        Copy chunk size; bodies are streamed disk-to-disk through bounded
        buffers and never accumulated per batch.
    """

    def __init__(
        self,
        output_dir: str | os.PathLike[str],
        *,
        expected_header: Sequence[str] | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        self.root = Path(output_dir)
        self.artifacts_root = self.root / "artifacts"
        self.failures_root = self.root / "failures"
        self.receipts_dir = self.root / "receipts"
        self.ledger_path = self.receipts_dir / "receipts.jsonl"
        self.batch_report_path = self.receipts_dir / "batch-report.json"
        self.expected_header = (
            list(expected_header) if expected_header is not None else None
        )
        self.chunk_size = chunk_size
        for directory in (self.artifacts_root, self.failures_root, self.receipts_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def download(self, entry: ArchiveEntry) -> Receipt:
        """Run the single-entry download/archive scenario.

        Entry-level failures are captured into a failed :class:`Receipt`
        instead of raised, so callers always get a receipt with the
        confirmed generation.
        """

        return self._process(entry)

    def archive_batch(self, entries: Iterable[ArchiveEntry]) -> BatchReport:
        """Run the batch archive scenario; one bad entry cannot abort others."""

        receipts = [self._process(entry) for entry in entries]
        report = BatchReport(receipts)
        self._atomic_write_json(self.batch_report_path, report.to_dict())
        return report

    def load_receipts(self) -> list[Receipt]:
        if not self.ledger_path.exists():
            return []
        receipts: list[Receipt] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                receipts.append(Receipt.from_dict(json.loads(line)))
        return receipts

    def catalog(self) -> dict[tuple[str, int], Receipt]:
        """Map ``(object name, confirmed generation)`` to its latest receipt."""

        catalog: dict[tuple[str, int], Receipt] = {}
        for receipt in self.load_receipts():
            if receipt.generation is not None:
                catalog[(receipt.name, receipt.generation)] = receipt
        return catalog

    def get_receipt(self, name: str, generation: int) -> Receipt | None:
        return self.catalog().get((name, generation))

    def read_rows(self, receipt: Receipt) -> tuple[list[str], list[list[str]]]:
        """Reopen the CSV product referenced by a successful receipt."""

        if receipt.status != STATUS_ARCHIVED or receipt.artifact is None:
            raise ArchiveError(
                "receipt",
                f"receipt for {receipt.name}@{receipt.generation} is not archived",
            )
        return read_uncompressed_csv(self.root / receipt.artifact)

    def _process(self, entry: ArchiveEntry) -> Receipt:
        confirmed = entry.response.generation
        if confirmed is None:
            confirmed = entry.obj.generation
        common = {
            "schema": SCHEMA_VERSION,
            "name": entry.name,
            "target_generation": entry.target_generation,
            "generation": confirmed,
            "created_at": _now_iso(),
        }
        try:
            if (
                entry.target_generation is not None
                and confirmed != entry.target_generation
            ):
                raise ArchiveError(
                    "generation_check",
                    f"confirmed generation {confirmed} does not match target "
                    f"generation {entry.target_generation}",
                    name=entry.name,
                    generation=confirmed,
                )
            if not entry.obj.path.is_file():
                raise ArchiveError(
                    "object_open",
                    f"local object is not re-openable (missing file): {entry.obj.path}",
                    name=entry.name,
                    generation=confirmed,
                )
            receipt = self._archive_one(entry, confirmed)
        except Exception as exc:  # noqa: BLE001 - every entry must get a receipt
            if isinstance(exc, ArchiveError):
                stage, message = exc.stage, str(exc)
            else:
                stage, message = "archive", f"{type(exc).__name__}: {exc}"
            receipt = Receipt(
                status=STATUS_FAILED,
                error_stage=stage,
                error=message,
                **common,
            )
            self._persist_failure(receipt)
            return receipt
        self._persist_success(receipt)
        return receipt

    def _archive_one(self, entry: ArchiveEntry, generation: int) -> Receipt:
        name = entry.name
        slug = slugify_name(name)
        product_name = artifact_filename(name)
        product_dir = self.artifacts_root / slug / str(generation)
        product_dir.mkdir(parents=True, exist_ok=True)
        final_path = product_dir / product_name
        tmp_path = product_dir / f".{product_name}.part-{os.getpid()}"
        wire_digest = hashlib.sha256()
        product_digest = hashlib.sha256()
        product_bytes = 0
        remote_encoding = entry.response.content_encoding
        transport_decoded = False
        object_encoding = "plain"
        object_decoded = False
        stream: BinaryIO | None = None
        hashing_reader: _HashingReader | None = None
        try:
            with _open_wire(entry.response, entry.obj) as raw_stream:
                tagged = _TaggedReader(raw_stream, "response_body")
                hashing_reader = _HashingReader(tagged, wire_digest)
                stream = hashing_reader
                if remote_encoding is not None:
                    if remote_encoding != "gzip":
                        raise ArchiveError(
                            "transport_encoding",
                            f"unsupported remote Content-Encoding {remote_encoding!r}",
                        )
                    stream = _GzipLayer(stream, stage="transport_gzip_decode")
                    transport_decoded = True
                prefix = stream.read(len(GZIP_MAGIC))
                if len(prefix) == len(GZIP_MAGIC) and prefix == GZIP_MAGIC:
                    stream = _GzipLayer(
                        _PrefixReader(stream, prefix), stage="object_gzip_decode"
                    )
                    object_encoding = "gzip"
                    object_decoded = True
                else:
                    stream = _PrefixReader(stream, prefix)
                with tmp_path.open("wb") as product_handle:
                    while True:
                        chunk = stream.read(self.chunk_size)
                        if not chunk:
                            break
                        product_handle.write(chunk)
                        product_digest.update(chunk)
                        product_bytes += len(chunk)
                    product_handle.flush()
                    os.fsync(product_handle.fileno())
            header, record_count = _validate_csv(tmp_path, self.expected_header)
            os.replace(tmp_path, final_path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()
            # A failed first attempt leaves an empty generation directory;
            # remove it so failed generations exist only as failure receipts.
            # A pre-existing product makes rmdir fail with ENOTEMPTY, which is
            # suppressed and preserves the earlier successful artifact.
            with contextlib.suppress(OSError):
                product_dir.rmdir()
            raise
        finally:
            if stream is not None:
                stream.close()

        assert hashing_reader is not None
        return Receipt(
            schema=SCHEMA_VERSION,
            name=name,
            target_generation=entry.target_generation,
            generation=generation,
            status=STATUS_ARCHIVED,
            artifact=final_path.relative_to(self.root).as_posix(),
            artifact_name=product_name,
            records=record_count,
            header=header,
            remote_content_encoding=remote_encoding,
            object_encoding=object_encoding,
            transport_decoded=transport_decoded,
            object_decoded=object_decoded,
            wire_bytes=hashing_reader.bytes_read,
            artifact_bytes=product_bytes,
            wire_sha256=wire_digest.hexdigest(),
            artifact_sha256=product_digest.hexdigest(),
            created_at=_now_iso(),
        )

    def _persist_success(self, receipt: Receipt) -> None:
        receipt_path = self._receipt_path(receipt, failed=False)
        self._atomic_write_json(receipt_path, receipt.to_dict())
        self._append_ledger(receipt)

    def _persist_failure(self, receipt: Receipt) -> None:
        receipt_path = self._receipt_path(receipt, failed=True)
        self._atomic_write_json(receipt_path, receipt.to_dict())
        self._append_ledger(receipt)

    def _receipt_path(self, receipt: Receipt, *, failed: bool) -> Path:
        root = self.failures_root if failed else self.artifacts_root
        generation = receipt.generation
        if generation is None:
            generation = receipt.target_generation
        if generation is None:
            generation = "unknown"
        directory = root / slugify_name(receipt.name) / str(generation)
        directory.mkdir(parents=True, exist_ok=True)
        return directory / "receipt.json"

    def _append_ledger(self, receipt: Receipt) -> None:
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
            )

    @staticmethod
    def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
