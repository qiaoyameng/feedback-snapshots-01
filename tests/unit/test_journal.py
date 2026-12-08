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
import gzip
import hashlib
import io
import os
import tempfile
import tracemalloc

import pytest
from botocore.exceptions import ClientError

from s3transfer.journal import (
    BytesJournalSource,
    JournalCheckpoint,
    JournalCorruptionError,
    JournalIntegrityError,
    JournalLineTooLongError,
    JournalReader,
    JournalResumeError,
    JournalStream,
    JournalVersionChangedError,
    LocalJournalReader,
    S3JournalReader,
    detect_format,
    parse_format_declaration,
)


def _gzip_member(payload):
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode='wb') as f:
        f.write(payload)
    return buffer.getvalue()


def _multi_member(raw, cuts):
    parts = []
    previous = 0
    for cut in cuts:
        parts.append(raw[previous:cut])
        previous = cut
    parts.append(raw[previous:])
    return b''.join(_gzip_member(part) for part in parts)


class FakeBody:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def close(self):
        pass


class FakeS3Client:
    def __init__(self, data, etag='"etag-1"'):
        self.data = data
        self.etag = etag
        self.calls = []
        self.head_calls = 0

    def head_object(self, **kwargs):
        self.head_calls += 1
        return {'ContentLength': len(self.data), 'ETag': self.etag}

    def get_object(self, **kwargs):
        self.calls.append(kwargs)
        start, end = (
            int(value)
            for value in kwargs['Range'].split('=')[1].split('-')
        )
        end = min(end, len(self.data) - 1)
        body = self.data[start : end + 1]
        return {
            'Body': FakeBody(body),
            'ETag': self.etag,
            'ContentLength': len(body),
            'ContentRange': f'bytes {start}-{end}/{len(self.data)}',
        }


class ChangingS3Client(FakeS3Client):
    def __init__(self, data, fail_after):
        super().__init__(data)
        self.fail_after = fail_after

    def get_object(self, **kwargs):
        if len(self.calls) >= self.fail_after:
            raise ClientError(
                {
                    'Error': {'Code': 'PreconditionFailed'},
                    'ResponseMetadata': {'HTTPStatusCode': 412},
                },
                'GetObject',
            )
        return super().get_object(**kwargs)


class TestFormatDetection:
    def test_plain_text_is_detected(self):
        assert detect_format(b'first line\n') == 'plain'

    def test_gzip_member_is_detected(self):
        assert detect_format(_gzip_member(b'line\n')) == 'gzip'

    def test_lone_magic_byte_is_not_treated_as_plain(self):
        assert detect_format(b'\x1f') == 'gzip'
        assert detect_format(b'') == 'plain'

    def test_declaration_forms(self):
        assert parse_format_declaration(b'{"format": "GZIP"}') == 'gzip'
        assert parse_format_declaration(b'#format: gzip') == 'gzip'
        assert parse_format_declaration(b'format=plain') == 'plain'
        assert parse_format_declaration(b'a normal line') is None

    def test_declaration_never_overrides_bytes(self):
        data = _gzip_member(b'one\ntwo\n')
        reader = JournalReader(
            BytesJournalSource(data), declared_format='plain'
        )
        lines, result = reader.read_all()
        assert [line.content for line in lines] == [b'one', b'two']
        assert result.format == 'gzip'
        assert result.declared_format == 'plain'
        assert result.format_mismatch


class TestPlainReading:
    def test_basic_lines_and_offsets(self):
        raw = b'alpha\nbeta\ngamma\n'
        lines, result = JournalReader(BytesJournalSource(raw)).read_all()
        assert [line.content for line in lines] == [
            b'alpha',
            b'beta',
            b'gamma',
        ]
        assert [(line.start_offset, line.end_offset) for line in lines] == [
            (0, 5),
            (6, 10),
            (11, 16),
        ]
        assert result.complete
        assert result.line_count == 3

    def test_final_line_without_newline_is_real(self):
        raw = b'alpha\nbeta'
        reader = JournalReader(BytesJournalSource(raw))
        lines, result = reader.read_all()
        assert [line.content for line in lines] == [b'alpha', b'beta']
        assert lines[-1].newline_terminated is False
        assert reader.validate_last_line()

    def test_empty_source_has_no_lines(self):
        lines, result = JournalReader(BytesJournalSource(b'')).read_all()
        assert lines == []
        assert result.complete

    def test_crlf_is_normalized(self):
        lines, _ = JournalReader(
            BytesJournalSource(b'one\r\ntwo\r\n')
        ).read_all()
        assert [line.content for line in lines] == [b'one', b'two']

    def test_line_limit_is_enforced(self):
        with pytest.raises(JournalLineTooLongError):
            JournalReader(
                BytesJournalSource(b'x' * 100), max_line_length=50
            ).read_all()


class TestGzipMembers:
    def test_multiple_members_read_as_one_stream(self):
        raw = b''.join(b'line-%04d\n' % index for index in range(64))
        data = _multi_member(raw, [512, 1024, 1536])
        lines, result = JournalReader(
            BytesJournalSource(data), read_chunk_size=7
        ).read_all()
        assert b''.join(line.content + b'\n' for line in lines) == raw
        assert result.integrity == 'verified'

    def test_record_spanning_two_members_stays_one_record(self):
        first = _gzip_member(b'AAA')
        second = _gzip_member(b'BBB\n')
        lines, result = JournalReader(
            BytesJournalSource(first + second), max_line_length=1024
        ).read_all()
        assert len(lines) == 1
        assert lines[0].content == b'AAABBB'
        assert result.integrity == 'verified'

    def test_tiny_read_windows_do_not_split_records(self):
        raw = b'a\nb\nc\nd\n'
        data = _multi_member(raw, [2, 4])
        for chunk in (1, 2, 3, 5):
            lines, result = JournalReader(
                BytesJournalSource(data),
                read_chunk_size=chunk,
                decode_output_limit=chunk,
            ).read_all()
            assert b''.join(line.content + b'\n' for line in lines) == raw
            assert result.integrity == 'verified'

    def test_trailing_zero_padding_is_allowed(self):
        data = _gzip_member(b'one\n') + b'\x00' * 8
        lines, result = JournalReader(BytesJournalSource(data)).read_all()
        assert [line.content for line in lines] == [b'one']
        assert result.integrity == 'verified'

    def test_nonzero_trailing_data_is_corruption(self):
        data = _gzip_member(b'one\n') + b'garbage'
        with pytest.raises(JournalCorruptionError):
            JournalReader(BytesJournalSource(data)).read_all()


class TestLateMemberCorruption:
    def _assert_partial_verification(self, data, expected_lines):
        reader = JournalReader(BytesJournalSource(data), read_chunk_size=3)
        collected = []
        with pytest.raises(JournalCorruptionError) as caught:
            for line in reader.lines():
                collected.append(line)
        assert [line.content for line in collected] == expected_lines
        error = caught.value
        assert error.committed is False
        assert error.lines_read == len(expected_lines)
        assert error.batch_digest == reader.batch_digest
        assert reader.result.integrity == 'pending'
        assert reader.result.complete is False

    def test_flattened_member_corruption(self):
        raw = b'one\ntwo\nthree\n'
        data = _gzip_member(raw[:8])
        damaged = _gzip_member(raw[8:])[:-5]
        # The truncated member's payload was fully decodable, so its records
        # remain individually verifiable; only the run's integrity conclusion
        # stays pending / uncommitted.
        self._assert_partial_verification(
            data + damaged, [b'one', b'two', b'three']
        )

    def test_late_member_corruption_still_lets_caller_verify_every_line(self):
        raw = b'alpha\nbeta\ngamma\ndelta\n'
        data = _gzip_member(raw[:11]) + _gzip_member(raw[11:])[:-4]
        reader = JournalReader(BytesJournalSource(data), read_chunk_size=2)
        collected = []
        with pytest.raises(JournalCorruptionError):
            for line in reader.lines():
                collected.append(line)
        assert [line.content for line in collected] == [
            b'alpha',
            b'beta',
            b'gamma',
            b'delta',
        ]
        assert reader.result.integrity == 'pending'

    def test_whole_object_checksum_mismatch(self):
        raw = b'one\ntwo\n'
        with pytest.raises(JournalIntegrityError):
            JournalReader(
                BytesJournalSource(raw, checksum='00' * 32)
            ).read_all()

    def test_whole_object_checksum_match(self):
        raw = b'one\ntwo\n'
        _, result = JournalReader(
            BytesJournalSource(
                raw, checksum=hashlib.sha256(raw).hexdigest()
            )
        ).read_all()
        assert result.integrity == 'verified'


class TestCheckpointResume:
    def _read_until(self, source, stop_index, **kwargs):
        seen = []
        reader = JournalReader(source, **kwargs)
        for line in reader.lines():
            seen.append(line)
            if line.index == stop_index:
                checkpoint = reader.checkpoint()
                break
        return seen, checkpoint

    def test_resume_gzip_across_member_after_partial_record(self):
        raw = b''.join(b'line-%04d\n' % index for index in range(200))
        data = _multi_member(raw, [700, 1700])
        seen, checkpoint = self._read_until(
            BytesJournalSource(data), 49, read_chunk_size=3
        )
        resumed = JournalReader(
            BytesJournalSource(data),
            checkpoint=checkpoint,
            read_chunk_size=5,
        )
        rest, result = resumed.read_all()
        assert rest[0].index == 50
        assert b''.join(line.content + b'\n' for line in seen + rest) == raw
        assert result.integrity == 'verified'

    def test_checkpoint_binds_to_last_delivered_line(self):
        data = _gzip_member(b'one\ntwo\nthree\n')
        _, checkpoint = self._read_until(
            BytesJournalSource(data), 0, read_chunk_size=2
        )
        assert checkpoint.line_number == 1
        resumed = JournalReader(
            BytesJournalSource(data), checkpoint=checkpoint
        )
        rest, _ = resumed.read_all()
        assert [line.index for line in rest] == [1, 2]

    def test_checkpoint_round_trips_and_detects_tampering(self):
        data = _gzip_member(b'one\ntwo\n')
        _, checkpoint = self._read_until(BytesJournalSource(data), 0)
        restored = JournalCheckpoint.from_dict(checkpoint.to_dict())
        assert restored.verify()
        assert restored.line_number == 1

        value = checkpoint.to_dict()
        value['line_number'] = 99
        with pytest.raises(JournalResumeError):
            JournalCheckpoint.from_dict(value)

    def test_resume_rejects_a_changed_version(self):
        data = _gzip_member(b'one\ntwo\n')
        _, checkpoint = self._read_until(BytesJournalSource(data), 0)
        with pytest.raises(JournalVersionChangedError):
            JournalReader(
                BytesJournalSource(data, version='new-version'),
                checkpoint=checkpoint,
            ).read_all()

    def test_completed_checkpoint_needs_no_source_bytes(self):
        data = _gzip_member(b'one\ntwo\n')
        reader = JournalReader(BytesJournalSource(data))
        reader.read_all()
        checkpoint = reader.checkpoint()
        resumed = JournalReader(
            BytesJournalSource(data), checkpoint=checkpoint
        )
        rest, result = resumed.read_all()
        assert rest == []
        assert result.complete
        assert result.line_count == 2

    def test_stream_forward_entry_matches_landed_reader(self):
        raw = b''.join(b'line-%04d\n' % index for index in range(50))
        data = _multi_member(raw, [400, 800])
        stream = JournalStream(
            BytesJournalSource(data), declared_format='gzip'
        )
        lines = list(stream.lines())
        assert b''.join(line.content + b'\n' for line in lines) == raw
        assert stream.result.format == 'gzip'
        assert stream.result.integrity == 'verified'


class TestMemoryBound:
    def test_expansion_is_bounded_by_decode_limit(self):
        line = b'z' * (1024 * 1024 - 1) + b'\n'
        data = _gzip_member(line * 32)
        tracemalloc.start()
        count = 0
        for _ in JournalReader(
            BytesJournalSource(data),
            max_line_length=2 * 1024 * 1024,
            read_chunk_size=64 * 1024,
            decode_output_limit=64 * 1024,
        ).lines():
            count += 1
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert count == 32
        assert peak < 16 * 1024 * 1024 + len(line)


class TestS3Source:
    def test_ranged_gets_pin_the_etag(self):
        raw = b''.join(b'line-%04d\n' % index for index in range(100))
        data = _multi_member(raw, [600])
        client = FakeS3Client(data)
        lines, result = S3JournalReader(
            client, 'bucket', 'key', read_chunk_size=200
        ).read_all()
        assert b''.join(line.content + b'\n' for line in lines) == raw
        assert result.integrity == 'verified'
        assert all(call['IfMatch'] == client.etag for call in client.calls)

    def test_version_change_during_read_is_reported(self):
        raw = b''.join(b'line-%04d\n' % index for index in range(100))
        data = _multi_member(raw, [600])
        client = ChangingS3Client(data, fail_after=2)
        reader = S3JournalReader(
            client, 'bucket', 'key', read_chunk_size=100
        )
        seen = []
        with pytest.raises(JournalVersionChangedError):
            for line in reader.lines():
                seen.append(line)
        assert reader.result.integrity == 'pending'
        assert reader.result.complete is False
        assert reader.batch_digest is not None

    def test_local_file_reader(self, tmp_path=None):
        raw = b'one\ntwo\n'
        filename = tempfile.mktemp()
        try:
            with open(filename, 'wb') as f:
                f.write(_gzip_member(raw))
            lines, result = LocalJournalReader(filename).read_all()
            assert [line.content for line in lines] == [b'one', b'two']
            assert result.integrity == 'verified'
        finally:
            if os.path.exists(filename):
                os.remove(filename)
