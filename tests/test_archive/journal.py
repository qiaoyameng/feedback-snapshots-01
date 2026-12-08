#  Copyright 2026-Present The CloudEvents Authors
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Crash-safe, newline-framed CloudEvent archive journal.

The journal is a regression fixture: it demonstrates the framing and
durability rules that the archive regression in this package relies on.

Wire layout
-----------
* One structured CloudEvent (``JSONFormat`` bytes) per line, terminated by
  a single ``LF``.  CRLF-framed input is accepted on ingest (the trailing
  ``CR`` is stripped).
* A frame only becomes part of a volume once its terminating ``LF`` has been
  written.  A JSON object that is syntactically closed but lacks the trailing
  delimiter is a partial frame and is never acknowledged or exposed.
* Volumes (segments) are written as ``segment-NNNNNN.open`` and are atomically
  renamed to ``segment-NNNNNN.closed`` only after the data has been flushed and
  fsynced.  The official read path only ever exposes ``.closed`` volumes.
* A process disappearing between the save (fsync of the open volume) and the
  confirm-close (rename) leaves an ``.open`` volume behind.  On the next open
  it is quarantined, never published, and the batch is retried.

The writer is streaming: it never holds a whole volume in memory, and the
reader iterates one line at a time, so resident memory is independent of the
number of archived lines.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from cloudevents.core.formats.json import JSONFormat

DELIMITER: bytes = b"\n"
CARRIAGE_RETURN: bytes = b"\r"
OPEN_SUFFIX = ".open"
CLOSED_SUFFIX = ".closed"
QUARANTINE_SUFFIX = ".quarantine"
SEGMENT_PREFIX = "segment-"

#: Maximum on-disk size of a single frame, including its trailing LF.
MAX_RECORD_BYTES: int = 64 * 1024


class JournalError(Exception):
    """Base class for journal failures."""


class RecordTooLargeError(JournalError):
    """Raised when a frame exceeds ``MAX_RECORD_BYTES``; nothing is written."""


class CorruptRecordError(JournalError):
    """Raised when a complete frame is not a valid structured CloudEvent."""


@dataclass(frozen=True)
class SegmentRef:
    """Metadata describing a sealed volume."""

    index: int
    path: Path
    record_count: int
    size_bytes: int


def split_frames(blob: bytes) -> tuple[list[bytes], bytes]:
    """Split ``blob`` into complete LF-terminated frames and a trailing partial.

    The returned frames have the terminating LF removed but retain any other
    byte verbatim (a trailing CR from CRLF framing is kept here so callers can
    distinguish the two).  The partial is whatever follows the last LF: it may
    be empty, a fragment of a multibyte UTF-8 sequence, or a JSON object that
    closed before its delimiter arrived.
    """
    frames: list[bytes] = []
    cursor = 0
    while True:
        delimiter_at = blob.find(DELIMITER, cursor)
        if delimiter_at < 0:
            return frames, blob[cursor:]
        frames.append(blob[cursor:delimiter_at])
        cursor = delimiter_at + 1


def normalize_frame(frame: bytes) -> bytes:
    """Strip a single trailing CR produced by CRLF framing."""
    if frame.endswith(CARRIAGE_RETURN):
        return frame[:-1]
    return frame


def _fsync_directory(directory: Path) -> None:
    """Fsync a directory so that a rename within it is durable."""
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _segment_index(path: Path) -> int:
    # Quarantine collisions produce names such as segment-000001.2.quarantine,
    # so only the digits immediately after the prefix are significant.
    rest = path.name[len(SEGMENT_PREFIX) :]
    return int(rest.split(".", 1)[0])


def _segment_name(index: int, suffix: str) -> str:
    return f"{SEGMENT_PREFIX}{index:06d}{suffix}"


class Journal:
    """A streaming, crash-safe archive of structured CloudEvents."""

    def __init__(
        self,
        root: Path | str,
        segment_record_limit: int = 1000,
        read_only: bool = False,
    ) -> None:
        if segment_record_limit < 1:
            raise ValueError("segment_record_limit must be positive")
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._format = JSONFormat()
        self._segment_record_limit = segment_record_limit
        self._read_only = read_only
        self._next_index = self._recover()
        if read_only:
            # The official entry opens volumes read-only and never creates an
            # active segment, so reads cannot leave .open files behind.
            self._active_path = None
            self._active = None
            self._active_count = 0
        else:
            self._active_path = self._root / _segment_name(
                self._next_index, OPEN_SUFFIX
            )
            self._active = self._active_path.open("ab")
            self._active_count = 0

    # ------------------------------------------------------------------ #
    # Recovery and segment management
    # ------------------------------------------------------------------ #
    def _recover(self) -> int:
        """Quarantine every unconfirmed volume and return the next index.

        Read-only handles never move files; unconfirmed ``.open`` volumes are
        simply invisible to the official entry, which only globs ``.closed``.
        """
        known_indices: list[int] = []
        for path in self._root.iterdir():
            if not path.name.startswith(SEGMENT_PREFIX):
                continue
            known_indices.append(_segment_index(path))
            if self._read_only or path.suffix != OPEN_SUFFIX:
                continue
            quarantine = path.with_suffix(QUARANTINE_SUFFIX)
            unique = 0
            while quarantine.exists():
                unique += 1
                quarantine = path.with_name(
                    f"{path.stem}.{unique}{QUARANTINE_SUFFIX}"
                )
            os.rename(path, quarantine)
        return max(known_indices, default=0) + 1

    def _roll_segment(self) -> None:
        if self._active is None:
            return
        if self._active_count == 0:
            # Discard an empty active segment rather than seal a zero-record
            # volume or leave a stray .open file behind, then reopen a fresh
            # active segment at the same index.
            self._active.close()
            if self._active_path is not None and self._active_path.exists():
                self._active_path.unlink()
            self._active_path = self._root / _segment_name(
                self._next_index, OPEN_SUFFIX
            )
            self._active = self._active_path.open("ab")
            return
        self._active.flush()
        os.fsync(self._active.fileno())
        self._active.close()
        closed_path = self._root / _segment_name(self._next_index, CLOSED_SUFFIX)
        os.rename(self._active_path, closed_path)
        _fsync_directory(self._root)
        self._next_index += 1
        self._active_path = self._root / _segment_name(self._next_index, OPEN_SUFFIX)
        self._active = self._active_path.open("ab")
        self._active_count = 0

    def commit_segment(self) -> None:
        """Confirm-close the active volume (the durable commit point)."""
        if self._read_only:
            raise JournalError("cannot commit a read-only journal")
        self._roll_segment()

    def close(self) -> None:
        """Seal buffered records and release the open file.

        Unlike a mid-stream rollover, the final close does not reopen an empty
        active segment, so a fully drained journal leaves no ``.open`` file.
        """
        if self._read_only or self._active is None:
            return
        if self._active_count == 0:
            self._active.close()
            if self._active_path is not None and self._active_path.exists():
                self._active_path.unlink()
            self._active = None
            self._active_path = None
            return
        self._roll_segment()
        # _roll_segment reopened a fresh empty active segment; remove it.
        if self._active is not None:
            self._active.close()
        if self._active_path is not None and self._active_path.exists():
            self._active_path.unlink()
        self._active = None
        self._active_path = None

    def __enter__(self) -> "Journal":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Ingest
    # ------------------------------------------------------------------ #
    def _validate(self, frame: bytes) -> None:
        if len(frame) + len(DELIMITER) > MAX_RECORD_BYTES:
            raise RecordTooLargeError(
                f"frame is {len(frame) + 1} bytes, limit is {MAX_RECORD_BYTES}"
            )
        try:
            self._format.read(None, frame)
        except Exception as error:
            raise CorruptRecordError("frame is not a valid CloudEvent") from error

    def _write_frame(self, frame: bytes, roll: bool = True) -> int:
        if self._read_only or self._active is None:
            raise JournalError("cannot write to a read-only journal")
        if roll and self._active_count >= self._segment_record_limit:
            self._roll_segment()
        self._active.write(frame)
        self._active.write(DELIMITER)
        self._active_count += 1
        return self._active_count

    def stage_frame(self, frame: bytes) -> int:
        """Validate, cap-check and persist one frame without committing it.

        The data is flushed to the OS but the volume stays ``.open``: a crash
        at this point is precisely the "saved but not confirm-closed" window.
        Staged frames never roll into a sealed volume, so a killed batch can
        never leak a half-filled volume through the official entry.
        """
        self._validate(frame)
        count = self._write_frame(frame, roll=False)
        self._active.flush()
        os.fsync(self._active.fileno())
        return count

    def append_event(self, event: object) -> int:
        """Serialize one CloudEvent through the real SDK JSONFormat."""
        frame = self._format.write(event)  # type: ignore[arg-type]
        return self._write_frame(frame)

    def ingest(self, chunks: Iterable[bytes]) -> int:
        """Pump arbitrary byte chunks, acknowledging only delimited frames.

        Returns the number of complete frames written.  A trailing partial
        (including a closed JSON object missing its LF) is discarded rather
        than written.  Oversized frames raise ``RecordTooLargeError`` before
        any byte reaches the volume.
        """
        acknowledged = 0
        buffer = bytearray()
        for chunk in chunks:
            buffer.extend(chunk)
            frames, partial = split_frames(bytes(buffer))
            if len(partial) > MAX_RECORD_BYTES:
                raise RecordTooLargeError(
                    f"undelimited frame exceeds {MAX_RECORD_BYTES} bytes"
                )
            for raw_frame in frames:
                frame = normalize_frame(raw_frame)
                self._validate(frame)
                self._write_frame(frame)
                acknowledged += 1
            buffer = bytearray(partial)
        return acknowledged

    # ------------------------------------------------------------------ #
    # Read
    # ------------------------------------------------------------------ #
    def sealed_segments(self) -> list[SegmentRef]:
        refs: list[SegmentRef] = []
        for path in sorted(self._root.glob(f"{SEGMENT_PREFIX}*{CLOSED_SUFFIX}")):
            count = 0
            with path.open("rb") as handle:
                for line in handle:
                    if line.endswith(DELIMITER):
                        count += 1
            refs.append(
                SegmentRef(
                    index=_segment_index(path),
                    path=path,
                    record_count=count,
                    size_bytes=path.stat().st_size,
                )
            )
        return refs

    def read_segment(self, path: Path | str) -> Iterator[object]:
        """Read one volume independently, ignoring all other volumes."""
        with Path(path).open("rb") as handle:
            for line in handle:
                if not line.endswith(DELIMITER):
                    # Syntactically closed JSON without a trailing delimiter is
                    # not an acknowledged frame.
                    continue
                yield self._format.read(None, normalize_frame(line[:-1]))

    def read_all(self) -> Iterator[object]:
        """Stream every sealed volume in volume then line order."""
        for ref in self.sealed_segments():
            yield from self.read_segment(ref.path)

    def audit(self) -> list[str]:
        """Return human-readable integrity issues across sealed volumes."""
        issues: list[str] = []
        for ref in self.sealed_segments():
            with ref.path.open("rb") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.endswith(DELIMITER):
                        issues.append(
                            f"{ref.path.name}:{line_number}: unterminated tail"
                        )
                        continue
                    try:
                        self._format.read(None, normalize_frame(line[:-1]))
                    except Exception as error:  # pragma: no cover - defensive
                        issues.append(f"{ref.path.name}:{line_number}: {error}")
        return issues
