# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import shutil
import tempfile
from unittest import mock

import pytest

from s3transfer.staging import (
    KIND_DOWNLOAD,
    KIND_UPLOAD,
    STATE_STAGED,
    StagingDigestMismatchError,
    StagingFileMissingError,
    StagingLedger,
    StagingReaper,
    compute_file_digest,
    is_process_alive,
    ledger_for_path,
    probe_openable,
    verify_source_ownership,
)


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def staging_dir():
    directory = tempfile.mkdtemp()
    yield directory
    shutil.rmtree(path=directory, ignore_errors=True)


def write_file(directory, name, contents):
    path = os.path.join(directory, name)
    with open(path, 'wb') as f:
        f.write(contents)
    return path


class TestStagingLedger:
    def test_register_records_owner_without_reading_body(self, staging_dir):
        write_file(staging_dir, 'big.bin', b'x' * 4096)
        ledger = StagingLedger(staging_dir)
        with mock.patch(
            's3transfer.staging.compute_file_digest'
        ) as digest_mock:
            entry = ledger.register_staged(
                'big.bin',
                KIND_DOWNLOAD,
                final_name='final.bin',
                owner='transfer-1',
            )
        digest_mock.assert_not_called()
        assert entry['state'] == STATE_STAGED
        assert entry['digest'] is None
        assert entry['owner'] == 'transfer-1'
        # The ledger lives beside the staged file in a hidden directory.
        assert os.path.isdir(
            os.path.join(staging_dir, '.s3transfer-staging')
        )

    def test_attach_credential_and_verify_roundtrip(self, staging_dir):
        contents = b'hello staging world' * 100
        path = write_file(staging_dir, 'a.tmp', contents)
        ledger = StagingLedger(staging_dir)
        ledger.register_staged('a.tmp', KIND_DOWNLOAD, owner='t')
        size = os.path.getsize(path)
        digest = compute_file_digest(path)
        ledger.attach_credential('a.tmp', size, digest)

        verified = ledger.verify_credential('a.tmp')
        assert verified['size'] == size
        assert verified['digest'] == digest

    def test_verify_detects_truncation_without_relying_on_name(
        self, staging_dir
    ):
        path = write_file(staging_dir, 'a.tmp', b'original-bytes')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged(
            'a.tmp', KIND_DOWNLOAD, owner='t',
            size=os.path.getsize(path),
            digest=compute_file_digest(path),
        )
        with open(path, 'wb') as f:
            f.write(b'short')
        with pytest.raises(StagingDigestMismatchError):
            ledger.verify_credential('a.tmp')

    def test_verify_raises_when_cleaner_deleted_file(self, staging_dir):
        path = write_file(staging_dir, 'a.tmp', b'bytes')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged(
            'a.tmp', KIND_DOWNLOAD, owner='t',
            size=os.path.getsize(path),
            digest=compute_file_digest(path),
        )
        os.remove(path)
        with pytest.raises(StagingFileMissingError):
            ledger.verify_credential('a.tmp')

    def test_entry_rewrites_are_atomic_and_never_partial(self, staging_dir):
        write_file(staging_dir, 'a.tmp', b'bytes')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged('a.tmp', KIND_DOWNLOAD, owner='t')
        ledger.note_attempt('a.tmp')
        ledger.note_attempt('a.tmp')
        entry = ledger.get_entry('a.tmp')
        assert entry['attempts'] == 2
        # No leftover .part documents after successful writes.
        leftovers = [
            n
            for n in os.listdir(ledger.ledger_dir)
            if n.endswith('.part')
        ]
        assert leftovers == []

    def test_iter_entries_skips_corrupt_record(self, staging_dir):
        write_file(staging_dir, 'good.tmp', b'good')
        write_file(staging_dir, 'bad.tmp', b'bad')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged('good.tmp', KIND_DOWNLOAD, owner='t')
        ledger.register_staged('bad.tmp', KIND_DOWNLOAD, owner='t')
        with open(
            os.path.join(ledger.ledger_dir, 'bad.tmp.json'), 'w'
        ) as f:
            f.write('{not valid json')
        names = [e['staged_name'] for e in ledger.iter_entries()]
        assert names == ['good.tmp']

    def test_missing_parent_directory_is_not_created(self, staging_dir):
        missing = os.path.join(staging_dir, 'does-not-exist')
        ledger = StagingLedger(missing)
        with pytest.raises(FileNotFoundError):
            ledger.register_staged('a.tmp', KIND_DOWNLOAD, owner='t')
        assert not os.path.exists(missing)


class TestStagingReaper:
    def _register_download(self, staging_dir, name, contents, clock, **kw):
        path = write_file(staging_dir, name, contents)
        ledger = StagingLedger(staging_dir, clock=clock)
        ledger.register_staged(
            name,
            KIND_DOWNLOAD,
            final_name=name + '.final',
            size=os.path.getsize(path),
            digest=compute_file_digest(path),
            **kw,
        )
        return ledger, path

    def test_live_owner_is_kept_and_probed_without_body_read(
        self, staging_dir
    ):
        clock = FakeClock()
        ledger, path = self._register_download(
            staging_dir, 'live.tmp', b'live', clock,
            owner='transfer-1', owner_pid=os.getpid(),
        )
        with mock.patch('s3transfer.staging.open', wraps=open) as opened:
            decisions = StagingReaper(ledger, clock=clock).plan(
                orphan_min_age_seconds=0, now=clock()
            )
        assert decisions[0]['disposition'] == 'keep'
        assert decisions[0]['reason'] == 'owner-active'
        # The openability probe opens the file but never reads its body.
        probe_handles = [
            c for c in opened.call_args_list
            if c.args and c.args[0] == path
        ]
        assert probe_handles, (
            'expected an openability probe on the staged file'
        )
        assert probe_openable(path) is True

    def test_dead_owner_ages_out_and_is_reaped_next_pass(self, staging_dir):
        clock = FakeClock()
        ledger, path = self._register_download(
            staging_dir, 'orphan.tmp', b'orphan', clock,
            owner='transfer-dead', owner_pid=999999,
        )
        # First pass within the grace window keeps it even though the owner
        # process is gone.
        first = StagingReaper(ledger, clock=clock).plan(
            orphan_min_age_seconds=300, now=clock()
        )
        assert first[0]['disposition'] == 'keep'
        assert first[0]['reason'] == 'recent-orphan-grace'

        # A later normal cleanup pass reclaims it.
        clock.advance(400)
        second = StagingReaper(ledger, clock=clock).reap(
            orphan_min_age_seconds=300, now=clock()
        )
        assert second[0]['disposition'] == 'reap'
        assert 'orphan-aged-out' in second[0]['reason']
        assert not os.path.exists(path)
        assert list(ledger.iter_entries()) == []

    def test_repeated_abort_orphan_is_reclaimable(self, staging_dir):
        clock = FakeClock()
        ledger, path = self._register_download(
            staging_dir, 'aborted.tmp', b'abort', clock, owner='t'
        )
        ledger.release_owner('aborted.tmp', reason='cancelled')
        entry = ledger.get_entry('aborted.tmp')
        assert entry['owner'] is None
        assert entry['orphaned_at'] == clock()
        clock.advance(10)
        reaped = StagingReaper(ledger, clock=clock).reap(
            orphan_min_age_seconds=1, now=clock()
        )
        assert reaped[0]['disposition'] == 'reap'
        assert not os.path.exists(path)

    def test_archived_with_observable_final_is_reaped(self, staging_dir):
        clock = FakeClock()
        contents = b'archived bytes'
        ledger, staged_path = self._register_download(
            staging_dir, 'done.tmp', contents, clock, owner='t'
        )
        final_path = os.path.join(staging_dir, 'done.tmp.final')
        shutil.move(staged_path, final_path)
        ledger.mark_archived(
            'done.tmp',
            evidence={'final_filename': final_path},
        )
        decision = StagingReaper(ledger, clock=clock).plan(now=clock())[0]
        assert decision['disposition'] == 'reap'
        assert decision['reason'] == 'archived-and-final-present'
        # The archived version is traceable back from the real destination
        # via the recorded digest.
        assert (
            compute_file_digest(final_path)
            == ledger.get_entry('done.tmp')['digest']
        )

    def test_archived_but_final_not_observable_is_kept(self, staging_dir):
        # Service acknowledgement without the destination being observable yet
        # must not be treated as warehouse acceptance.
        clock = FakeClock()
        ledger, staged_path = self._register_download(
            staging_dir, 'flying.tmp', b'flying', clock, owner='t'
        )
        ledger.release_owner('flying.tmp')
        ledger.mark_archived('flying.tmp', evidence={'etag': 'remote-etag'})
        decision = StagingReaper(ledger, clock=clock).plan(now=clock())[0]
        assert decision['disposition'] == 'keep'
        assert decision['reason'] == 'archived-final-not-observable'
        assert os.path.exists(staged_path)

    def test_missing_staged_file_reaps_metadata_only(self, staging_dir):
        clock = FakeClock()
        ledger, path = self._register_download(
            staging_dir, 'gone.tmp', b'gone', clock, owner='t'
        )
        os.remove(path)
        decision = StagingReaper(ledger, clock=clock).plan(now=clock())[0]
        assert decision['disposition'] == 'reap'
        assert decision['reason'] == 'staged-file-missing'

    def test_scan_never_reads_every_body(self, staging_dir):
        # Thousands of receipts: planning must inspect metadata plus at most
        # the single orphan candidate, never each large body.  The only
        # full-body read in a plan is compute_file_digest; the openability
        # probe opens without reading.
        clock = FakeClock()
        ledger = StagingLedger(staging_dir, clock=clock)
        target_orphan = 'orphan-0.tmp'
        for index in range(120):
            name = f'file-{index}.tmp'
            path = write_file(staging_dir, name, b'x' * 64 * 1024)
            ledger.register_staged(
                name,
                KIND_DOWNLOAD,
                owner='t',
                owner_pid=os.getpid(),
                size=os.path.getsize(path),
                digest=compute_file_digest(path),
            )
        orphan_path = write_file(staging_dir, target_orphan, b'orphan-bytes')
        ledger.register_staged(
            target_orphan,
            KIND_DOWNLOAD,
            owner=None,
            size=os.path.getsize(orphan_path),
            digest=compute_file_digest(orphan_path),
        )
        digested = []
        real_digest = compute_file_digest

        def tracking_digest(filename, *args, **kwargs):
            digested.append(filename)
            return real_digest(filename, *args, **kwargs)

        with mock.patch(
            's3transfer.staging.compute_file_digest',
            side_effect=tracking_digest,
        ):
            decisions = StagingReaper(ledger, clock=clock).plan(
                orphan_min_age_seconds=0,
                now=clock(),
                verify_before_reap=True,
            )
        # Only the single orphan candidate gets a verification digest read.
        assert digested == [orphan_path]
        dispositions = {d['entry']['staged_name']: d['disposition']
                        for d in decisions}
        assert dispositions[target_orphan] == 'reap'
        assert dispositions['file-0.tmp'] == 'keep'


class TestUploadSourceProtection:
    def test_caller_source_is_never_deleted_by_reaper(self, staging_dir):
        source = write_file(staging_dir, 'source.csv', b'caller,data')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged(
            'source.csv',
            KIND_UPLOAD,
            source_name=source,
            owner='upload-1',
            owner_pid=os.getpid(),
            size=os.path.getsize(source),
        )
        decisions = StagingReaper(ledger).reap(orphan_min_age_seconds=0)
        assert decisions[0]['disposition'] == 'keep'
        assert decisions[0]['reason'] == 'caller-owned-source'
        assert os.path.exists(source)

    def test_deleted_source_record_reaped_without_touching_others(
        self, staging_dir
    ):
        source = write_file(staging_dir, 'source.csv', b'caller,data')
        ledger = StagingLedger(staging_dir)
        ledger.register_staged(
            'source.csv',
            KIND_UPLOAD,
            source_name=source,
            owner='upload-1',
            size=os.path.getsize(source),
        )
        other = write_file(staging_dir, 'other.tmp', b'keep-me')
        ledger.register_staged(
            'other.tmp', KIND_DOWNLOAD, owner='t', owner_pid=os.getpid()
        )
        os.remove(source)  # Cleaner wins the race before a retry.
        decisions = StagingReaper(ledger).reap(orphan_min_age_seconds=0)
        by_name = {d['entry']['staged_name']: d for d in decisions}
        assert by_name['source.csv']['disposition'] == 'reap'
        assert by_name['source.csv']['reap_record_only'] is True
        assert by_name['source.csv']['removed'] is False
        assert os.path.exists(other)

    def test_verify_source_ownership_rejects_replacement(self, staging_dir):
        source = write_file(staging_dir, 'source.csv', b'original')
        size = os.path.getsize(source)
        digest = compute_file_digest(source)
        with open(source, 'wb') as f:
            f.write(b'mutated-bytes-here')
        with pytest.raises(StagingDigestMismatchError):
            verify_source_ownership(source, size, digest)

    def test_verify_source_ownership_accepts_unchanged(self, staging_dir):
        source = write_file(staging_dir, 'source.csv', b'original')
        size = os.path.getsize(source)
        digest = compute_file_digest(source)
        assert verify_source_ownership(source, size, digest) is True

    def test_retry_path_does_not_scan_ledger_directory(self, staging_dir):
        # A forward in-progress upload must not pay the cost of the thousands
        # of historical receipts sitting in the ledger directory.
        source = write_file(staging_dir, 'source.csv', b'forward-upload')
        ledger = ledger_for_path(source)
        ledger.register_staged(
            'source.csv',
            KIND_UPLOAD,
            source_name=source,
            owner='upload-1',
            size=os.path.getsize(source),
        )

        real_listdir = os.listdir

        def fail_on_ledger_list(path):
            if os.path.normpath(path) == os.path.normpath(ledger.ledger_dir):
                raise AssertionError('retry path must not scan the ledger')
            return real_listdir(path)

        with mock.patch('s3transfer.staging.os.listdir',
                        side_effect=fail_on_ledger_list):
            ledger.note_attempt('source.csv')
            ledger.note_attempt('source.csv')
        assert ledger.get_entry('source.csv')['attempts'] == 2


def test_is_process_alive_semantics():
    assert is_process_alive(os.getpid()) is True
    assert is_process_alive(None) is True
    assert is_process_alive(999999) is False


def test_forward_upload_cost_is_independent_of_receipt_count(staging_dir):
    # Structural p95 guard: a forward in-progress upload only stats its own
    # source and rewrites one small JSON entry.  It must never enumerate or
    # digest the historical receipts, so its cost stays O(1) regardless of
    # how many old receipts share the ledger.  This constant work is what
    # keeps the forward-path p95 within a fixed budget rather than growing
    # with ledger population.
    populated = StagingLedger(staging_dir)
    for index in range(500):
        name = f'receipt-{index}.tmp'
        write_file(staging_dir, name, b'r')
        populated.register_staged(name, KIND_DOWNLOAD, owner='old')
    hot = write_file(staging_dir, 'hot-source.csv', b'hot')

    real_listdir = os.listdir
    real_digest = compute_file_digest
    listdir_calls = []
    digest_calls = []

    def counting_listdir(path):
        listdir_calls.append(path)
        return real_listdir(path)

    def counting_digest(filename, *args, **kwargs):
        digest_calls.append(filename)
        return real_digest(filename, *args, **kwargs)

    with mock.patch(
        's3transfer.staging.os.listdir', side_effect=counting_listdir
    ), mock.patch(
        's3transfer.staging.compute_file_digest',
        side_effect=counting_digest,
    ):
        populated.register_staged(
            'hot-source.csv',
            KIND_UPLOAD,
            source_name=hot,
            owner='hot',
            size=os.path.getsize(hot),
        )
        populated.note_attempt('hot-source.csv')
        populated.note_attempt('hot-source.csv')

    # The forward path never lists the ledger directory and never digests a
    # receipt body, even with 500 historical entries present.
    assert not any(
        os.path.normpath(p) == os.path.normpath(populated.ledger_dir)
        for p in listdir_calls
    )
    assert digest_calls == []
    entry = populated.get_entry('hot-source.csv')
    assert entry['state'] == STATE_STAGED
    assert entry['attempts'] == 2
