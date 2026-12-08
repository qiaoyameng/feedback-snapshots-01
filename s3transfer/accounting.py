"""Recomputable transfer accounting for s3transfer.

Two independent, recomputable measures back reporting systems:

``wire_bytes`` (transport cost)
    Payload bytes this process actually read from, or wrote to, a request or
    response body.  A retried upload reads the same body again and therefore
    increases this measure.  A server-side copy never sends a request body
    from this host and contributes zero.

``settled_bytes`` (ingest)
    Bytes of the final artifact acknowledged by S3.  For a multipart upload
    or copy this is the sum of the parts selected by the completion receipt,
    never the sum of every part response that happened to succeed earlier.

Every fact is an immutable receipt in an append-only journal.  Request
receipts carry a digest and a byte count; artifact receipts carry the final
signed object identity.  No request body payload is retained in memory after
it has been digested, so a ledger that has settled a request keeps only
compact evidence for it.
"""

import copy
import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

WIRE_BYTES = 'wire_bytes'
TRANSFER_COST_BYTES = WIRE_BYTES
REQUEST_BYTES = 'request_bytes'
RECEIVED_BYTES = 'received_bytes'
CUMULATIVE_BYTES = WIRE_BYTES
ARTIFACT_BYTES = 'artifact_bytes'
SETTLED_BYTES = 'settled_bytes'
INGEST_BYTES = SETTLED_BYTES

SUCCESS = 'success'
FAILED = 'failed'
CANCELLED = 'cancelled'
PENDING = 'pending'
AMENDED = 'amended'

JOB_EVENT = 'job'
REQUEST_EVENT = 'request'
ARTIFACT_EVENT = 'artifact'
FINAL_EVENT = 'final'
FAILURE_EVENT = 'failure'
AMEND_EVENT = 'amend'

SEND = 'send'
RECEIVE = 'receive'

EMPTY_DIGEST = hashlib.sha256(b'').hexdigest()


def digest_bytes(data):
    """Return the attestation digest for a payload."""
    if data is None:
        return EMPTY_DIGEST
    if isinstance(data, str):
        data = data.encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def target_key(bucket, key, version_id=None):
    """Canonical target identity, kept per job rather than per key alone."""
    target = f's3://{bucket}/{key}'
    if version_id is not None:
        target = f'{target}?versionId={version_id}'
    return target


def _now():
    return time.time()


class _Digester:
    """Streaming digest and count with no payload retention."""

    __slots__ = ('_hasher', '_count')

    def __init__(self):
        self._hasher = hashlib.sha256()
        self._count = 0

    @property
    def count(self):
        return self._count

    def update(self, data):
        if data:
            self._hasher.update(data)
            self._count += len(data)
        return self._count

    def hexdigest(self):
        return self._hasher.hexdigest()


@dataclass(slots=True)
class RequestReceipt:
    """Payload evidence for one request attempt."""

    receipt_id: str
    job_id: str
    operation: Optional[str] = None
    direction: str = SEND
    body_present: bool = True
    byte_count: int = 0
    digest: Optional[str] = None
    status: str = SUCCESS
    attempt: int = 0
    part_number: Optional[int] = None
    target: Optional[str] = None
    sequence: int = 0
    at: float = 0.0
    meta: dict = field(default_factory=dict)

    @property
    def bytes(self):
        return self.byte_count

    def to_dict(self):
        return {
            'receipt_id': self.receipt_id,
            'job_id': self.job_id,
            'operation': self.operation,
            'direction': self.direction,
            'body_present': self.body_present,
            'bytes': self.byte_count,
            'digest': self.digest,
            'status': self.status,
            'attempt': self.attempt,
            'part_number': self.part_number,
            'target': self.target,
            'sequence': self.sequence,
            'at': self.at,
            'meta': dict(self.meta),
        }


@dataclass(slots=True)
class ArtifactReceipt:
    """Evidence for the artifact a job leaves behind."""

    artifact_id: str
    job_id: str
    target: Optional[str] = None
    byte_count: Optional[int] = None
    etag: Optional[str] = None
    version_id: Optional[str] = None
    checksum: Optional[str] = None
    digest: Optional[str] = None
    selected_parts: list = field(default_factory=list)
    final: bool = True
    signed: bool = True
    part_number: Optional[int] = None
    status: str = SUCCESS
    amended: bool = False
    sequence: int = 0
    at: float = 0.0
    meta: dict = field(default_factory=dict)

    @property
    def bytes(self):
        return self.byte_count

    @property
    def has_evidence(self):
        return bool(
            self.final
            and self.status == SUCCESS
            and (self.signed or self.etag or self.checksum or self.digest)
        )

    def selected(self):
        return [dict(part) for part in self.selected_parts]

    def to_dict(self):
        return {
            'artifact_id': self.artifact_id,
            'job_id': self.job_id,
            'target': self.target,
            'bytes': self.byte_count,
            'etag': self.etag,
            'version_id': self.version_id,
            'checksum': self.checksum,
            'digest': self.digest,
            'selected_parts': [dict(part) for part in self.selected_parts],
            'final': self.final,
            'signed': self.signed,
            'part_number': self.part_number,
            'status': self.status,
            'amended': self.amended,
            'sequence': self.sequence,
            'at': self.at,
            'meta': dict(self.meta),
        }


@dataclass(slots=True)
class PartFact:
    """Compact, body-free fact for a single part response."""

    part_number: int
    byte_count: Optional[int] = None
    etag: Optional[str] = None
    checksum: Optional[str] = None
    at: float = 0.0

    def to_dict(self):
        return {
            'PartNumber': self.part_number,
            'bytes': self.byte_count,
            'ETag': self.etag,
        }


@dataclass(slots=True)
class JobRecord:
    """All facts for one independently reconcilable transfer job."""

    job_id: str
    operation: Optional[str] = None
    target: Optional[str] = None
    bucket: Optional[str] = None
    key: Optional[str] = None
    version_id: Optional[str] = None
    status: str = PENDING
    started_at: float = 0.0
    finished_at: Optional[float] = None
    expected_size: Optional[int] = None
    error: Optional[str] = None
    request_ids: list = field(default_factory=list)
    artifact_ids: list = field(default_factory=list)
    part_ids: list = field(default_factory=list)
    part_facts: list = field(default_factory=list)
    final_artifact_id: Optional[str] = None
    wire_bytes: int = 0
    provisional_bytes: int = 0
    settled_bytes: Optional[int] = None
    amendments: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def cumulative_bytes(self):
        return self.wire_bytes

    @property
    def has_request_body(self):
        return bool(self.request_ids)

    @property
    def settled(self):
        return self.settled_bytes is not None

    def to_dict(self):
        return {
            'job_id': self.job_id,
            'operation': self.operation,
            'target': self.target,
            'bucket': self.bucket,
            'key': self.key,
            'version_id': self.version_id,
            'status': self.status,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'expected_size': self.expected_size,
            'error': self.error,
            'request_ids': list(self.request_ids),
            'artifact_ids': list(self.artifact_ids),
            'part_ids': list(self.part_ids),
            'part_facts': [fact.to_dict() for fact in self.part_facts],
            'final_artifact_id': self.final_artifact_id,
            'wire_bytes': self.wire_bytes,
            'provisional_bytes': self.provisional_bytes,
            'settled_bytes': self.settled_bytes,
            'amendments': [dict(item) for item in self.amendments],
            'meta': dict(self.meta),
        }


class JobView:
    """A mutable handle used to record facts about one job."""

    def __init__(self, ledger, job_id):
        self._ledger = ledger
        self.job_id = job_id

    def sent(self, byte_count, digest=None, **kwargs):
        return self._ledger.record_request(
            job_id=self.job_id,
            direction=SEND,
            byte_count=byte_count,
            digest=digest,
            **kwargs,
        )

    send = sent

    def received(self, byte_count, digest=None, **kwargs):
        return self._ledger.record_request(
            job_id=self.job_id,
            direction=RECEIVE,
            byte_count=byte_count,
            digest=digest,
            **kwargs,
        )

    receive = received

    def settle(self, byte_count=None, **kwargs):
        return self._ledger.record_artifact(
            job_id=self.job_id, byte_count=byte_count, **kwargs
        )

    def part(self, part_number, byte_count=None, etag=None, checksum=None,
             final=False):
        if not final:
            self._ledger.note_part(
                self.job_id, part_number, byte_count, etag, checksum,
                final=False,
            )
            return None
        return self._ledger.note_part(
            self.job_id, part_number, byte_count, etag, checksum,
            final=final,
        )

    def fail(self, error=None, status=FAILED, **kwargs):
        return self._ledger.finalize_job(
            self.job_id, status=status, error=error, **kwargs
        )

    def finish(self, **kwargs):
        return self._ledger.finalize_job(self.job_id, **kwargs)

    def backfill(self, byte_count=None, **kwargs):
        return self._ledger.backfill_artifact(
            self.job_id, byte_count=byte_count, **kwargs
        )

    amend = backfill


class _Journal:
    """Append-only journal; records never contain payload bytes."""

    def __init__(self, path=None, fsync=False):
        if path == '':
            path = None
        self._path = path
        self._fsync = fsync
        self._lock = threading.Lock()
        self._records = []
        if path is not None:
            directory = os.path.dirname(os.path.abspath(path))
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            open(path, 'a').close()

    def append(self, record):
        record = dict(record)
        with self._lock:
            self._records.append(record)
            if self._path is not None:
                line = json.dumps(record, sort_keys=True)
                with open(self._path, 'a', encoding='utf-8') as f:
                    f.write(line + '\n')
                    if self._fsync:
                        f.flush()
                        os.fsync(f.fileno())

    def append_many(self, records):
        with self._lock:
            self._records.extend(records)
            if self._path is not None:
                with open(self._path, 'a', encoding='utf-8') as f:
                    for record in records:
                        f.write(json.dumps(record, sort_keys=True) + '\n')
                    if self._fsync:
                        f.flush()
                        os.fsync(f.fileno())

    def drain_fast(self, entries):
        if not entries:
            return
        records = []
        for entry in entries:
            (
                event,
                job_id,
                part_number,
                byte_count,
                etag,
                checksum,
                at,
            ) = entry
            records.append({
                'event': event,
                'job_id': job_id,
                'artifact_id': (
                    f'part-{job_id}-{part_number}'
                ),
                'part_number': part_number,
                'bytes': byte_count,
                'etag': etag,
                'checksum': checksum,
                'selected_parts': [],
                'final': False,
                'signed': False,
                'status': SUCCESS,
                'at': at,
            })
        self.append_many(records)

    def flush_fast(self):
        pass

    def records(self):
        with self._lock:
            return [dict(record) for record in self._records]

    @classmethod
    def read(cls, path):
        records = []
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
        return records


class _State:
    def __init__(self):
        self.jobs = {}
        self.requests = {}
        self.artifacts = {}


class TransferLedger:
    """Thread-safe ledger of recomputable transfer facts."""

    def __init__(self, journal_path=None, fsync=False):
        self._journal = _Journal(journal_path, fsync=fsync)
        self._state = _State()
        self._pending_parts = {}
        self._lock = threading.RLock()
        self._sequence = 0
        self._id_counter = 0

    @property
    def journal_path(self):
        return self._journal._path

    def _next_sequence(self):
        with self._lock:
            self._sequence += 1
            return self._sequence

    def _new_id(self, prefix):
        self._id_counter += 1
        return prefix + '-' + str(self._id_counter)

    def witness_reader(self, fileobj, job_id=None, **receipt_kwargs):
        """Wrap a request body so its consumed bytes are witnessed."""
        return DigestingReader(fileobj, self, job_id, **receipt_kwargs)

    def start_job(self, operation=None, bucket=None, key=None,
                  version_id=None, expected_size=None, target=None, **meta):
        """Open a new independently reconcilable job."""
        job_id = self._new_id('job')
        if target is None and bucket is not None and key is not None:
            target = target_key(bucket, key, version_id)
        job = JobRecord(
            job_id=job_id,
            operation=operation,
            target=target,
            bucket=bucket,
            key=key,
            version_id=version_id,
            started_at=_now(),
            expected_size=expected_size,
            meta=dict(meta),
        )
        with self._lock:
            self._state.jobs[job_id] = job
            self._pending_parts[job_id] = []
        self._journal.append({
            'event': JOB_EVENT,
            'job_id': job_id,
            'operation': operation,
            'target': target,
            'bucket': bucket,
            'key': key,
            'version_id': version_id,
            'expected_size': expected_size,
            'at': job.started_at,
            'sequence': self._next_sequence(),
        })
        return JobView(self, job_id)

    def update_job(self, job_id, **fields):
        """Record non-payload facts, such as a late-discovered size."""
        with self._lock:
            job = self._state.jobs[job_id]
            for name, value in fields.items():
                if name == 'expected_size':
                    job.expected_size = value
                elif name == 'target':
                    job.target = value
                elif name == 'version_id':
                    job.version_id = value
                else:
                    job.meta[name] = value
        self._journal.append({
            'event': JOB_EVENT,
            'job_id': job_id,
            'update': dict(fields),
            'at': _now(),
            'sequence': self._next_sequence(),
        })

    def rename_target(self, job_id, target):
        """Point a job at its final local artifact after a safe rename."""
        return self.update_job(job_id, target=target)

    def note_part(self, job_id, part_number, byte_count=None, etag=None,
                  checksum=None, final=True):
        """Record a part response without paying for a full receipt object.

        The compact fact is materialized as a receipt only when a report,
        evidence view, or completion settlement asks for it.
        """
        if not final:
            self._pending_parts[job_id].append(
                (part_number, byte_count, etag, checksum, _now())
            )
            return None
        job = self._state.jobs[job_id]
        at = _now()
        fact = PartFact(part_number, byte_count, etag, checksum, at)
        job.part_facts.append(fact)
        if byte_count is not None:
            job.provisional_bytes += byte_count
        return fact

    def record_request(self, job_id=None, operation=None, direction=SEND,
                       byte_count=0, digest=None, body_present=True,
                       status=SUCCESS, attempt=0, part_number=None,
                       target=None, **meta):
        """Record one request attempt's payload evidence."""
        receipt = RequestReceipt(
            receipt_id=self._new_id('req'),
            job_id=job_id,
            operation=operation,
            direction=direction,
            body_present=body_present,
            byte_count=int(byte_count or 0),
            digest=digest,
            status=status,
            attempt=attempt,
            part_number=part_number,
            target=target,
            sequence=self._next_sequence(),
            at=_now(),
            meta=dict(meta),
        )
        with self._lock:
            self._state.requests[receipt.receipt_id] = receipt
            job = self._state.jobs.get(job_id)
            if job is not None:
                job.request_ids.append(receipt.receipt_id)
                job.wire_bytes += receipt.byte_count
        self._journal.append({
            'event': REQUEST_EVENT,
            'job_id': job_id,
            'receipt_id': receipt.receipt_id,
            'operation': operation,
            'direction': direction,
            'body_present': body_present,
            'bytes': receipt.byte_count,
            'digest': digest,
            'status': status,
            'attempt': attempt,
            'part_number': part_number,
            'target': target,
            'sequence': receipt.sequence,
            'at': receipt.at,
            'meta': receipt.meta,
        })
        return receipt

    # Backwards-compatible alias for explicit named arguments.
    def record_received(self, **kwargs):
        kwargs.setdefault('direction', RECEIVE)
        return self.record_request(**kwargs)

    def record_artifact(self, job_id=None, target=None, byte_count=None,
                        etag=None, version_id=None, checksum=None,
                        digest=None, selected_parts=None, final=True,
                        signed=True, part_number=None, status=SUCCESS,
                        **meta):
        """Record the receipt for an artifact produced by a job."""
        with self._lock:
            job = self._state.jobs.get(job_id)
            if target is None and job is not None:
                target = job.target
        artifact = ArtifactReceipt(
            artifact_id=self._new_id('art'),
            job_id=job_id,
            target=target,
            byte_count=byte_count,
            etag=etag,
            version_id=version_id,
            checksum=checksum,
            digest=digest,
            selected_parts=[dict(part) for part in (selected_parts or [])],
            final=final,
            signed=signed,
            part_number=part_number,
            status=status,
            sequence=self._next_sequence(),
            at=_now(),
            meta=dict(meta),
        )
        with self._lock:
            self._state.artifacts[artifact.artifact_id] = artifact
            if job is not None:
                job.artifact_ids.append(artifact.artifact_id)
                if part_number is not None:
                    job.part_ids.append(artifact.artifact_id)
                if final and artifact.byte_count is not None:
                    job.provisional_bytes += artifact.byte_count
                    job.final_artifact_id = artifact.artifact_id
                    job.settled_bytes = artifact.byte_count
        self._journal.append({
            'event': ARTIFACT_EVENT,
            'job_id': job_id,
            'artifact_id': artifact.artifact_id,
            'target': target,
            'bytes': artifact.byte_count,
            'etag': etag,
            'version_id': version_id,
            'checksum': checksum,
            'digest': digest,
            'selected_parts': artifact.selected_parts,
            'final': final,
            'signed': signed,
            'part_number': part_number,
            'status': status,
            'sequence': artifact.sequence,
            'at': artifact.at,
            'meta': artifact.meta,
        })
        return artifact

    def _materialize_pending(self, job_id):
        pending = self._pending_parts.get(job_id)
        if not pending:
            return
        job = self._state.jobs[job_id]
        facts = []
        records = []
        for part_number, byte_count, etag, checksum, at in pending:
            facts.append(
                PartFact(part_number, byte_count, etag, checksum, at)
            )
            records.append({
                'event': ARTIFACT_EVENT,
                'job_id': job_id,
                'artifact_id': f'part-{job_id}-{part_number}',
                'part_number': part_number,
                'bytes': byte_count,
                'etag': etag,
                'checksum': checksum,
                'selected_parts': [],
                'final': False,
                'signed': False,
                'status': SUCCESS,
                'at': at,
            })
        job.part_facts.extend(facts)
        job.provisional_bytes += sum(
            fact.byte_count or 0 for fact in facts
        )
        pending.clear()
        self._journal.append_many(records)

    def finalize_job(self, job_id, status=SUCCESS, error=None, **meta):
        """Finish a job, settling only from the final selected artifact."""
        with self._lock:
            self._materialize_pending(job_id)
            self._pending_parts.pop(job_id, None)
            job = self._state.jobs[job_id]
            job.status = status
            job.finished_at = _now()
            job.meta.update(meta)
            if error is not None:
                job.error = str(error)
            if status == SUCCESS:
                final = self._state.artifacts.get(job.final_artifact_id)
                if final is not None:
                    job.settled_bytes = final.byte_count
                else:
                    job.settled_bytes = None
            else:
                job.settled_bytes = None
            settlement = job.settled_bytes
            final_id = job.final_artifact_id
        self._journal.append({
            'event': FINAL_EVENT if status == SUCCESS else FAILURE_EVENT,
            'job_id': job_id,
            'status': status,
            'error': str(error) if error is not None else None,
            'settled_bytes': settlement,
            'final_artifact_id': final_id,
            'at': job.finished_at,
            'sequence': self._next_sequence(),
        })
        return job

    def backfill_artifact(self, job_id, byte_count=None, etag=None,
                          version_id=None, checksum=None, digest=None,
                          selected_parts=None, target=None, **meta):
        """Backfill a signed artifact for a job that failed before proving one."""
        artifact = self.record_artifact(
            job_id=job_id,
            target=target,
            byte_count=byte_count,
            etag=etag,
            version_id=version_id,
            checksum=checksum,
            digest=digest,
            selected_parts=selected_parts,
            final=True,
            signed=True,
            status=SUCCESS,
            amended=True,
            **meta,
        )
        with self._lock:
            job = self._state.jobs[job_id]
            previous_status = job.status
            job.amendments.append({
                'artifact_id': artifact.artifact_id,
                'previous_status': previous_status,
                'at': artifact.at,
            })
            job.status = AMENDED
            job.settled_bytes = artifact.byte_count
            job.final_artifact_id = artifact.artifact_id
        self._journal.append({
            'event': AMEND_EVENT,
            'job_id': job_id,
            'artifact_id': artifact.artifact_id,
            'target': artifact.target,
            'bytes': artifact.byte_count,
            'etag': etag,
            'previous_status': previous_status,
            'status': AMENDED,
            'sequence': self._next_sequence(),
            'at': artifact.at,
        })
        return artifact

    amend = backfill_artifact

    def _copy_job(self, job_id):
        with self._lock:
            return copy.deepcopy(self._state.jobs[job_id])

    def get_job(self, job_id):
        return self._copy_job(job_id)

    def jobs(self):
        with self._lock:
            return [
                copy.deepcopy(job)
                for job in self._state.jobs.values()
            ]

    def settled_size(self, job_id, fallback=None):
        """Size of the final artifact, or the expected size while pending."""
        with self._lock:
            job = self._state.jobs[job_id]
            if job.settled_bytes is not None:
                return job.settled_bytes
            if job.expected_size is not None:
                return job.expected_size
        return fallback

    def provisional_parts(self, job_id):
        with self._lock:
            self._materialize_pending(job_id)
            job = copy.deepcopy(self._state.jobs[job_id])
            artifacts = [
                copy.deepcopy(self._state.artifacts[aid])
                for aid in job.part_ids
                if aid in self._state.artifacts
            ]
        artifacts.extend(self._materialize_parts(job))
        return artifacts

    @staticmethod
    def _materialize_parts(job):
        return [
            ArtifactReceipt(
                artifact_id=f'part-{job.job_id}-{fact.part_number}',
                job_id=job.job_id,
                target=job.target,
                byte_count=fact.byte_count,
                etag=fact.etag,
                checksum=fact.checksum,
                final=False,
                signed=False,
                part_number=fact.part_number,
                at=fact.at,
            )
            for fact in job.part_facts
        ]

    def evidence(self, job_id):
        """Request and artifact evidence attached to one job."""
        with self._lock:
            self._materialize_pending(job_id)
            job = copy.deepcopy(self._state.jobs[job_id])
            requests = [
                copy.deepcopy(self._state.requests[rid])
                for rid in job.request_ids
                if rid in self._state.requests
            ]
            artifacts = [
                copy.deepcopy(self._state.artifacts[aid])
                for aid in job.artifact_ids
                if aid in self._state.artifacts
            ]
        artifacts.extend(self._materialize_parts(job))
        return RequestEvidence(job, requests, artifacts)

    def totals(self):
        """The two recomputable measures for jobs seen so far."""
        with self._lock:
            wire = sum(
                job.wire_bytes for job in self._state.jobs.values()
            )
            settled = sum(
                job.settled_bytes or 0
                for job in self._state.jobs.values()
                if job.settled_bytes is not None
            )
        return {WIRE_BYTES: wire, SETTLED_BYTES: settled}

    def wire_bytes(self):
        return self.totals()[WIRE_BYTES]

    def cumulative_bytes(self):
        return self.totals()[WIRE_BYTES]

    def settled_bytes(self):
        return self.totals()[SETTLED_BYTES]

    def snapshot(self):
        """A body-free point-in-time view."""
        with self._lock:
            for job_id in self._pending_parts:
                self._materialize_pending(job_id)
            return LedgerSnapshot(
                [copy.deepcopy(job) for job in self._state.jobs.values()],
                [
                    copy.deepcopy(item)
                    for item in self._state.requests.values()
                ],
                [
                    copy.deepcopy(item)
                    for item in self._state.artifacts.values()
                ],
            )

    def recompute(self):
        """Replay journal facts, ignoring live counters."""
        with self._lock:
            for job_id in self._pending_parts:
                self._materialize_pending(job_id)
        return CompositeReport.reopen(self._journal.records())

    def daily_report(self, day=None):
        return DailyReport.from_recompute(self.recompute(), day)

    def verify(self):
        """True when recomputed totals equal the live counters."""
        return self.recompute().totals() == self.totals()


class RequestEvidence:
    """Read-only per-job evidence for request and artifact proofs."""

    def __init__(self, job, requests, artifacts):
        self.job = job
        self.requests = list(requests)
        self.artifacts = list(artifacts)

    @property
    def sent_bytes(self):
        return sum(
            receipt.byte_count
            for receipt in self.requests
            if receipt.direction == SEND
        )

    @property
    def received_bytes(self):
        return sum(
            receipt.byte_count
            for receipt in self.requests
            if receipt.direction == RECEIVE
        )

    @property
    def wire_bytes(self):
        return self.job.wire_bytes

    @property
    def cumulative_bytes(self):
        return self.job.wire_bytes

    @property
    def settled_bytes(self):
        return self.job.settled_bytes

    @property
    def zero_byte_success(self):
        return (
            self.job.status in (SUCCESS, AMENDED)
            and self.job.settled_bytes == 0
        )

    @property
    def failure_without_evidence(self):
        return (
            self.job.status != SUCCESS
            and self.job.settled_bytes is None
            and not any(a.has_evidence for a in self.artifacts)
        )

    @property
    def backfilled(self):
        return bool(self.job.amendments)

    def final_artifact(self):
        for artifact in self.artifacts:
            if artifact.artifact_id == self.job.final_artifact_id:
                return artifact
        return None

    def selected_parts(self):
        final = self.final_artifact()
        if final is None:
            return []
        return final.selected()

    def request_proofs(self):
        return [receipt.to_dict() for receipt in self.requests]

    def to_dict(self):
        final = self.final_artifact()
        return {
            'job': self.job.to_dict(),
            'requests': self.request_proofs(),
            'artifacts': [artifact.to_dict() for artifact in self.artifacts],
            'final_artifact': final.to_dict() if final else None,
            'zero_byte_success': self.zero_byte_success,
            'failure_without_evidence': self.failure_without_evidence,
            'backfilled': self.backfilled,
        }


class LedgerSnapshot:
    """A point-in-time view with no request body payload retained."""

    def __init__(self, jobs, requests, artifacts):
        self.jobs = jobs
        self.requests = requests
        self.artifacts = artifacts

    def totals(self):
        return {
            WIRE_BYTES: sum(job.wire_bytes for job in self.jobs),
            SETTLED_BYTES: sum(
                job.settled_bytes or 0
                for job in self.jobs
                if job.settled_bytes is not None
            ),
        }

    def evidence(self, job_id):
        job = next(job for job in self.jobs if job.job_id == job_id)
        return RequestEvidence(
            job,
            [
                receipt
                for receipt in self.requests
                if receipt.receipt_id in job.request_ids
            ],
            [
                artifact
                for artifact in self.artifacts
                if artifact.artifact_id in job.artifact_ids
            ],
        )

    def to_dict(self):
        return {
            'jobs': [job.to_dict() for job in self.jobs],
            'requests': [receipt.to_dict() for receipt in self.requests],
            'artifacts': [
                artifact.to_dict() for artifact in self.artifacts
            ],
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True)


class CompositeReport:
    """Replay result over journal facts."""

    def __init__(self, state):
        self._state = state

    @classmethod
    def reopen(cls, records):
        return cls(_replay(records))

    def jobs(self):
        return [copy.deepcopy(job) for job in self._state.jobs.values()]

    def get_job(self, job_id):
        return copy.deepcopy(self._state.jobs[job_id])

    def totals(self):
        return {
            WIRE_BYTES: sum(
                job.wire_bytes for job in self._state.jobs.values()
            ),
            SETTLED_BYTES: sum(
                job.settled_bytes or 0
                for job in self._state.jobs.values()
                if job.settled_bytes is not None
            ),
        }

    def wire_bytes(self):
        return self.totals()[WIRE_BYTES]

    def settled_bytes(self):
        return self.totals()[SETTLED_BYTES]

    def evidence(self, job_id):
        job = self.get_job(job_id)
        return RequestEvidence(
            job,
            [
                copy.deepcopy(self._state.requests[rid])
                for rid in job.request_ids
                if rid in self._state.requests
            ],
            [
                copy.deepcopy(self._state.artifacts[aid])
                for aid in job.artifact_ids
                if aid in self._state.artifacts
            ],
        )

    def daily_report(self, day=None):
        return DailyReport.from_recompute(self, day)


class DailyReport:
    """A reopenable report whose every line is provable from the journal."""

    def __init__(self, day, jobs, totals, evidence_factory):
        self.day = day
        self.jobs = jobs
        self.totals = totals
        self._evidence_factory = evidence_factory

    @classmethod
    def from_recompute(cls, recompute, day=None):
        return cls(
            day,
            recompute.jobs(),
            recompute.totals(),
            recompute.evidence,
        )

    @classmethod
    def reopen(cls, journal_path, day=None):
        records = _Journal.read(journal_path)
        return cls.from_recompute(CompositeReport.reopen(records), day)

    def entries(self):
        result = []
        for job in self.jobs:
            evidence = self._evidence_factory(job.job_id)
            final_artifact = evidence.final_artifact()
            result.append({
                'job_id': job.job_id,
                'operation': job.operation,
                'target': job.target,
                'status': job.status,
                'wire_bytes': job.wire_bytes,
                'settled_bytes': job.settled_bytes,
                'zero_byte_success': evidence.zero_byte_success,
                'failure_without_evidence': (
                    evidence.failure_without_evidence
                ),
                'backfilled': evidence.backfilled,
                'final_artifact': (
                    final_artifact.to_dict() if final_artifact else None
                ),
                'requests': evidence.request_proofs(),
                'amendments': [dict(item) for item in job.amendments],
            })
        return result

    def to_dict(self):
        return {
            'day': self.day,
            'totals': dict(self.totals),
            'entries': self.entries(),
        }

    def to_json(self):
        return json.dumps(self.to_dict(), sort_keys=True)


def _replay(records):
    state = _State()
    for record in records:
        event = record.get('event')
        if event == JOB_EVENT:
            existing = state.jobs.get(record['job_id'])
            if existing is not None and 'update' in record:
                _apply_update(existing, record['update'])
                continue
            state.jobs[record['job_id']] = JobRecord(
                job_id=record['job_id'],
                operation=record.get('operation'),
                target=record.get('target'),
                bucket=record.get('bucket'),
                key=record.get('key'),
                version_id=record.get('version_id'),
                expected_size=record.get('expected_size'),
                started_at=record.get('at', 0.0),
            )
        elif event == REQUEST_EVENT:
            receipt = RequestReceipt(
                receipt_id=record['receipt_id'],
                job_id=record.get('job_id'),
                operation=record.get('operation'),
                direction=record.get('direction', SEND),
                body_present=record.get('body_present', True),
                byte_count=int(record.get('bytes') or 0),
                digest=record.get('digest'),
                status=record.get('status', SUCCESS),
                attempt=record.get('attempt', 0),
                part_number=record.get('part_number'),
                target=record.get('target'),
                sequence=record.get('sequence', 0),
                at=record.get('at', 0.0),
                meta=dict(record.get('meta') or {}),
            )
            state.requests[receipt.receipt_id] = receipt
            job = state.jobs.get(receipt.job_id)
            if job is not None:
                job.request_ids.append(receipt.receipt_id)
                job.wire_bytes += receipt.byte_count
        elif event == ARTIFACT_EVENT:
            artifact = ArtifactReceipt(
                artifact_id=record['artifact_id'],
                job_id=record.get('job_id'),
                target=record.get('target'),
                byte_count=record.get('bytes'),
                etag=record.get('etag'),
                version_id=record.get('version_id'),
                checksum=record.get('checksum'),
                digest=record.get('digest'),
                selected_parts=list(record.get('selected_parts') or []),
                final=record.get('final', True),
                signed=record.get('signed', True),
                part_number=record.get('part_number'),
                status=record.get('status', SUCCESS),
                amended=bool(record.get('meta', {}).get('amended')),
                sequence=record.get('sequence', 0),
                at=record.get('at', 0.0),
                meta=dict(record.get('meta') or {}),
            )
            job = state.jobs.get(artifact.job_id)
            if artifact.part_number is not None:
                state.artifacts[artifact.artifact_id] = artifact
                if job is not None:
                    job.artifact_ids.append(artifact.artifact_id)
                    job.part_ids.append(artifact.artifact_id)
                    job.part_facts.append(
                        PartFact(
                            artifact.part_number,
                            artifact.byte_count,
                            artifact.etag,
                            artifact.checksum,
                            artifact.at,
                        )
                    )
                continue
            state.artifacts[artifact.artifact_id] = artifact
            if job is not None:
                job.artifact_ids.append(artifact.artifact_id)
                if artifact.final and artifact.byte_count is not None:
                    job.final_artifact_id = artifact.artifact_id
                    job.settled_bytes = artifact.byte_count
        elif event in (FINAL_EVENT, FAILURE_EVENT):
            job = state.jobs.get(record.get('job_id'))
            if job is not None:
                job.status = record.get('status', job.status)
                job.finished_at = record.get('at')
                job.error = record.get('error')
                if job.status == SUCCESS:
                    final = state.artifacts.get(job.final_artifact_id)
                    job.settled_bytes = (
                        final.byte_count if final is not None else None
                    )
                else:
                    job.settled_bytes = None
        elif event == AMEND_EVENT:
            job = state.jobs.get(record.get('job_id'))
            if job is None:
                continue
            artifact = state.artifacts.get(record.get('artifact_id'))
            job.amendments.append({
                'artifact_id': record.get('artifact_id'),
                'previous_status': record.get('previous_status'),
                'at': record.get('at'),
            })
            job.status = AMENDED
            if artifact is not None:
                if artifact.artifact_id not in job.artifact_ids:
                    job.artifact_ids.append(artifact.artifact_id)
                job.final_artifact_id = artifact.artifact_id
                job.settled_bytes = artifact.byte_count
            else:
                job.settled_bytes = record.get('bytes')
    return state


def _apply_update(job, update):
    for name, value in update.items():
        if name == 'expected_size':
            job.expected_size = value
        elif name == 'target':
            job.target = value
        elif name == 'version_id':
            job.version_id = value
        else:
            job.meta[name] = value


class DigestingReader:
    """Witness a readable request body as it is actually consumed.

    One witness covers one request attempt.  When botocore rewinds the body
    for a retry, the previous attempt is closed out and the body is read
    again under a new attempt, so the wire measure sees the reread while the
    settlement measure remains tied to the artifact size.  Reads made while
    callbacks are disabled, for example while a signature is computed, are
    not wire sends and are not counted.
    """

    def __init__(self, fileobj, ledger, job_id=None, **receipt_kwargs):
        self._fileobj = fileobj
        self._ledger = ledger
        self._job_id = job_id
        self._receipt_kwargs = dict(receipt_kwargs)
        self._attempt = int(self._receipt_kwargs.pop('attempt', 0))
        self._digester = _Digester()
        self._started = False
        self._finished = False
        self._receipts = []
        self._lock = threading.Lock()
        for name in (
            'flush', 'fileno', 'readable', 'seekable',
        ):
            if hasattr(fileobj, name):
                setattr(self, name, getattr(fileobj, name))
        if hasattr(fileobj, 'name'):
            self.name = fileobj.name

    def _should_witness(self):
        try:
            return bool(getattr(self._fileobj, '_callbacks_enabled'))
        except AttributeError:
            return True

    def read(self, amount=None):
        if amount is None:
            data = self._fileobj.read()
        else:
            data = self._fileobj.read(amount)
        if data and self._should_witness():
            self._started = True
            self._digester.update(data)
        return data

    def readinto(self, buffer):
        if hasattr(self._fileobj, 'readinto'):
            count = self._fileobj.readinto(buffer)
            if count and self._should_witness():
                self._started = True
                self._digester.update(memoryview(buffer)[:count])
            return count
        data = self.read(len(buffer))
        count = len(data)
        buffer[:count] = data
        return count

    def seek(self, where, whence=0):
        result = self._fileobj.seek(where, whence)
        if where == 0 and whence == 0 and self._digester.count > 0:
            self._flush_attempt()
        return result

    def tell(self):
        return self._fileobj.tell()

    def __len__(self):
        return len(self._fileobj)

    def __iter__(self):
        return iter(self._fileobj)

    def close(self):
        if hasattr(self._fileobj, 'close'):
            self._fileobj.close()

    def __enter__(self):
        if hasattr(self._fileobj, '__enter__'):
            self._fileobj.__enter__()
        return self

    def __exit__(self, *args, **kwargs):
        if hasattr(self._fileobj, '__exit__'):
            return self._fileobj.__exit__(*args, **kwargs)
        self.close()
        return False

    def signal_transferring(self):
        if hasattr(self._fileobj, 'signal_transferring'):
            self._fileobj.signal_transferring()

    def signal_not_transferring(self):
        if hasattr(self._fileobj, 'signal_not_transferring'):
            self._fileobj.signal_not_transferring()

    def _flush_attempt(self):
        self._emit(
            self._digester.count, self._digester.hexdigest(), self._attempt,
            status=FAILED,
            failure='retry-rewind',
        )
        self._digester = _Digester()
        self._started = False
        self._attempt += 1

    def _emit(self, count, digest, attempt, **extra):
        kwargs = dict(self._receipt_kwargs)
        kwargs.update({
            'byte_count': count,
            'digest': digest,
            'body_present': self._started or count > 0,
            'attempt': attempt,
            'status': SUCCESS,
        })
        kwargs.update(extra)
        receipt = self._ledger.record_request(
            job_id=self._job_id, **kwargs
        )
        self._receipts.append(receipt)
        return receipt

    def finish(self, status=SUCCESS, **meta):
        with self._lock:
            if self._finished:
                return self._receipts[-1] if self._receipts else None
            self._finished = True
        kwargs = dict(meta)
        if status != SUCCESS:
            kwargs['status'] = status
        return self._emit(
            self._digester.count, self._digester.hexdigest(), self._attempt,
            **kwargs,
        )

    @property
    def receipts(self):
        return list(self._receipts)

    @property
    def witnessed_bytes(self):
        return self._digester.count

    @property
    def digest(self):
        return self._digester.hexdigest()


class ReceiveWitness:
    """Accumulate response payload bytes for a single GET attempt."""

    def __init__(self, ledger, job_id, operation='GetObject', start_index=0):
        self._ledger = ledger
        self._job_id = job_id
        self._operation = operation
        self._start_index = start_index
        self._digester = _Digester()
        self._finished = False

    @property
    def byte_count(self):
        return self._digester.count

    def update(self, data):
        if data:
            self._digester.update(data)

    def finish(self):
        if self._finished:
            return None
        self._finished = True
        if self._ledger is None or self._job_id is None:
            return None
        return self._ledger.record_request(
            job_id=self._job_id,
            operation=self._operation,
            direction=RECEIVE,
            byte_count=self._digester.count,
            digest=self._digester.hexdigest(),
            body_present=self._digester.count > 0,
            start_index=self._start_index,
        )


def daily_report(journal_path=None, day=None):
    """Open a report directly from a journal file, or from nothing if empty."""
    if journal_path:
        return DailyReport.reopen(journal_path, day)
    return TransferLedger().daily_report(day)


def replay(journal_path):
    """Recompute measures from a journal without constructing a live ledger."""
    return DailyReport.reopen(journal_path)


# Public aliases kept for readability at call sites.
AccountingLedger = TransferLedger
TransferAccounting = TransferLedger

