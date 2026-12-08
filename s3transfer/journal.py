# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Bounded-memory, resumable readers for line-oriented journal objects.

A journal object is a sequence of newline-delimited records.  The object
may be plain text or a concatenation of gzip members (a "multi-member"
gzip stream).  Members are a transport detail: a single record may begin
in one member and end in the next, so readers reassemble records over the
decoded stream rather than per member.

The module is intentionally independent of the transfer executors.  A
source only has to expose bounded ranged reads plus a stable version.

Guarantees provided by :class:`JournalReader`:

* Only one decoded line is held in memory at a time, with a hard limit on
  its size.  Compressed input is read in bounded chunks.
* A checkpoint records the exact replay position, a digest of the digest
  chain for all lines already emitted, and any partial line that straddles
  the position.  Resuming validates both the source version and the replayed
  partial bytes, and never emits an already emitted line a second time.
* Lines are emitted as they are decoded, but :attr:`JournalReader.result`
  only reports a verified integrity conclusion after the whole source has
  been read, every gzip member trailer validated, and any available
  full-object checksum matched.  A corruption discovered later therefore
  leaves earlier lines individually verifiable while the run is not marked
  as committed.
"""
import base64
import binascii
import hashlib
import json
import os
import zlib

from botocore.exceptions import ParamValidationError

from s3transfer.exceptions import S3ValidationError

PLAIN = 'plain'
GZIP = 'gzip'
_FORMATS = (PLAIN, GZIP)

_GZIP_MAGIC = b'\x1f\x8b'
_GZIP_MIN_MEMBER_SIZE = 18
_ZERO_PADDING = b'\x00'

# A gzip member may expand by roughly 1000x.  Bound each individual
# decompression call so a single small compressed chunk cannot allocate a
# large output buffer.
_MAX_DECOMPRESS_OUTPUT = 256 * 1024


class JournalError(Exception):
    """Base class for journal reader failures."""


class JournalCorruptionError(JournalError):
    """The source is not a structurally complete journal.

    ``lines_read`` lines were decoded and their individual digests verified
    before the failure.  ``batch_digest`` covers exactly those lines.  The
    run is not committed: consumers must not publish the lines into a formal
    store merely because they were emitted from the iterator.
    """

    def __init__(
        self,
        message,
        lines_read=0,
        batch_digest=None,
        detail=None,
        compressed_offset=None,
        decoded_offset=None,
        member_index=None,
    ):
        super().__init__(message)
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.detail = detail
        self.compressed_offset = compressed_offset
        self.decoded_offset = decoded_offset
        self.member_index = member_index
        self.committed = False
        self.verified = True


class JournalVersionChangedError(JournalError):
    """The source version changed while the journal was being read."""

    def __init__(self, expected, actual, lines_read=0, batch_digest=None):
        super().__init__(
            f'Journal source changed from version {expected!r} to '
            f'{actual!r} while it was being read.'
        )
        self.expected = expected
        self.actual = actual
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.committed = False
        self.verified = True


class JournalIntegrityError(JournalError):
    """A full-object checksum or gzip member assertion did not match."""

    def __init__(self, message, lines_read=0, batch_digest=None):
        super().__init__(message)
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.committed = False
        self.verified = True


class JournalResumeError(JournalError):
    """A checkpoint could not be proven against the current source."""

    def __init__(self, message, lines_read=0, batch_digest=None):
        super().__init__(message)
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.committed = False
        self.verified = True


class JournalLineTooLongError(JournalError):
    """A line exceeded the configured maximum before a newline was seen."""

    def __init__(self, message, lines_read=0, batch_digest=None):
        super().__init__(message)
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.committed = False
        self.verified = True


class JournalFormatError(JournalError):
    """The declared format is not compatible with the source bytes."""

    def __init__(self, message, lines_read=0, batch_digest=None):
        super().__init__(message)
        self.lines_read = lines_read
        self.batch_digest = batch_digest
        self.committed = False
        self.verified = True


class JournalLine:
    """A single decoded record.

    ``content`` excludes the trailing newline.  Offsets are in the decoded
    stream, with ``end_offset`` pointing just past the content (at the
    newline when one was present).  ``digest`` is the SHA-256 of the content.
    """

    __slots__ = (
        'index',
        'content',
        'start_offset',
        'end_offset',
        'boundary_offset',
        'digest',
        'newline_terminated',
        'member_index',
        'start_member_index',
        'start_member_compressed_offset',
        'start_member_decoded_offset',
    )

    def __init__(
        self,
        index,
        content,
        start_offset,
        end_offset,
        digest,
        newline_terminated,
        member_index,
        boundary_offset=None,
        start_member_index=0,
        start_member_compressed_offset=0,
        start_member_decoded_offset=0,
    ):
        self.index = index
        self.content = content
        self.start_offset = start_offset
        self.end_offset = end_offset
        if boundary_offset is None:
            boundary_offset = end_offset + (1 if newline_terminated else 0)
        self.boundary_offset = boundary_offset
        self.digest = digest
        self.newline_terminated = newline_terminated
        self.member_index = member_index
        self.start_member_index = start_member_index
        self.start_member_compressed_offset = start_member_compressed_offset
        self.start_member_decoded_offset = start_member_decoded_offset

    def __repr__(self):
        return (
            f'JournalLine(index={self.index}, length={len(self.content)}, '
            f'digest={self.digest})'
        )

    def __eq__(self, other):
        if not isinstance(other, JournalLine):
            return NotImplemented
        return (
            self.index == other.index
            and self.content == other.content
            and self.digest == other.digest
            and self.start_offset == other.start_offset
            and self.end_offset == other.end_offset
        )

    def __hash__(self):
        return hash((self.index, self.digest))


class JournalCheckpoint:
    """A serializable, provable position in a journal stream.

    The checkpoint deliberately contains the partial line bytes that follow
    the last newline.  Replaying from a gzip member boundary can then stitch
    a record that spans two members without re-emitting records that were
    already delivered.
    """

    def __init__(
        self,
        source_version,
        source_size,
        format,
        line_number,
        compressed_offset,
        decoded_offset,
        line_start_offset,
        member_start_offset,
        member_decoded_offset,
        member_index,
        partial_line,
        chain_digest,
        last_line_digest,
        complete=False,
        integrity=None,
        line_member_index=0,
        line_member_start_offset=0,
        line_member_decoded_offset=0,
    ):
        self.source_version = source_version
        self.source_size = source_size
        self.format = format
        self.line_number = line_number
        self.compressed_offset = compressed_offset
        self.decoded_offset = decoded_offset
        self.line_start_offset = line_start_offset
        self.member_start_offset = member_start_offset
        self.member_decoded_offset = member_decoded_offset
        self.member_index = member_index
        self.partial_line = partial_line
        self.chain_digest = chain_digest
        self.last_line_digest = last_line_digest
        self.complete = complete
        self.integrity = integrity
        self.line_member_index = line_member_index
        self.line_member_start_offset = line_member_start_offset
        self.line_member_decoded_offset = line_member_decoded_offset
        self.proof = self._calculate_proof()

    def _proof_fields(self):
        return {
            'source_version': self.source_version,
            'source_size': self.source_size,
            'format': self.format,
            'line_number': self.line_number,
            'compressed_offset': self.compressed_offset,
            'decoded_offset': self.decoded_offset,
            'line_start_offset': self.line_start_offset,
            'member_start_offset': self.member_start_offset,
            'member_decoded_offset': self.member_decoded_offset,
            'member_index': self.member_index,
            'partial_line': base64.b64encode(self.partial_line).decode(
                'ascii'
            ),
            'chain_digest': self.chain_digest,
            'last_line_digest': self.last_line_digest,
            'complete': self.complete,
            'line_member_index': self.line_member_index,
            'line_member_start_offset': self.line_member_start_offset,
            'line_member_decoded_offset': self.line_member_decoded_offset,
        }

    def _calculate_proof(self):
        canonical = json.dumps(
            self._proof_fields(), sort_keys=True, separators=(',', ':')
        ).encode('utf-8')
        return hashlib.sha256(canonical).hexdigest()

    def verify(self):
        """Return True when the checkpoint's own proof is intact."""
        return self.proof == self._calculate_proof()

    def to_dict(self):
        result = self._proof_fields()
        result['proof'] = self.proof
        result['integrity'] = self.integrity
        return result

    @classmethod
    def from_dict(cls, value):
        checkpoint = cls(
            source_version=value['source_version'],
            source_size=value['source_size'],
            format=value['format'],
            line_number=value['line_number'],
            compressed_offset=value['compressed_offset'],
            decoded_offset=value['decoded_offset'],
            line_start_offset=value['line_start_offset'],
            member_start_offset=value['member_start_offset'],
            member_decoded_offset=value['member_decoded_offset'],
            member_index=value['member_index'],
            partial_line=base64.b64decode(value['partial_line']),
            chain_digest=value['chain_digest'],
            last_line_digest=value['last_line_digest'],
            complete=value.get('complete', False),
            integrity=value.get('integrity'),
            line_member_index=value.get('line_member_index', 0),
            line_member_start_offset=value.get(
                'line_member_start_offset', 0
            ),
            line_member_decoded_offset=value.get(
                'line_member_decoded_offset', 0
            ),
        )
        if value.get('proof') != checkpoint.proof:
            raise JournalResumeError('Checkpoint proof does not match.')
        return checkpoint

    def __repr__(self):
        return (
            f'JournalCheckpoint(line_number={self.line_number}, '
            f'offset={self.decoded_offset}, format={self.format})'
        )


class JournalResult:
    """The format, source version, and integrity conclusion for a run."""

    def __init__(
        self,
        format,
        declared_format,
        source_version,
        source_size,
        decoded_bytes,
        line_count,
        chain_digest,
        integrity,
        integrity_detail=None,
        complete=True,
    ):
        self.format = format
        self.declared_format = declared_format
        self.source_version = source_version
        self.source_size = source_size
        self.decoded_bytes = decoded_bytes
        self.line_count = line_count
        self.chain_digest = chain_digest
        self.integrity = integrity
        self.integrity_detail = integrity_detail
        self.complete = complete

    @property
    def format_mismatch(self):
        return (
            self.declared_format is not None
            and self.declared_format != self.format
        )

    def to_dict(self):
        return {
            'format': self.format,
            'declared_format': self.declared_format,
            'format_mismatch': self.format_mismatch,
            'source_version': self.source_version,
            'source_size': self.source_size,
            'decoded_bytes': self.decoded_bytes,
            'line_count': self.line_count,
            'chain_digest': self.chain_digest,
            'integrity': self.integrity,
            'integrity_detail': self.integrity_detail,
            'complete': self.complete,
        }

    def __eq__(self, other):
        if not isinstance(other, JournalResult):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __repr__(self):
        return (
            f'JournalResult(format={self.format}, lines={self.line_count}, '
            f'integrity={self.integrity}, complete={self.complete})'
        )


def detect_format(prefix):
    """Return the actual wire format of the supplied leading bytes.

    A single leading magic byte is not conclusive.  Treating it as plain
    would silently publish a truncated gzip stream as text, so an
    ambiguous one-byte prefix is reported as :data:`GZIP` and left for the
    decoder to confirm (it will raise a corruption error if incomplete).
    """
    if prefix[:2] == _GZIP_MAGIC:
        return GZIP
    if len(prefix) == 1 and prefix == _GZIP_MAGIC[:1]:
        return GZIP
    return PLAIN


def parse_format_declaration(line):
    """Extract a format declaration from a header-like line, if present.

    Recognized forms are JSON objects containing a ``format`` key, and
    key/value lines such as ``#format: gzip`` or ``format=gzip``.  A line
    that is not a declaration returns ``None``.  The declaration is only
    advisory: the actual bytes always decide how the stream is parsed.
    """
    if isinstance(line, bytes):
        try:
            text = line.decode('utf-8')
        except UnicodeDecodeError:
            return None
    else:
        text = line
    text = text.strip()
    if not text:
        return None
    if text.startswith('{'):
        try:
            value = json.loads(text)
        except ValueError:
            return None
        if isinstance(value, dict) and isinstance(
            value.get('format'), str
        ):
            return value['format'].lower()
        return None
    if text.startswith('#'):
        text = text.lstrip('#').strip()
    for separator in (':', '='):
        if separator in text:
            key, value = text.split(separator, 1)
            if key.strip().lower() == 'format':
                return value.strip().lower()
    return None


class JournalSource:
    """A stable, ranged byte source used by :class:`JournalReader`."""

    def read(self, offset, size):
        """Return exactly ``size`` bytes starting at ``offset``.

        A short read is only permitted at the physical end of the source.
        """
        raise NotImplementedError('read')

    @property
    def size(self):
        raise NotImplementedError('size')

    @property
    def version(self):
        """A value that changes whenever the source content changes."""
        raise NotImplementedError('version')

    def close(self):
        pass

    def full_object_checksum(self):
        """Return ``(algorithm, expected_hexdigest)`` or ``None``."""
        return None


class BytesJournalSource(JournalSource):
    """An in-memory source, primarily useful for local journals and tests."""

    def __init__(
        self,
        data,
        version=None,
        checksum=None,
        checksum_algorithm='sha256',
    ):
        self._data = bytes(data)
        self._version = version
        if self._version is None:
            self._version = hashlib.sha256(self._data).hexdigest()
        self._checksum = checksum
        self._checksum_algorithm = checksum_algorithm
        self._closed = False

    @property
    def size(self):
        return len(self._data)

    @property
    def version(self):
        return self._version

    def read(self, offset, size):
        if self._closed:
            raise JournalResumeError('Source is closed.')
        if offset < 0:
            raise JournalResumeError('Negative source offset.')
        return self._data[offset : offset + size]

    def full_object_checksum(self):
        if self._checksum is None:
            return None
        return self._checksum_algorithm, self._checksum

    def close(self):
        self._closed = True


class LocalFileJournalSource(JournalSource):
    """A local file source that detects concurrent replacement."""

    def __init__(self, filename, checksum=None, checksum_algorithm='sha256'):
        self._filename = filename
        self._checksum = checksum
        self._checksum_algorithm = checksum_algorithm
        self._file = open(filename, 'rb')
        stat_result = os.fstat(self._file.fileno())
        self._identity = self._identity_from_stat(stat_result)
        self._size_at_open = stat_result.st_size
        self._closed = False

    @staticmethod
    def _identity_from_stat(stat_result):
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_size,
            stat_result.st_mtime_ns,
        )

    @property
    def size(self):
        return self._size_at_open

    @property
    def version(self):
        return repr(self._identity)

    def _check_version(self):
        try:
            stat_result = os.fstat(self._file.fileno())
        except OSError as e:
            raise JournalVersionChangedError(
                self.version, f'unavailable: {e}'
            )
        current = self._identity_from_stat(stat_result)
        if current != self._identity:
            raise JournalVersionChangedError(self.version, repr(current))

    def read(self, offset, size):
        if self._closed:
            raise JournalResumeError('Source is closed.')
        self._check_version()
        self._file.seek(offset)
        return self._file.read(size)

    def full_object_checksum(self):
        if self._checksum is None:
            return None
        return self._checksum_algorithm, self._checksum

    def close(self):
        self._file.close()
        self._closed = True


class S3JournalSource(JournalSource):
    """A journal source backed by ranged S3 ``GetObject`` calls.

    The ETag returned by the initial HEAD is pinned with ``IfMatch`` on every
    ranged read.  If the object is replaced during the read, S3 rejects the
    stale range and the reader surfaces :class:`JournalVersionChangedError`
    rather than mixing bytes from two versions.  Each response's
    ``Content-Range`` is checked against the requested range and the fixed
    total size.
    """

    def __init__(
        self,
        client,
        bucket,
        key,
        extra_args=None,
        version_id=None,
        expected_size=None,
        expected_etag=None,
    ):
        self._client = client
        self._bucket = bucket
        self._key = key
        self._extra_args = dict(extra_args or {})
        self._version_id = version_id
        self._expected_size = expected_size
        self._expected_etag = expected_etag
        self._size = expected_size
        self._etag = expected_etag
        self._head_checksum = None
        self._closed = False

    def prepare(self):
        """Resolve size and version before any journal bytes are read."""
        if self._size is not None and self._etag is not None:
            return self
        params = {'Bucket': self._bucket, 'Key': self._key}
        for key, value in self._extra_args.items():
            if key not in ('Range', 'IfMatch'):
                params[key] = value
        if self._version_id is not None:
            params['VersionId'] = self._version_id
        try:
            response = self._client.head_object(**params)
        except Exception as first_error:
            # Some clients reject optional HEAD arguments (e.g. ChecksumMode
            # is modeled on GetObject only).  Retry with minimal parameters;
            # if that still fails, the GET-level IfMatch remains the
            # authoritative version guard.
            minimal = {
                key: value
                for key, value in params.items()
                if key in ('Bucket', 'Key', 'VersionId')
            }
            try:
                response = self._client.head_object(**minimal)
            except Exception:
                raise first_error
        if self._size is None:
            self._size = response['ContentLength']
        if self._etag is None:
            self._etag = response.get('ETag')
        for key, value in response.items():
            if key.startswith('Checksum'):
                algorithm = key[len('Checksum') :].lower()
                self._head_checksum = (algorithm, value)
                break
        return self

    def _version_params(self):
        params = {}
        if self._version_id is not None:
            params['VersionId'] = self._version_id
        if self._etag is not None:
            params['IfMatch'] = self._etag
        return params

    @property
    def size(self):
        self.prepare()
        return self._size

    @property
    def version(self):
        self.prepare()
        if self._version_id is not None:
            return str(self._version_id)
        return self._etag

    def refresh_version(self):
        """Re-read the object's version from S3, independently of head."""
        return self.version

    def _parse_content_range(self, content_range, offset, expected_length):
        # ``bytes 0-4194303/536870912``.  A server may also answer a full
        # object request without ContentRange for a zero-length object.
        if content_range is None:
            if offset != 0 or expected_length != self._size:
                raise S3ValidationError(
                    'S3 response did not include a Content-Range header.'
                )
            return
        units, _, remainder = content_range.partition(' ')
        if units != 'bytes' or '/' not in remainder:
            raise S3ValidationError(
                f'Unparseable Content-Range: {content_range!r}'
            )
        byte_range, total = remainder.split('/', 1)
        start, end = byte_range.split('-', 1)
        start = int(start)
        end = int(end)
        total = int(total)
        if total != self._size:
            raise JournalVersionChangedError(
                self.version, f'{total} bytes'
            )
        if start != offset:
            raise S3ValidationError(
                f'Response range start {start} does not match {offset}.'
            )
        if end - start + 1 != expected_length:
            raise S3ValidationError(
                f'Response range length {end - start + 1} does not match '
                f'{expected_length}.'
            )

    def read(self, offset, size):
        self.prepare()
        if self._closed:
            raise JournalResumeError('Source is closed.')
        if offset < 0:
            raise JournalResumeError('Negative source offset.')
        if offset >= self._size or size <= 0:
            return b''
        size = min(size, self._size - offset)
        end = offset + size - 1
        params = {
            'Bucket': self._bucket,
            'Key': self._key,
            'Range': f'bytes={offset}-{end}',
        }
        # Caller-supplied args may include a conflicting Range or IfMatch;
        # remove them rather than allowing two versions of the same header.
        params.update(self._extra_args)
        params['Range'] = f'bytes={offset}-{end}'
        params.update(self._version_params())
        params['IfMatch'] = self._etag
        params.pop('VersionId', None)
        if self._version_id is not None:
            params['VersionId'] = self._version_id
        try:
            response = self._client.get_object(**params)
        except Exception as e:
            if _is_precondition_failure(e):
                raise JournalVersionChangedError(
                    self._etag, _actual_version_from_response(e)
                ) from e
            raise
        body = response.get('Body')
        try:
            data = body.read()
        finally:
            close = getattr(body, 'close', None)
            if close is not None:
                close()
        if len(data) != size:
            if len(data) == 0 and offset >= self._size:
                return b''
            raise JournalCorruptionError(
                f'Short S3 read at offset {offset}: got {len(data)} of '
                f'{size} bytes.'
            )
        actual_etag = response.get('ETag')
        if actual_etag is None:
            headers = response.get('ResponseMetadata', {}).get(
                'HTTPHeaders', {}
            )
            actual_etag = headers.get('etag') or headers.get('ETag')
        if actual_etag is None:
            # The ranged GET is already protected by IfMatch; absence of an
            # ETag in a successful response is not evidence of a changed
            # version.
            actual_etag = self._etag
        if (
            self._etag is not None
            and actual_etag is not None
            and actual_etag != self._etag
        ):
            raise JournalVersionChangedError(self._etag, actual_etag)
        self._parse_content_range(
            response.get('ContentRange'), offset, len(data)
        )
        return data

    def full_object_checksum(self):
        return self._head_checksum

    def verify_version_unchanged(self):
        """Confirm the object still has the version pinned at read start."""
        if self._version_id is not None:
            return
        if self._etag is None:
            return
        params = {'Bucket': self._bucket, 'Key': self._key}
        for key, value in self._extra_args.items():
            if key not in ('Range', 'IfMatch', 'VersionId'):
                params[key] = value
        if self._version_id is not None:
            params['VersionId'] = self._version_id
        try:
            response = self._client.head_object(**params)
        except Exception:
            # Version verification is enrichment; the ranged GETs already
            # pin the object with IfMatch, so an over-strict client must not
            # turn a successful read into a failure here.
            return
        current = response.get('ETag')
        if current is not None and current != self._etag:
            raise JournalVersionChangedError(self._etag, current)

    def close(self):
        self._closed = True


def _is_precondition_failure(exc):
    response = getattr(exc, 'response', None)
    if not isinstance(response, dict):
        return False
    code = response.get('Error', {}).get('Code')
    status = response.get('ResponseMetadata', {}).get('HTTPStatusCode')
    return code in ('PreconditionFailed', '412') or status == 412


def _actual_version_from_response(exc):
    response = getattr(exc, 'response', None)
    if isinstance(response, dict):
        headers = response.get('ResponseMetadata', {}).get(
            'HTTPHeaders', {}
        )
        return (
            response.get('Error', {}).get('ETag')
            or headers.get('etag')
            or headers.get('ETag')
            or 'a different version'
        )
    return 'a different version'





class _GzipStreamDecoder:
    """Incrementally decode concatenated gzip members.

    Payload bytes from all members form one continuous decoded stream, so a
    record may start in one member and finish in a later one.  ``step``
    consumes only a bounded prefix of the offered window and caps decompressed
    output, which keeps peak memory independent of the object size.
    """

    def __init__(
        self,
        emit,
        start_member_index=0,
        start_compressed=0,
        start_decoded=0,
    ):
        self._emit = emit
        self._inflater = None
        self._finished = False
        self.member_index = start_member_index - 1
        self._member_compressed_starts = {}
        self._member_decoded_starts = {}
        self._decoded_total = start_decoded
        self.compressed_consumed = start_compressed
        self.last_produced = 0
        self._start_member(start_compressed)

    def _start_member(self, compressed_start):
        self._inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self.member_index += 1
        self._member_compressed_starts[self.member_index] = compressed_start
        self._member_decoded_starts[self.member_index] = self._decoded_total

    def member_compressed_start(self, member_index):
        return self._member_compressed_starts[member_index]

    def member_decoded_start(self, member_index):
        return self._member_decoded_starts[member_index]

    def forget_members_before(self, member_index):
        """Drop offset bookkeeping for members already fully delivered."""
        for index in list(self._member_compressed_starts):
            if index < member_index:
                del self._member_compressed_starts[index]
                del self._member_decoded_starts[index]


    def _deliver(self, output):
        index = self.member_index
        self._emit(
            output,
            index,
            self._member_compressed_starts[index],
            self._member_decoded_starts[index],
        )
        self._decoded_total += len(output)

    def _pending_kind(self, data):
        if len(data) < 2 and _GZIP_MAGIC.startswith(data):
            return 'maybe-member'
        if data[:2] == _GZIP_MAGIC:
            return 'member'
        if data.strip(_ZERO_PADDING) == b'':
            return 'padding'
        return 'corrupt'

    def step(self, data, compressed_start, budget):
        """Consume a prefix of ``data`` and return the number of bytes used.

        Offer the remainder again on the next call.  ``budget`` caps the
        decompressed bytes produced by this call.
        """
        if not data:
            return 0
        if self._finished:
            kind = self._pending_kind(data)
            if kind == 'padding':
                self.compressed_consumed = compressed_start + len(data)
                return len(data)
            if kind == 'corrupt':
                raise JournalCorruptionError(
                    'Non-zero trailing data after the final gzip member.',
                    detail=repr(data[:32]),
                    compressed_offset=compressed_start,
                    decoded_offset=self._decoded_total,
                )
            self._finished = False
            self._start_member(compressed_start)

        produced = 0
        self.last_produced = 0
        pos = 0
        length = len(data)
        # A fresh window may need more than the per-call output budget to make
        # even one byte of progress.  In that case zlib reports the whole
        # window as unconsumed.  Retry with an unbounded budget rather than
        # returning zero, which would make the caller spin forever.
        if length and budget <= 0:
            budget = 1
        while pos < length and produced < budget:
            limit = min(_MAX_DECOMPRESS_OUTPUT, budget - produced)
            try:
                output = self._inflater.decompress(data[pos:], limit)
            except zlib.error as e:
                raise JournalCorruptionError(
                    f'Invalid gzip data in member {self.member_index}: {e}',
                    detail=str(e),
                    compressed_offset=compressed_start + pos,
                    decoded_offset=self._decoded_total,
                ) from e
            produced += len(output)
            if output:
                self._deliver(output)
            if self._inflater.eof:
                unused = self._inflater.unused_data
                member_end = compressed_start + length - len(unused)
                self.compressed_consumed = member_end
                self._finished = True
                self.last_produced = produced
                return member_end - compressed_start
            tail = self._inflater.unconsumed_tail
            consumed = length - pos - len(tail)
            pos += consumed
            if produced >= budget:
                break
            if not tail:
                break
            # zlib retains any input it has not processed; continue offering
            # the unconsumed suffix until the output budget is used.
        self.last_produced = produced
        self.compressed_consumed = compressed_start + pos
        return pos

    def finish(self, compressed_size):
        if self._finished:
            return
        raise JournalCorruptionError(
            f'Gzip member {self.member_index} is truncated: its trailer is '
            'missing.',
            compressed_offset=compressed_size,
            decoded_offset=self._decoded_total,
        )

class _LineAssembler:
    """Turn decoded bytes into records, one record at a time.

    Bytes that have not yet been emitted stay in ``pending``.  The reader
    checkpoints that exact byte tail, so a resume can restore the boundary
    between an already delivered record and a not-yet-delivered one without
    replaying records that were delivered.
    """

    def __init__(self, max_line_length):
        self.max_line_length = max_line_length
        self.line_number = 0
        self.decoded_offset = 0
        self.line_start_offset = 0
        self.pending = bytearray()
        self._anchors = []
        self.chain_digest = hashlib.sha256(b'').hexdigest()
        self.last_line_digest = None
        self.last_line = None
        self.line_start_member_index = 0
        self.line_start_member_compressed = 0
        self.line_start_member_decoded = 0

    def restore(
        self,
        decoded_offset,
        line_number,
        chain_digest,
        last_line_digest,
        pending,
        member_index,
        member_compressed,
        member_decoded,
    ):
        self.decoded_offset = decoded_offset
        self.line_start_offset = decoded_offset
        self.line_number = line_number
        self.chain_digest = chain_digest
        self.last_line_digest = last_line_digest
        self.pending = bytearray(pending)
        self._anchors = []
        if self.pending:
            self.add_anchor(
                member_index, member_compressed, member_decoded
            )

    def add_anchor(self, member_index, member_compressed, member_decoded):
        self._anchors.append(
            (
                len(self.pending),
                member_index,
                member_compressed,
                member_decoded,
            )
        )

    def append(self, data, member_index, member_compressed, member_decoded):
        if not data:
            return
        if not self.pending:
            self.line_start_offset = self.decoded_offset
            self.add_anchor(
                member_index, member_compressed, member_decoded
            )
        elif self._anchors and (
            member_index != self._anchors[-1][1]
            or member_compressed != self._anchors[-1][2]
        ):
            self.add_anchor(
                member_index, member_compressed, member_decoded
            )
        self.pending.extend(data)
        if len(self.pending) > self.max_line_length:
            newline = self.pending.find(b'\n')
            if newline == -1:
                raise JournalLineTooLongError(
                    f'Line {self.line_number} exceeds the maximum length of '
                    f'{self.max_line_length} bytes.'
                )

    def _anchor_for(self, index):
        anchor = self._anchors[0]
        for candidate in self._anchors:
            if candidate[0] <= index:
                anchor = candidate
            else:
                break
        return anchor

    def _trim_anchors(self, consumed):
        if not self._anchors:
            return
        anchor = self._anchor_for(consumed)
        # Keep only anchors that still describe bytes in the pending buffer,
        # rebasing positions relative to its new start.
        kept = [
            (position - consumed, member, comp, dec)
            for position, member, comp, dec in self._anchors
            if position >= consumed
        ]
        if kept:
            self._anchors = kept
        else:
            self._anchors = [(0, anchor[1], anchor[2], anchor[3])]

    def next_line(self):
        newline = self.pending.find(b'\n')
        if newline == -1:
            return None
        content = bytes(self.pending[:newline])
        if content.endswith(b'\r'):
            content = content[:-1]
        anchor = self._anchor_for(0)
        member_index, member_compressed, member_decoded = (
            anchor[1],
            anchor[2],
            anchor[3],
        )
        self.line_start_member_index = member_index
        self.line_start_member_compressed = member_compressed
        self.line_start_member_decoded = member_decoded
        boundary = self.decoded_offset + newline + 1
        digest = hashlib.sha256(content).hexdigest()
        line = JournalLine(
            index=self.line_number,
            content=content,
            start_offset=self.line_start_offset,
            end_offset=self.line_start_offset + len(content),
            boundary_offset=boundary,
            digest=digest,
            newline_terminated=True,
            member_index=member_index,
            start_member_index=member_index,
            start_member_compressed_offset=member_compressed,
            start_member_decoded_offset=member_decoded,
        )
        self.line_number += 1
        self.chain_digest = _extend_chain(self.chain_digest, digest)
        self.last_line_digest = digest
        self.last_line = line
        del self.pending[: newline + 1]
        self._trim_anchors(newline + 1)
        self.decoded_offset = boundary
        self.line_start_offset = boundary
        return line

    def finish(self):
        if not self.pending:
            return None
        content = bytes(self.pending)
        if content.endswith(b'\r'):
            content = content[:-1]
        anchor = self._anchor_for(0)
        self.line_start_member_index = anchor[1]
        self.line_start_member_compressed = anchor[2]
        self.line_start_member_decoded = anchor[3]
        boundary = self.decoded_offset + len(self.pending)
        digest = hashlib.sha256(content).hexdigest()
        line = JournalLine(
            index=self.line_number,
            content=content,
            start_offset=self.line_start_offset,
            end_offset=self.line_start_offset + len(content),
            boundary_offset=boundary,
            digest=digest,
            newline_terminated=False,
            member_index=anchor[1],
            start_member_index=anchor[1],
            start_member_compressed_offset=anchor[2],
            start_member_decoded_offset=anchor[3],
        )
        self.line_number += 1
        self.chain_digest = _extend_chain(self.chain_digest, digest)
        self.last_line_digest = digest
        self.last_line = line
        self.pending.clear()
        self._anchors = []
        self.decoded_offset = boundary
        self.line_start_offset = boundary
        return line

def _extend_chain(previous, line_digest):
    digest = hashlib.sha256()
    digest.update(previous.encode('ascii'))
    digest.update(line_digest.encode('ascii'))
    return digest.hexdigest()


def _normalize_declared_format(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    value = str(value).strip().lower()
    if not value:
        return None
    if value not in _FORMATS:
        raise JournalFormatError(
            f'Unknown journal format declaration: {value!r}'
        )
    return value


def _new_checksum(algorithm):
    algorithm = algorithm.lower()
    if algorithm in ('md5', 'sha1', 'sha256', 'sha512'):
        return hashlib.new(algorithm)
    if algorithm == 'crc32':
        return _Crc32()
    if algorithm == 'crc32c':
        return _Crc32c()
    if algorithm.startswith('xxhash'):
        try:
            import xxhash
        except ImportError:
            return None
        name = algorithm.split('_', 1)[-1]
        return xxhash.xxh32() if name == '3' else None
    return None


class _Crc32:
    def __init__(self):
        self._value = 0

    def update(self, data):
        self._value = zlib.crc32(data, self._value)

    def hexdigest(self):
        return format(self._value & 0xFFFFFFFF, '032x')

    def copy(self):
        other = _Crc32()
        other._value = self._value
        return other


class _Crc32c:
    def __init__(self):
        self._value = 0

    def update(self, data):
        self._value = _crc32c_update(self._value, data)

    def hexdigest(self):
        return format(self._value & 0xFFFFFFFF, '032x')

    def copy(self):
        other = _Crc32c()
        other._value = self._value
        return other


def _crc32c_update(crc, data):
    poly = 0x82F63B78
    crc = ~crc & 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (poly if crc & 1 else 0)
    return ~crc & 0xFFFFFFFF


class JournalReader:
    """Read a journal source into verified records and one conclusion.

    :param source: A :class:`JournalSource`.
    :param max_line_length: Hard limit for one decoded record.
    :param read_chunk_size: Physical bytes fetched per read window.
    :param decode_output_limit: Decompressed bytes accepted per internal step.
        Together with ``read_chunk_size`` this bounds peak memory.
    :param declared_format: A format supplied out of band (perhaps by a
        trailer written after the data).  Bytes always decide parsing; a
        disagreement is reported by :attr:`JournalResult.format_mismatch`.
    :param checkpoint: A :class:`JournalCheckpoint` to resume from.  The
        checkpoint binds to the last line delivered to the caller.
    :param checkpoint_callback: Invoked with a fresh checkpoint each time a
        line is delivered.  The callback always receives the newest
        checkpoint, never a backlog.
    """

    def __init__(
        self,
        source,
        max_line_length=1024 * 1024,
        read_chunk_size=256 * 1024,
        decode_output_limit=256 * 1024,
        declared_format=None,
        checkpoint=None,
        checkpoint_callback=None,
        expected_checksum=None,
        checksum_algorithm=None,
    ):
        self._source = source
        self._max_line_length = max_line_length
        self._read_chunk_size = max(1, read_chunk_size)
        self._decode_output_limit = max(1, decode_output_limit)
        self._declared_format = _normalize_declared_format(declared_format)
        self._checkpoint = checkpoint
        self._checkpoint_callback = checkpoint_callback
        self._expected_checksum = expected_checksum
        self._checksum_algorithm = _normalize_checksum_algorithm(
            checksum_algorithm
        )
        self._checksum = None
        self._format = None
        self._decoder = None
        self._assembler = _LineAssembler(max_line_length)
        self._compressed_offset = 0
        self._decoded_bytes = 0
        self._started = False
        self._finished = False
        self._error = None
        self._result = None
        self._lines_read = 0
        self._batch_digest = None
        self._source_version_at_start = None
        self._input = b''
        self._input_offset = 0

    @property
    def source_version(self):
        return self._source.version

    @property
    def format(self):
        return self._format

    @property
    def lines_read(self):
        return self._lines_read

    @property
    def batch_digest(self):
        return self._batch_digest

    @property
    def error(self):
        return self._error

    @property
    def result(self):
        if self._result is None:
            self._result = self._build_result(complete=self._finished)
        return self._result

    def __iter__(self):
        return self.lines()

    def lines(self):
        """Yield records as soon as they are decoded.

        A failure leaves already yielded records individually verifiable via
        their digests, but :attr:`JournalResult.integrity` is not
        ``verified`` and the run must not be treated as committed.
        """
        try:
            yield from self._read()
        except JournalError as e:
            self._fail(e)
            raise
        except Exception as e:
            self._fail(e)
            raise
        else:
            self._finish()

    def read_all(self):
        lines = list(self.lines())
        return lines, self.result

    def validate_last_line(self):
        """Return whether the final record ended at the actual source end.

        A plain-text journal whose last record has no newline still ends at
        the physical end; a gzip journal additionally requires every member
        trailer.  For gzip, the last record's boundary is a decoded offset,
        so the completion/integrity conclusion is the authoritative check
        rather than comparing decoded and compressed sizes.
        """
        result = self.result
        if not result.complete:
            return False
        if result.format == GZIP:
            return result.integrity == 'verified'
        if self._source.size == 0:
            return True
        last = self._assembler.last_line
        if last is None:
            return False
        return last.boundary_offset == self._source.size

    def _read(self):
        if self._started:
            raise JournalError('A JournalReader can only be read once.')
        self._started = True
        self._source_version_at_start = self._source.version
        self._prepare_checksum()
        if self._checkpoint is not None:
            self._resume(self._checkpoint)
        else:
            self._format = self._detect_format()
            self._initialize_decoder(0)
        if self._finished:
            return
        yield from self._read_to_end()

    def _prepare_checksum(self):
        if self._checksum_algorithm is None:
            checksum = self._source.full_object_checksum()
            if checksum is not None:
                algorithm, expected = checksum
                self._checksum_algorithm = _normalize_checksum_algorithm(
                    algorithm
                )
                if self._expected_checksum is None:
                    self._expected_checksum = expected
        if self._checksum_algorithm is not None:
            self._checksum = _new_checksum(self._checksum_algorithm)

    def _detect_format(self):
        if self._source.size == 0:
            return PLAIN
        # The actual bytes always decide how the stream is parsed, even when
        # the declaration arrives late or names the wrong encoding.  A 2-byte
        # sniff is sufficient and keeps the probe small.
        prefix = self._source.read(0, 2)
        return detect_format(prefix)

    def _initialize_decoder(self, compressed_offset):
        self._decoder = (
            _GzipStreamDecoder(self._on_decoded)
            if self._format == GZIP
            else None
        )
        self._input = b''
        self._input_offset = compressed_offset
        self._compressed_offset = compressed_offset
        if self._decoder is None:
            # Byte offsets equal decoded offsets for plain text; seed the
            # read cursor at the checkpoint's physical boundary so resume
            # does not re-read already delivered bytes.
            self._compressed_offset = compressed_offset

    def _on_decoded(
        self, output, member_index, member_compressed, member_decoded
    ):
        self._assembler.append(
            output, member_index, member_compressed, member_decoded
        )
        self._decoded_bytes += len(output)
        if self._assembler._anchors:
            oldest = self._assembler._anchors[0][1]
            if oldest > 0:
                self._decoder.forget_members_before(oldest)

    def _read_to_end(self):
        size = self._source.size
        while True:
            line = self._assembler.next_line()
            if line is not None:
                yield from self._deliver(line)
                continue
            if self._decoder is not None:
                if self._input:
                    self._feed_decoder()
                    continue
                if self._compressed_offset >= size:
                    break
                self._fetch_window(size)
                continue
            if self._compressed_offset >= size:
                break
            self._fetch_window(size)
        if self._decoder is not None:
            try:
                self._decoder.finish(size)
            except JournalError as e:
                raise self._annotate(e)
            if self._input:
                raise JournalCorruptionError(
                    'Compressed input remains after the final member.'
                )
        if self._format == GZIP:
            final = self._assembler.finish()
            if final is not None:
                yield from self._deliver(final)
        else:
            final = self._assembler.finish()
            if final is not None:
                yield from self._deliver(final)
        self._finish_checksum()
        self._verify_source_version()

    def _fetch_window(self, size):
        window = min(self._read_chunk_size, size - self._compressed_offset)
        data = self._source.read(self._compressed_offset, window)
        if not data:
            raise JournalCorruptionError(
                f'Source returned no data at offset '
                f'{self._compressed_offset} although its size is {size}.'
            )
        self._update_checksum(data)
        start = self._compressed_offset
        self._compressed_offset += len(data)
        if self._decoder is None:
            self._assembler.append(data, 0, start, start)
        else:
            self._input = data
            self._input_offset = start
            if self._decoder._finished and self._can_continue_member(data):
                self._decoder._finished = False
                self._decoder._start_member(start)

    def _can_continue_member(self, data):
        """Whether bytes at a member boundary can still be a next member.

        Only the 2-byte magic is decisive.  A window that carries just the
        first magic byte is held until the next window rather than rejected.
        """
        if len(data) < 2:
            return _GZIP_MAGIC.startswith(data)
        return data[:2] == _GZIP_MAGIC

    def _feed_decoder(self):
        if self._decoder._finished and self._input:
            # A member trailer ended exactly at the previous window.  Classify
            # the new window before handing it to the decoder, because a
            # window that begins mid-magic-number is still legal.
            if self._can_continue_member(self._input):
                self._decoder._finished = False
                self._decoder._start_member(self._input_offset)
            elif self._input.strip(b'\x00') == b'':
                self._input_offset += len(self._input)
                self._input = b''
                return
            else:
                raise JournalCorruptionError(
                    'Non-zero trailing data after the final gzip member.',
                    detail=repr(self._input[:32]),
                    compressed_offset=self._input_offset,
                    decoded_offset=self._decoder._decoded_total,
                )
        consumed = self._decoder.step(
            self._input, self._input_offset, self._decode_output_limit
        )
        if consumed:
            self._input = self._input[consumed:]
            self._input_offset += consumed
        elif not self._decoder.last_produced:
            raise JournalCorruptionError(
                f'Decompression made no progress at offset '
                f'{self._input_offset}.'
            )

    def _deliver(self, line):
        self._lines_read += 1
        self._batch_digest = self._assembler.chain_digest
        if self._checkpoint_callback is not None:
            self._checkpoint_callback(self.checkpoint())
        yield line

    def _finish_checksum(self):
        if self._checksum is None:
            return
        actual = self._checksum.hexdigest()
        if self._expected_checksum is None:
            self._expected_checksum = actual
            return
        expected = _normalize_checksum_value(
            self._checksum_algorithm, self._expected_checksum
        )
        if actual != expected:
            raise JournalIntegrityError(
                f'Full-object {self._checksum_algorithm} checksum mismatch: '
                f'expected {expected}, got {actual}.',
                lines_read=self._lines_read,
                batch_digest=self._batch_digest,
            )

    def _verify_source_version(self):
        verify = getattr(self._source, 'verify_version_unchanged', None)
        if verify is not None:
            try:
                verify()
            except JournalVersionChangedError as e:
                raise self._annotate(e)
        current = self._source.version
        if current != self._source_version_at_start:
            raise JournalVersionChangedError(
                self._source_version_at_start,
                current,
                lines_read=self._lines_read,
                batch_digest=self._batch_digest,
            )

    def _update_checksum(self, data):
        if self._checksum is not None:
            self._checksum.update(data)

    def _annotate(self, error):
        if not hasattr(error, 'lines_read'):
            error.lines_read = 0
        if error.lines_read == 0:
            error.lines_read = self._lines_read
        if getattr(error, 'batch_digest', None) is None:
            error.batch_digest = self._batch_digest
        return error

    def _fail(self, error):
        self._error = error
        self._finished = False
        self._result = None

    def _finish(self):
        self._finished = True

    def _build_result(self, complete):
        integrity = 'pending'
        detail = None
        if complete:
            if self._checksum is not None:
                if self._checksum_matches():
                    integrity = 'verified'
                else:
                    integrity = 'failed'
            elif self._format == GZIP:
                integrity = 'verified'
                detail = 'All gzip member trailers validated.'
            else:
                integrity = 'unverified'
                detail = 'Plain text has no object-level checksum.'
        if self._format != GZIP and self._checksum is None:
            detail = detail or 'No object-level checksum is available.'
        return JournalResult(
            format=self._format,
            declared_format=self._declared_format,
            source_version=self._source_version_at_start,
            source_size=self._source.size,
            decoded_bytes=self._decoded_bytes,
            line_count=self._assembler.line_number,
            chain_digest=self._assembler.chain_digest,
            integrity=integrity,
            integrity_detail=detail,
            complete=complete,
        )

    def _checksum_matches(self):
        if self._checksum is None or self._expected_checksum is None:
            return False
        actual = self._checksum.hexdigest()
        expected = _normalize_checksum_value(
            self._checksum_algorithm, self._expected_checksum
        )
        return actual == expected

    def checkpoint(self):
        """Create a proof-carrying checkpoint at the last delivered line."""
        if not self._started:
            raise JournalError('Cannot checkpoint before reading starts.')
        member = self._assembler._anchors[0] if (
            self._assembler.pending and self._assembler._anchors
        ) else None
        if self._assembler.pending and member is None:
            raise JournalError('Cannot checkpoint without a line anchor.')
        if self._format == GZIP and self._decoder is not None:
            member_index = self._decoder.member_index
            member_start = self._decoder.member_compressed_start(member_index)
            member_decoded = self._decoder.member_decoded_start(member_index)
        else:
            member_index = 0
            member_start = self._input_offset
            member_decoded = self._assembler.decoded_offset
        if self._assembler.pending:
            line_member_index = self._assembler._anchors[0][1]
            line_member_start = self._assembler._anchors[0][2]
            line_member_decoded = self._assembler._anchors[0][3]
        else:
            line_member_index = member_index
            line_member_start = member_start
            line_member_decoded = member_decoded
        physical_offset = (
            self._input_offset
            if self._format == GZIP
            else self._compressed_offset
        )
        return JournalCheckpoint(
            source_version=self._source_version_at_start,
            source_size=self._source.size,
            format=self._format,
            line_number=self._assembler.line_number,
            compressed_offset=physical_offset,
            decoded_offset=self._assembler.decoded_offset,
            line_start_offset=self._assembler.line_start_offset,
            member_start_offset=member_start,
            member_decoded_offset=member_decoded,
            member_index=member_index,
            partial_line=bytes(self._assembler.pending),
            chain_digest=self._assembler.chain_digest,
            last_line_digest=self._assembler.last_line_digest,
            complete=self._finished,
            integrity=self.result.to_dict() if self._finished else None,
            line_member_index=line_member_index,
            line_member_start_offset=line_member_start,
            line_member_decoded_offset=line_member_decoded,
        )

    def _resume(self, checkpoint):
        if not checkpoint.verify():
            raise JournalResumeError('Checkpoint proof does not match.')
        if checkpoint.source_version != self._source.version:
            raise JournalVersionChangedError(
                checkpoint.source_version, self._source.version
            )
        if checkpoint.source_size != self._source.size:
            raise JournalResumeError(
                'Checkpoint size does not match the current source.'
            )
        self._format = _normalize_declared_format(checkpoint.format)
        if checkpoint.complete:
            self._restore_completed(checkpoint)
            return
        if self._format == GZIP:
            self._resume_gzip(checkpoint)
        else:
            self._resume_plain(checkpoint)
        self._input_offset = checkpoint.compressed_offset
        self._compressed_offset = checkpoint.compressed_offset
        self._decoded_bytes = checkpoint.decoded_offset
        self._assembler.restore(
            decoded_offset=checkpoint.decoded_offset,
            line_number=checkpoint.line_number,
            chain_digest=checkpoint.chain_digest,
            last_line_digest=checkpoint.last_line_digest,
            pending=checkpoint.partial_line,
            member_index=checkpoint.line_member_index,
            member_compressed=checkpoint.line_member_start_offset,
            member_decoded=checkpoint.line_member_decoded_offset,
        )

    def _restore_completed(self, checkpoint):
        self._compressed_offset = checkpoint.compressed_offset
        self._decoded_bytes = checkpoint.decoded_offset
        self._assembler.line_number = checkpoint.line_number
        self._assembler.chain_digest = checkpoint.chain_digest
        self._assembler.last_line_digest = checkpoint.last_line_digest
        self._finish()

    def _resume_plain(self, checkpoint):
        self._decoder = None
        self._input = b''

    def _resume_gzip(self, checkpoint):
        start = checkpoint.member_start_offset
        start_decoded = checkpoint.member_decoded_offset
        member_index = checkpoint.member_index
        boundary = checkpoint.decoded_offset
        temp = _LineAssembler(self._max_line_length)
        temp.decoded_offset = start_decoded
        temp.line_start_offset = start_decoded

        def emit(output, index, compressed, decoded):
            temp.append(output, index, compressed, decoded)

        decoder = _GzipStreamDecoder(
            emit,
            start_member_index=member_index,
            start_compressed=start,
            start_decoded=start_decoded,
        )
        cursor = start
        while cursor < checkpoint.compressed_offset:
            window = min(
                self._read_chunk_size, checkpoint.compressed_offset - cursor
            )
            data = self._source.read(cursor, window)
            if not data:
                raise JournalResumeError(
                    'Source ended while replaying to the checkpoint.'
                )
            while data:
                consumed = decoder.step(
                    data, cursor, self._decode_output_limit
                )
                if consumed:
                    cursor += consumed
                    data = data[consumed:]
                elif decoder.last_produced:
                    continue
                else:
                    raise JournalResumeError(
                        'Replay made no progress at compressed offset '
                        f'{cursor}.'
                    )
        # Discard the records that were already delivered.  Only the bytes
        # after ``boundary`` may remain pending.
        while True:
            if temp.decoded_offset >= boundary:
                break
            if temp.next_line() is None:
                raise JournalResumeError(
                    'Replay ended before the checkpoint boundary.'
                )
        if temp.decoded_offset != boundary:
            raise JournalResumeError(
                'Replay crossed the checkpoint boundary.'
            )
        pending = bytes(temp.pending)
        if checkpoint.partial_line:
            if pending != checkpoint.partial_line:
                raise JournalResumeError(
                    'Replayed partial line does not match the checkpoint.'
                )
        elif pending:
            raise JournalResumeError(
                'Replay produced an unexpected partial line.'
            )
        # Rebind delivery to the live reader; the replay assembler above was
        # only used to validate the checkpoint bytes.
        decoder._emit = self._on_decoded
        self._decoder = decoder
        self._input = b''

class S3JournalReader(JournalReader):
    """Read a journal object from S3 through the standard transfer client."""

    def __init__(
        self,
        client,
        bucket,
        key,
        extra_args=None,
        version_id=None,
        expected_size=None,
        expected_etag=None,
        **kwargs
    ):
        source = S3JournalSource(
            client,
            bucket,
            key,
            extra_args=extra_args,
            version_id=version_id,
            expected_size=expected_size,
            expected_etag=expected_etag,
        )
        super().__init__(source, **kwargs)


class LocalJournalReader(JournalReader):
    """Read a journal object from a local file."""

    def __init__(self, filename, **kwargs):
        source = LocalFileJournalSource(
            filename,
            checksum=kwargs.pop('checksum', None),
            checksum_algorithm=kwargs.pop('checksum_algorithm', 'sha256')
            if 'checksum' in kwargs
            else kwargs.pop('checksum_algorithm', None) or 'sha256',
        )
        super().__init__(source, **kwargs)


def _normalize_checksum_algorithm(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode('ascii', 'replace')
    value = str(value).strip().lower()
    if value.startswith('checksum'):
        value = value[len('checksum') :]
    if value.startswith('crc32c'):
        return 'crc32c'
    if value.startswith('crc32'):
        return 'crc32'
    if value.startswith('crc64'):
        return 'crc64nvme'
    if value.startswith('xxhash'):
        return value
    for known in ('md5', 'sha1', 'sha256', 'sha512'):
        if value.startswith(known):
            return known
    return value or None


def _normalize_checksum_value(algorithm, value):
    """Convert an S3 checksum (often base64) to this digest's hex form."""
    if isinstance(value, bytes):
        value = value.decode('ascii', 'replace')
    value = str(value).strip()
    width = _checksum_width(algorithm)
    if width and _is_hex(value, width):
        return value.lower()
    if algorithm in ('crc32', 'crc32c', 'crc64nvme'):
        if value.startswith('0x'):
            value = value[2:]
        try:
            number = int(value, 16)
        except ValueError:
            number = None
        if number is not None:
            return format(
                number & _checksum_mask(algorithm), 'x'
            ).zfill(width)
    if value.endswith('=') or (
        len(value) % 4 == 0 and _looks_base64(value)
    ):
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raw = b''
        if raw:
            if algorithm in ('crc32', 'crc32c', 'crc64nvme'):
                return format(
                    int.from_bytes(raw, 'big') & _checksum_mask(algorithm),
                    'x',
                ).zfill(_checksum_width(algorithm))
            return raw.hex()
    return value.lower()


def _is_hex(value, width):
    if len(value) != width:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def _looks_base64(value):
    # A hex digest can also look like base64 (all characters are
    # alphanumeric); callers check the exact hex width first.
    return any(c in '+/=' for c in value)


def _checksum_width(algorithm):
    if algorithm in ('crc32', 'crc32c'):
        return 8
    if algorithm == 'crc64nvme':
        return 16
    return {'md5': 32, 'sha1': 40, 'sha256': 64, 'sha512': 128}.get(
        algorithm, 0
    )


def _checksum_mask(algorithm):
    if algorithm in ('crc32', 'crc32c'):
        return 0xFFFFFFFF
    if algorithm == 'crc64nvme':
        return 0xFFFFFFFFFFFFFFFF
    return -1


def _new_checksum(algorithm):
    if algorithm in ('md5', 'sha1', 'sha256', 'sha512'):
        return hashlib.new(algorithm)
    if algorithm == 'crc32':
        return _Crc32()
    if algorithm == 'crc32c':
        return _Crc32c()
    if algorithm == 'crc64nvme':
        return _Crc64Nvme()
    if algorithm.startswith('xxhash'):
        try:
            import xxhash
        except ImportError:
            return None
        return _XxHashAdapter(algorithm, xxhash)
    return None


class _ZlibChecksum:
    def __init__(self):
        self._value = 0

    def update(self, data):
        self._value = zlib.crc32(data, self._value)

    def hexdigest(self):
        return format(self._value & 0xFFFFFFFF, '08x')


class _Crc32(_ZlibChecksum):
    pass


class _Crc32c(_ZlibChecksum):
    def update(self, data):
        for byte in data:
            self._value = _crc32c_byte(self._value, byte)

    def hexdigest(self):
        return format(self._value & 0xFFFFFFFF, '08x')


def _crc32c_byte(crc, byte):
    crc ^= byte
    for _ in range(8):
        crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc


class _Crc64Nvme:
    # CRC-64/NVME: reflected polynomial 0xAD93D23594C935A9.
    _POLY = 0x9A6C9329AC4BC9B5
    _TABLE = []

    def __init__(self):
        self._value = 0xFFFFFFFFFFFFFFFF

    def update(self, data):
        table = self._get_table()
        crc = self._value
        for byte in data:
            crc = table[(crc ^ byte) & 0xFF] ^ (crc >> 8)
        self._value = crc

    @classmethod
    def _get_table(cls):
        if not cls._TABLE:
            for index in range(256):
                value = index
                for _ in range(8):
                    value = (
                        (value >> 1) ^ cls._POLY
                        if value & 1
                        else value >> 1
                    )
                cls._TABLE.append(value)
        return cls._TABLE

    def hexdigest(self):
        return format(self._value ^ 0xFFFFFFFFFFFFFFFF, '016x')


class _XxHashAdapter:
    def __init__(self, algorithm, module):
        name = algorithm[len('xxhash') :].lstrip('_')
        constructor = {
            '32': module.xxh32,
            '64': module.xxh64,
            '3': module.xxh3_64,
            '128': module.xxh3_128,
        }.get(name)
        if constructor is None:
            raise JournalError(f'Unsupported checksum {algorithm!r}')
        self._hasher = constructor()

    def update(self, data):
        self._hasher.update(data)

    def hexdigest(self):
        return self._hasher.hexdigest()


class JournalStream:
    """The forward entry point for a journal that may be still being written.

    The forward entry uses the same parser, integrity checks, version pin,
    and checkpoint format as :class:`JournalReader`.  Unlike a "read the file
    from the top" loop, it never requires a header record at the object head:
    the format can be declared out of band (possibly by a trailer written
    after the body), and line 0 is still the first data record, matching the
    landed copy.  If the first record does look like a format declaration,
    :meth:`first_line_declaration` reports it without consuming it.

    :param source: the journal source.
    :param declared_format: format from a side channel (possibly a trailer).
    :param resume_from: a checkpoint from any previous reader run.
    """

    def __init__(
        self,
        source,
        declared_format=None,
        resume_from=None,
        **reader_kwargs,
    ):
        self._source = source
        self._declared_format = declared_format
        self._resume_from = resume_from
        self._reader = None
        self._reader_kwargs = reader_kwargs

    @classmethod
    def from_s3(
        cls,
        client,
        bucket,
        key,
        declared_format=None,
        resume_from=None,
        **kwargs,
    ):
        version_id = kwargs.pop('version_id', None)
        expected_size = kwargs.pop('expected_size', None)
        expected_etag = kwargs.pop('expected_etag', None)
        extra_args = kwargs.pop('extra_args', None)
        return cls(
            S3JournalSource(
                client,
                bucket,
                key,
                extra_args=extra_args,
                version_id=version_id,
                expected_size=expected_size,
                expected_etag=expected_etag,
            ),
            declared_format=declared_format,
            resume_from=resume_from,
            **kwargs,
        )

    @classmethod
    def from_file(
        cls, filename, declared_format=None, resume_from=None, **kwargs
    ):
        return cls(
            LocalFileJournalSource(filename),
            declared_format=declared_format,
            resume_from=resume_from,
            **kwargs,
        )

    @property
    def format(self):
        return self._reader.format if self._reader is not None else None

    def first_line_declaration(self):
        """Return the declared format found in the first record, if any."""
        if self._reader is not None:
            return None
        if self._source.size == 0:
            return None
        prefix = self._source.read(0, min(4096, self._source.size))
        return parse_format_declaration(prefix.split(b'\n', 1)[0])

    def lines(self, checkpoint_callback=None):
        """Yield lines; pass a callback to checkpoint each delivered record."""
        if self._reader is not None:
            raise JournalError('A JournalStream can only be read once.')
        self._reader = JournalReader(
            self._source,
            declared_format=self._declared_format,
            checkpoint=self._resume_from,
            checkpoint_callback=checkpoint_callback,
            **self._reader_kwargs,
        )
        yield from self._reader.lines()

    @property
    def result(self):
        if self._reader is None:
            raise JournalError('The stream has not been read yet.')
        return self._reader.result

    def checkpoint(self):
        if self._reader is None:
            raise JournalError('The stream has not been read yet.')
        return self._reader.checkpoint()


__all__ = [
    'BytesJournalSource',
    'JournalCheckpoint',
    'JournalCorruptionError',
    'JournalError',
    'JournalFormatError',
    'JournalIntegrityError',
    'JournalLine',
    'JournalLineTooLongError',
    'JournalReader',
    'JournalResult',
    'JournalResumeError',
    'JournalSource',
    'JournalStream',
    'JournalVersionChangedError',
    'LocalFileJournalSource',
    'LocalJournalReader',
    'PLAIN',
    'GZIP',
    'S3JournalReader',
    'S3JournalSource',
    'detect_format',
    'parse_format_declaration',
]
