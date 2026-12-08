# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Staging area bookkeeping for filename based transfers.

The transfer managers stream downloads through temporary files living next
to the final destination and stream uploads from caller provided source
files.  A number of failure modes are only distinguishable if the bytes on
disk carry evidence that can be checked independently of any single API
response:

* A cleaner may delete a temporary source before the (retryable) upload
  reading it has finished.
* A repeatedly aborted download leaves its temporary file behind with no
  owner still running.
* A service can acknowledge a completed request without the object being
  durably observable yet, so local cleanup must not be equated with
  warehouse acceptance.

This module keeps that evidence in a per-directory ledger written with
``O_CREAT | O_EXCL`` plus atomic ``os.replace`` semantics.  Every decision
about a staged file is backed by a credential (a size plus a content
digest) that is cheap to recompute from disk, and ledger scans only read
small JSON entry metadata.  A full body digest is at most one bounded,
chunked read of the single file that is actually being judged, never a
read of every staged object.
"""
import hashlib
import json
import logging
import os
import threading
import time

from s3transfer.utils import OSUtils, random_file_extension

logger = logging.getLogger(__name__)

LEDGER_DIRNAME = '.s3transfer-staging'
# Suffix used for the in-progress ledger document of a single staging
# record.  Completed records drop the suffix so a partially written entry
# can never be mistaken for evidence.
LEDGER_PART_SUFFIX = '.part'
LEDGER_TEMP_PREFIX = 'staging-'

# Staging kinds.
KIND_DOWNLOAD = 'download'
KIND_UPLOAD = 'upload'

# Record lifecycle states.
STATE_STAGED = 'staged'
STATE_ARCHIVED = 'archived'

# Schema of the JSON documents.  Bumping this lets future readers reject
# entries they do not understand instead of acting on stale assumptions.
LEDGER_VERSION = 1

_DIGEST_BLOCK_SIZE = 1024 * 1024


class StagingError(Exception):
    """Base class for staging ledger errors."""


class StagingCredentialError(StagingError):
    """Raised when a staged file cannot prove its identity on disk."""


class StagingFileMissingError(StagingCredentialError):
    """Raised when a staged file is gone before it can be verified."""


class StagingDigestMismatchError(StagingCredentialError):
    """Raised when a staged file no longer matches its recorded digest."""


def compute_file_digest(
    filename,
    algorithm='sha256',
    size=None,
    block_size=_DIGEST_BLOCK_SIZE,
):
    """Compute a content digest without loading the whole file in memory.

    The file is read in fixed size chunks so verification cost is bounded by
    the single file under judgment rather than the whole staging directory.
    """
    hasher = hashlib.new(algorithm)
    bytes_seen = 0
    with open(filename, 'rb') as f:
        while True:
            chunk = f.read(block_size)
            if not chunk:
                break
            hasher.update(chunk)
            bytes_seen += len(chunk)
    if size is not None and bytes_seen != size:
        raise StagingCredentialError(
            f'Size of {filename} changed while digesting: '
            f'expected {size}, saw {bytes_seen}'
        )
    return hasher.hexdigest()


def probe_openable(filename):
    """Check that a workstation can still open the staged file.

    This opens the file for reading and closes it immediately without
    reading the body, so the check is constant cost regardless of object
    size.
    """
    try:
        f = open(filename, 'rb')
    except OSError as e:
        raise StagingCredentialError(
            f'Staged file {filename} can no longer be opened: {e}'
        )
    f.close()
    return True


def is_process_alive(pid):
    """Whether a process id still belongs to a running process.

    A ``None`` pid means ownership was recorded without process tracking, so
    the safe assumption is that the owner is still active.
    """
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists but belongs to another user; it is alive.
        return True
    except OSError:
        # Liveness cannot be disproved (e.g. platform limitations).  Keep the
        # file rather than risk reaping bytes a workstation still needs.
        return True
    return True


class StagingLedger:
    """Persistent, thread safe bookkeeping for one staging directory.

    A ledger lives in a hidden directory alongside the staged files it
    describes.  Each record is an append-only style JSON document named
    after the staged file's base name; state transitions rewrite the
    document atomically (temp file plus ``os.replace``) so a crash at any
    point leaves either the old or the new truth, never a truncated
    document.
    """

    def __init__(self, staging_dir, clock=None):
        self._staging_dir = os.path.abspath(staging_dir)
        self._ledger_dir = os.path.join(self._staging_dir, LEDGER_DIRNAME)
        self._lock = threading.RLock()
        self._clock = clock or time.time

    @property
    def staging_dir(self):
        return self._staging_dir

    @property
    def ledger_dir(self):
        return self._ledger_dir

    def _ensure_ledger_dir(self):
        # Only create the ledger subdirectory when its parent already
        # exists.  Using a single-level mkdir (rather than makedirs) avoids
        # silently creating a missing download target directory and masking
        # the IOError the caller is expected to get when opening it.
        if not os.path.isdir(self._staging_dir):
            raise FileNotFoundError(
                f'Staging directory does not exist: {self._staging_dir}'
            )
        try:
            os.mkdir(self._ledger_dir)
        except FileExistsError:
            if not os.path.isdir(self._ledger_dir):
                raise

    def _entry_path(self, staged_name):
        return os.path.join(self._ledger_dir, staged_name + '.json')

    def _temp_entry_path(self, staged_name):
        return os.path.join(
            self._ledger_dir,
            f'{LEDGER_TEMP_PREFIX}{staged_name}-{random_file_extension()}'
            f'{LEDGER_PART_SUFFIX}',
        )

    def _write_entry(self, staged_name, entry):
        self._ensure_ledger_dir()
        final_path = self._entry_path(staged_name)
        temp_path = self._temp_entry_path(staged_name)
        payload = json.dumps(entry, sort_keys=True)
        # The temp document carries a .part suffix and is renamed atomically
        # so readers never observe a half-written record.
        fd = os.open(
            temp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            OSUtils().remove_file(temp_path)
            raise
        os.replace(temp_path, final_path)

    def _read_entry(self, staged_name):
        path = self._entry_path(staged_name)
        with open(path) as f:
            entry = json.load(f)
        if entry.get('version') != LEDGER_VERSION:
            raise StagingError(
                f'Unsupported ledger version in {path}: '
                f'{entry.get("version")}'
            )
        return entry

    def register_staged(
        self,
        staged_name,
        kind,
        final_name=None,
        source_name=None,
        owner=None,
        owner_pid=None,
        size=None,
        digest=None,
        digest_algorithm='sha256',
        extra=None,
    ):
        """Record that a staged file now exists and who it belongs to.

        The credential (``size`` and ``digest``) may be attached later via
        :meth:`attach_credential` for downloads that are registered before
        their bytes have finished landing.  An entry without a credential is
        never treated as proof of the bytes; it only tracks ownership and
        lifecycle.  ``owner_pid`` lets a later cleanup pass tell a live
        workstation apart from a process that died holding the file.
        """
        if kind not in (KIND_DOWNLOAD, KIND_UPLOAD):
            raise StagingError(f'Unknown staging kind: {kind}')
        now = self._clock()
        entry = {
            'version': LEDGER_VERSION,
            'kind': kind,
            'state': STATE_STAGED,
            'staged_name': staged_name,
            'final_name': final_name,
            'source_name': source_name,
            'size': size,
            'digest_algorithm': digest_algorithm,
            'digest': digest,
            'owner': owner,
            'owner_pid': owner_pid,
            'orphaned_at': None,
            'created_at': now,
            'updated_at': now,
            'attempts': 0,
            'history': [
                {
                    'event': 'staged',
                    'at': now,
                    'owner': owner,
                }
            ],
        }
        if extra:
            entry['extra'] = extra
        with self._lock:
            self._write_entry(staged_name, entry)
        return entry

    def attach_credential(self, staged_name, size, digest):
        """Attach the size/digest credential once the bytes are complete."""
        with self._lock:
            entry = self._read_entry(staged_name)
            entry['size'] = size
            entry['digest'] = digest
            entry['updated_at'] = self._clock()
            entry['history'].append(
                {'event': 'credential-attached', 'at': entry['updated_at']}
            )
            self._write_entry(staged_name, entry)
            return entry

    def note_attempt(self, staged_name):
        """Record one more transmission attempt (e.g. an upload retry)."""
        with self._lock:
            entry = self._read_entry(staged_name)
            entry['attempts'] += 1
            entry['updated_at'] = self._clock()
            entry['history'].append(
                {'event': 'attempt', 'at': entry['updated_at']}
            )
            self._write_entry(staged_name, entry)
            return entry

    def release_owner(self, staged_name, reason='abandoned'):
        """Mark the owner as gone (failure, cancel or process abort).

        The bytes are not deleted here; the next normal cleanup pass decides
        their fate from the recorded evidence.  ``orphaned_at`` starts the
        grace clock used by the reaper.  A hard crash that never gets to call
        this method is covered by falling back to the entry's creation time.
        """
        with self._lock:
            entry = self._read_entry(staged_name)
            entry['owner'] = None
            entry['owner_pid'] = None
            now = self._clock()
            entry['orphaned_at'] = now
            entry['updated_at'] = now
            entry['history'].append(
                {
                    'event': 'owner-released',
                    'at': now,
                    'reason': reason,
                }
            )
            self._write_entry(staged_name, entry)
            return entry

    def mark_archived(self, staged_name, evidence=None):
        """Mark a staged file as archived into its final destination.

        Archiving records the evidence (e.g. the remote ETag or the local
        final filename) backing the claim that the bytes reached the real
        target.  It does not delete the staged file itself; that decision
        belongs to :class:`StagingReaper`.
        """
        with self._lock:
            entry = self._read_entry(staged_name)
            now = self._clock()
            entry['state'] = STATE_ARCHIVED
            entry['updated_at'] = now
            if evidence:
                entry.setdefault('archive_evidence', {}).update(evidence)
            entry['history'].append(
                {
                    'event': 'archived',
                    'at': now,
                    'evidence': evidence or {},
                }
            )
            self._write_entry(staged_name, entry)
            return entry

    def verify_credential(self, staged_name):
        """Recompute the on-disk credential and compare with the record.

        Only the single file named by the entry is read, in bounded chunks.
        Returns the loaded entry on success; raises a
        :class:`StagingCredentialError` subclass if the entry has no
        credential, the file is missing, or it no longer matches.
        """
        with self._lock:
            entry = self._read_entry(staged_name)
            if entry['digest'] is None or entry['size'] is None:
                raise StagingCredentialError(
                    f'No credential recorded for staged file '
                    f'{entry["staged_name"]}'
                )
            staged_path = self._staged_path(entry)
            if not os.path.exists(staged_path):
                raise StagingFileMissingError(
                    f'Staged file {staged_path} no longer exists'
                )
            actual_size = os.path.getsize(staged_path)
            if actual_size != entry['size']:
                raise StagingDigestMismatchError(
                    f'Size of {staged_path} is {actual_size}, '
                    f'ledger records {entry["size"]}'
                )
            actual_digest = compute_file_digest(
                staged_path,
                algorithm=entry['digest_algorithm'],
                size=actual_size,
            )
            if actual_digest != entry['digest']:
                raise StagingDigestMismatchError(
                    f'Digest of {staged_path} is {actual_digest}, '
                    f'ledger records {entry["digest"]}'
                )
            return entry

    def get_entry(self, staged_name):
        with self._lock:
            return self._read_entry(staged_name)

    def iter_entries(self):
        """Yield every well-formed record in the ledger.

        Partial ``.part`` documents and unreadable entries are skipped (and
        logged) rather than aborting the scan, so one corrupt record cannot
        block cleanup of the rest.
        """
        if not os.path.isdir(self._ledger_dir):
            return
        for name in sorted(os.listdir(self._ledger_dir)):
            if not name.endswith('.json'):
                continue
            staged_name = name[: -len('.json')]
            try:
                yield self._read_entry(staged_name)
            except (OSError, ValueError, StagingError) as e:
                logger.debug(
                    'Skipping unreadable staging entry %s: %s', name, e
                )

    def remove_entry(self, staged_name):
        with self._lock:
            OSUtils().remove_file(self._entry_path(staged_name))

    def _staged_path(self, entry):
        # Upload entries describe caller owned source files, which may live
        # anywhere; everything else lives in the staging directory.
        if entry['kind'] == KIND_UPLOAD and entry.get('source_name'):
            return os.path.abspath(entry['source_name'])
        return os.path.join(self._staging_dir, entry['staged_name'])


def _is_older_than(seconds, mtime, now):
    return seconds is not None and (now - mtime) >= seconds


class StagingReaper:
    """Applies keep-or-reap decisions using ledger evidence.

    The reaper never trusts a file's presence alone.  Keep decisions are
    made from entry metadata and, for files a workstation may still be
    reading, a body-free open probe.  A full digest is only recomputed for
    the single orphan file that is about to be reaped, so scanning a
    directory holding thousands of old receipts never reads thousands of
    bodies.
    """

    def __init__(self, ledger, osutil=None, clock=None):
        self._ledger = ledger
        self._clock = clock or time.time
        self._osutil = osutil or OSUtils()

    def _final_path(self, entry):
        final_name = entry.get('final_name')
        if not final_name:
            return None
        if os.path.isabs(final_name):
            return final_name
        return os.path.join(self._ledger.staging_dir, final_name)

    def plan(
        self,
        orphan_min_age_seconds=None,
        now=None,
        verify_before_reap=True,
    ):
        """Decide the disposition of every staged file.

        Returns a list of dictionaries, each containing the ledger ``entry``
        and a ``disposition`` of ``keep`` or ``reap`` plus the reason.  The
        plan performs no mutation, which makes the timing of cleanup, retry
        and final acceptance independently testable.
        """
        if now is None:
            now = self._clock()
        decisions = []
        for entry in self._ledger.iter_entries():
            decisions.append(
                self._plan_entry(
                    entry, orphan_min_age_seconds, now, verify_before_reap
                )
            )
        return decisions

    def _plan_entry(
        self, entry, orphan_min_age_seconds, now, verify_before_reap
    ):
        staged_path = self._ledger._staged_path(entry)
        base = {'entry': entry, 'staged_path': staged_path}

        if entry['kind'] == KIND_UPLOAD:
            # Upload entries describe caller owned original files.  The
            # transfer never owns these bytes, so the reaper must never
            # delete the file; it can only drop its bookkeeping record.
            if not os.path.exists(staged_path):
                return {
                    **base,
                    'disposition': 'reap',
                    'reason': 'staged-file-missing',
                    'reap_record_only': True,
                }
            return {
                **base,
                'disposition': 'keep',
                'reason': 'caller-owned-source',
                'reap_record_only': True,
            }

        # Download staging.  An archived record is judged against the real
        # destination first, because the staged copy is expected to be gone
        # once the rename has happened.
        if entry['state'] == STATE_ARCHIVED:
            final_path = self._final_path(entry)
            if final_path and os.path.exists(final_path):
                # The archived version can be traced back from the real
                # destination, so the staging copy is redundant.
                return {
                    **base,
                    'disposition': 'reap',
                    'reason': 'archived-and-final-present',
                    'final_path': final_path,
                }
            if not os.path.exists(staged_path):
                # Neither the staged bytes nor an observable destination
                # remain, so only metadata is left.
                return {
                    **base,
                    'disposition': 'reap',
                    'reason': 'staged-file-missing',
                }
            # Archive was claimed (e.g. service acknowledgement) but the
            # destination is not observable yet: keep until acceptance and
            # the rename actually land.
            return {
                **base,
                'disposition': 'keep',
                'reason': 'archived-final-not-observable',
            }

        if not os.path.exists(staged_path):
            # The bytes are gone already (a cleaner ran first).  Only ledger
            # metadata remains, so the record can be reaped without touching
            # any object body.
            return {
                **base,
                'disposition': 'reap',
                'reason': 'staged-file-missing',
            }

        if entry.get('owner') and is_process_alive(entry.get('owner_pid')):
            # A live workstation may still be reading this file.  Prove it
            # can actually be opened without reading its body.
            try:
                probe_openable(staged_path)
            except StagingCredentialError as e:
                return {
                    **base,
                    'disposition': 'reap',
                    'reason': 'owner-active-but-unopenable',
                    'detail': str(e),
                }
            return {
                **base,
                'disposition': 'keep',
                'reason': 'owner-active',
            }

        # The recorded owner is gone (or its process died without releasing
        # ownership).  Respect the grace period so a transfer that is simply
        # between attempts is not reaped out from under a still-running job.
        orphan_since = entry.get('orphaned_at') or entry['created_at']
        if not _is_older_than(orphan_min_age_seconds, orphan_since, now):
            return {
                **base,
                'disposition': 'keep',
                'reason': 'recent-orphan-grace',
            }

        reason = 'orphan-aged-out'
        if verify_before_reap and entry['digest'] is not None:
            # One bounded read of this single candidate file, purely as a
            # safety audit before deletion.  Entries without a credential
            # (a crash before the bytes completed) are reaped metadata-only.
            try:
                self._ledger.verify_credential(entry['staged_name'])
                reason = 'orphan-aged-out-credential-verified'
            except StagingDigestMismatchError as e:
                reason = 'orphan-credential-mismatch'
                base['detail'] = str(e)
            except StagingFileMissingError:
                return {
                    **base,
                    'disposition': 'reap',
                    'reason': 'staged-file-missing',
                }
        return {**base, 'disposition': 'reap', 'reason': reason}

    def reap(
        self,
        orphan_min_age_seconds=None,
        now=None,
        dry_run=False,
        verify_before_reap=True,
    ):
        """Execute the cleanup plan and return the applied decisions.

        ``dry_run`` reports decisions without removing anything.  Reaping a
        file also removes its ledger entry; kept files keep their evidence.
        """
        decisions = self.plan(
            orphan_min_age_seconds=orphan_min_age_seconds,
            now=now,
            verify_before_reap=verify_before_reap,
        )
        applied = []
        for decision in decisions:
            if decision['disposition'] != 'reap' or dry_run:
                applied.append(decision)
                continue
            staged_path = decision['staged_path']
            if decision.get('reap_record_only'):
                # Caller owned files are never deleted by the transfer.
                removed = False
            else:
                self._osutil.remove_file(staged_path)
                removed = not os.path.exists(staged_path)
            self._ledger.remove_entry(decision['entry']['staged_name'])
            decision = {**decision, 'removed': removed}
            applied.append(decision)
        return applied


def ledger_for_path(filename):
    """Return the ledger responsible for files staged beside ``filename``."""
    return StagingLedger(
        os.path.dirname(os.path.abspath(filename)) or os.curdir
    )


def check_source_available(source_name, expected_size=None):
    """Stat-only precondition before (re)opening an upload source.

    The source file is opened lazily by the transfer tasks; this check runs
    immediately before an attempt so a cleaner that raced ahead fails fast
    with a precise error instead of a vague read failure mid-upload.  It
    never reads the body.
    """
    if not os.path.exists(source_name):
        raise StagingFileMissingError(
            f'Upload source {source_name} was removed before it could be '
            'read; retry requires the original caller file'
        )
    if expected_size is not None:
        actual_size = os.path.getsize(source_name)
        if actual_size != expected_size:
            raise StagingDigestMismatchError(
                f'Upload source {source_name} size is {actual_size}, '
                f'expected {expected_size}'
            )
    return True


def verify_source_ownership(
    source_name,
    expected_size,
    expected_digest,
    digest_algorithm='sha256',
):
    """Check that a caller's source file still proves its ownership claim.

    Uploads open the source lazily and may retry after the caller's cleaner
    has already deleted or replaced it.  This re-checks the full credential
    (existence, size and digest) and only reads the one source file, in
    bounded chunks.
    """
    check_source_available(source_name, expected_size)
    actual_digest = compute_file_digest(
        source_name, algorithm=digest_algorithm, size=expected_size
    )
    if actual_digest != expected_digest:
        raise StagingDigestMismatchError(
            f'Upload source {source_name} digest {actual_digest} does not '
            f'match the registered caller credential {expected_digest}'
        )
    return True
