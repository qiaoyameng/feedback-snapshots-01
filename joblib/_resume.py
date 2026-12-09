"""Persistent task inventory and result ledger for resumable Parallel runs.

This module separates three facts that a plain generator conflates:

* the **inventory** of expected shards (including duplicates),
* the **physical records** that were actually computed and persisted,
* the **confirmation stage** reached by each distinct fact.

A worker exit can therefore lose an in-flight batch without losing confirmed
results, and a process restart can resume from the exact missing ranges rather
than from the beginning of the batch.
"""

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections import Counter

from .backports import concurrency_safe_rename
from .disk import mkdirp, rm_subdirs
from .hashing import hash as _hash
from .numpy_pickle import dump, load

PENDING = "pending"
DISPATCHED = "dispatched"
COMPUTED = "computed"
CONFIRMED = "confirmed"
FAILED = "failed"
UNCONFIRMED = "unconfirmed"
CONFLICT = "conflict"

APPROVED_STATES = frozenset({CONFIRMED, COMPUTED, CONFLICT})
UNFINISHED_STATES = frozenset(
    {PENDING, DISPATCHED, COMPUTED, FAILED, UNCONFIRMED, CONFLICT}
)


class ResumeError(RuntimeError):
    """Base class for recoverable execution failures."""


class IncompleteResultsError(ResumeError):
    """Raised when publication is attempted before every shard is confirmed.

    Publishing is all-or-nothing: the previous complete artefact is left
    untouched when the ledger is incomplete.
    """

    def __init__(self, path, report):
        self.path = os.fspath(path)
        self.report = report
        missing = {
            state: report["statuses"].get(state, 0)
            for state in sorted(UNFINISHED_STATES)
            if report["statuses"].get(state, 0)
        }
        super().__init__(
            "Cannot publish incomplete results to "
            f"{self.path!r}: {missing or report['statuses']}"
        )


class ResumeTaskError(ResumeError):
    """All recoverable work was delivered, but some tasks definitely failed."""

    def __init__(self, failures, report=None):
        self.failures = list(failures)
        self.report = report
        first = self.failures[0] if self.failures else None
        message = (
            f"{len(self.failures)} task(s) failed. Successful shards remain in "
            "the resume ledger and are not recomputed on the next run."
        )
        if first is not None:
            message += f" First failure: {first!r}"
        super().__init__(message)


class ResumeWorkerExitError(ResumeError):
    """A worker disappeared before an in-flight result could be confirmed."""

    def __init__(self, cause, report=None):
        self.cause = cause
        self.report = report
        message = (
            "A worker exited before its result could be confirmed. Confirmed "
            "shards were kept; only the unconfirmed ranges will be scheduled "
            f"on the next run. Cause: {cause!r}"
        )
        if isinstance(cause, BaseException):
            super().__init__(message)
            self.__cause__ = cause
        else:
            super().__init__(message)


class ResumeConflictError(ResumeError):
    """One or more approved facts conflict with a recomputed value."""

    def __init__(self, conflicts, report=None):
        self.conflicts = list(conflicts)
        self.report = report
        groups = sorted({c["group_key"] for c in self.conflicts})
        super().__init__(
            "Conflicting results were recorded for "
            f"{len(self.conflicts)} fact(s) in group(s) {groups}. The approved "
            "values remain readable; resolve with ResumeLedger.resolve_conflict()."
        )


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _value_hash(value):
    """Return a stable value identity, or None when the value cannot be hashed."""
    try:
        return _hash(value)
    except Exception:
        return None


def _atomic_dump(value, filename):
    filename = os.fspath(filename)
    tmp = f"{filename}.{uuid.uuid4().hex}.tmp"
    try:
        dump(value, tmp)
        concurrency_safe_rename(tmp, filename)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return filename


def _atomic_json(payload, filename):
    filename = os.fspath(filename)
    tmp = f"{filename}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, sort_keys=True, indent=2)
            f.write("\n")
        concurrency_safe_rename(tmp, filename)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return filename


def task_fingerprint(task):
    """Return a stable identity for a ``(func, args, kwargs)`` task."""
    try:
        func, args, kwargs = task
    except (TypeError, ValueError) as e:
        raise TypeError(
            "A resumable task must be a (func, args, kwargs) tuple produced "
            f"by joblib.delayed, got {task!r}"
        ) from e
    return _hash((func, args, kwargs))


def _task_description(task):
    func = task[0]
    return (getattr(func, "__name__", None) or repr(func))[:200]


class ResumeLedger:
    """Durable task inventory with per-fact physical records and stages.

    The ledger consists of a SQLite inventory plus one atomically written
    joblib file per distinct task.  Reopening it after a crash:

    * adopts complete result files whose database update was interrupted,
    * keeps confirmed values (including a legitimate zero) readable,
    * marks in-flight work ``unconfirmed`` so only missing ranges rerun,
    * collapses duplicate facts while retaining their occurrence count,
    * records conflicting recomputations without discarding the approved value.
    """

    SCHEMA = "resume-ledger-v1"

    def __init__(self, location, verbose=0):
        self.location = os.fspath(location)
        self.verbose = verbose
        mkdirp(self.location)
        self.results_dir = os.path.join(self.location, "results")
        self.conflicts_dir = os.path.join(self.location, "conflicts")
        mkdirp(self.results_dir)
        mkdirp(self.conflicts_dir)
        self._lock = threading.RLock()
        self._db_path = os.path.join(self.location, "ledger.sqlite3")
        self._conn = sqlite3.connect(
            self._db_path,
            timeout=30,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._initialize()
        self._recover_orphans()

    def _initialize(self):
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    fingerprint TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    first_ordinal INTEGER NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    group_key TEXT NOT NULL DEFAULT 'all',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_path TEXT,
                    result_value_hash TEXT,
                    result_file_sha256 TEXT,
                    result_size INTEGER,
                    confirmation TEXT,
                    error TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conflicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    group_key TEXT NOT NULL DEFAULT 'all',
                    approved_value_hash TEXT,
                    candidate_value_hash TEXT,
                    approved_path TEXT,
                    candidate_path TEXT,
                    detected_at REAL NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS conflicts_fingerprint
                    ON conflicts (fingerprint, resolved);
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                ("schema", self.SCHEMA),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                ("created_at", str(time.time())),
            )

    def _recover_orphans(self):
        """Adopt complete result files left by an interrupted database update."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT fingerprint, status FROM tasks WHERE status IN (?, ?)",
                (DISPATCHED, UNCONFIRMED),
            ).fetchall()
            for row in rows:
                path = self._result_path(row["fingerprint"])
                if not os.path.exists(path):
                    continue
                try:
                    load(path)
                except Exception:
                    continue
                self._conn.execute(
                    "UPDATE tasks SET status = ?, result_path = ?, "
                    "result_file_sha256 = ?, result_size = ?, updated_at = ? "
                    "WHERE fingerprint = ? AND status IN (?, ?)",
                    (
                        COMPUTED,
                        path,
                        _file_sha256(path),
                        os.path.getsize(path),
                        time.time(),
                        row["fingerprint"],
                        DISPATCHED,
                        UNCONFIRMED,
                    ),
                )

    def close(self):
        with self._lock:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def __repr__(self):
        try:
            expected = self.report()["expected_shards"]
        except Exception:
            expected = "?"
        return (
            f"{self.__class__.__name__}(location={self.location!r}, "
            f"expected_shards={expected})"
        )

    def _result_path(self, fingerprint):
        return os.path.join(self.results_dir, f"{fingerprint}.joblib")

    @staticmethod
    def _group_value(group, task, ordinal):
        if group is None:
            return "all"
        if callable(group):
            # Accept either the classic delayed tuple or a per-shard ordinal.
            try:
                return str(group(*task))
            except TypeError:
                return str(group(ordinal))
        return str(group)

    def add_task(self, fingerprint, task, ordinal, group=None):
        """Register an expected task; return its existing stage or ``pending``."""
        group_key = self._group_value(group, task, ordinal)
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM tasks WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
            if row is not None:
                old_group = self._conn.execute(
                    "SELECT group_key, occurrences FROM tasks WHERE fingerprint = ?",
                    (fingerprint,),
                ).fetchone()
                groups = {g for g in (old_group["group_key"] or "").split(";") if g}
                groups.add(group_key)
                self._conn.execute(
                    "UPDATE tasks SET occurrences = max(occurrences, 1), "
                    "group_key = ?, updated_at = ? WHERE fingerprint = ?",
                    (";".join(sorted(groups)), time.time(), fingerprint),
                )
                return row["status"]
            self._conn.execute(
                "INSERT INTO tasks "
                "(fingerprint, description, first_ordinal, occurrences, status, "
                "group_key, updated_at) VALUES (?, ?, ?, 1, ?, ?, ?)",
                (
                    fingerprint,
                    _task_description(task),
                    ordinal,
                    PENDING,
                    group_key,
                    time.time(),
                ),
            )
            return PENDING

    # A short alias that reads naturally when the inventory is written directly.
    register = add_task

    def _prune_expected(self, fingerprints):
        """Remove old facts that are not part of the current expected inventory."""
        fingerprints = set(fingerprints)
        with self._lock:
            rows = self._conn.execute("SELECT fingerprint FROM tasks").fetchall()
            stale = [
                row["fingerprint"]
                for row in rows
                if row["fingerprint"] not in fingerprints
            ]
            for fingerprint in stale:
                self._conn.execute(
                    "DELETE FROM tasks WHERE fingerprint = ?", (fingerprint,)
                )
                path = self._result_path(fingerprint)
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def prepare(self, iterable, group=None, retry_failed=True):
        """Scan the expected task iterable into durable inventory.

        Returns ``(tasks_to_dispatch, preloaded_values, fingerprint_by_id)``.
        Identical facts are collapsed: their occurrence count grows, but they
        are computed at most once.  Confirmed values, and complete values left
        at the ``computed`` stage by a previous run, are preloaded without
        being dispatched again.
        """
        dispatch = []
        preloaded = []
        fingerprint_by_id = {}
        expected = []
        seen = set()

        run_counts = Counter()
        for ordinal, task in enumerate(iterable):
            fingerprint = task_fingerprint(task)
            expected.append(fingerprint)
            run_counts[fingerprint] += 1
            status = self.add_task(fingerprint, task, ordinal, group=group)
            fingerprint_by_id[id(task)] = fingerprint
            if fingerprint in seen:
                continue
            seen.add(fingerprint)

            if status == CONFIRMED:
                preloaded.append(self.load(fingerprint))
                continue

            if status == CONFLICT:
                # The approved value stays readable while the conflict is
                # unresolved; the candidate is available from conflicts().
                preloaded.append(self.load(fingerprint))
                continue

            if status in (COMPUTED, DISPATCHED, UNCONFIRMED):
                try:
                    value = self.load(fingerprint)
                except Exception:
                    self.mark_pending(fingerprint)
                else:
                    self.confirm(fingerprint, recovered=True)
                    preloaded.append(value)
                    continue

            if status == FAILED and not retry_failed:
                # Keep the failure visible in the report without rescheduling
                # the shard when the caller opted out of retrying.
                continue

            dispatch.append(task)

        with self._lock:
            for fingerprint, count in run_counts.items():
                self._conn.execute(
                    "UPDATE tasks SET occurrences = ? WHERE fingerprint = ?",
                    (count, fingerprint),
                )
        self._prune_expected(expected)
        return dispatch, preloaded, fingerprint_by_id

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------
    def _row(self, fingerprint):
        return self._conn.execute(
            "SELECT * FROM tasks WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()

    def mark_pending(self, fingerprint):
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? "
                "WHERE fingerprint = ? AND status NOT IN (?, ?, ?)",
                (
                    PENDING,
                    time.time(),
                    fingerprint,
                    CONFIRMED,
                    COMPUTED,
                    CONFLICT,
                ),
            )

    def mark_dispatched(self, fingerprint):
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = ?, attempts = attempts + 1, "
                "error = NULL, updated_at = ? "
                "WHERE fingerprint = ? AND status NOT IN (?, ?, ?)",
                (
                    DISPATCHED,
                    time.time(),
                    fingerprint,
                    CONFIRMED,
                    COMPUTED,
                    CONFLICT,
                ),
            )

    def record_result(self, fingerprint, value):
        """Atomically persist a value and return the resulting stage."""
        with self._lock:
            row = self._row(fingerprint)
            if row is None:
                raise KeyError(f"Unknown task fingerprint {fingerprint!r}")

            value_hash = _value_hash(value)
            approved_path = row["result_path"] or self._result_path(fingerprint)
            if row["status"] in APPROVED_STATES and os.path.exists(approved_path):
                if value_hash is not None and value_hash == row["result_value_hash"]:
                    return row["status"]

                candidate_path = os.path.join(
                    self.conflicts_dir, f"{fingerprint}.{uuid.uuid4().hex}.joblib"
                )
                _atomic_dump(value, candidate_path)
                candidate_hash = value_hash or _file_sha256(candidate_path)
                self._conn.execute(
                    "INSERT INTO conflicts "
                    "(fingerprint, group_key, approved_value_hash, "
                    "candidate_value_hash, approved_path, candidate_path, "
                    "detected_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        fingerprint,
                        row["group_key"],
                        row["result_value_hash"],
                        candidate_hash,
                        approved_path,
                        candidate_path,
                        time.time(),
                    ),
                )
                self._conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE fingerprint = ?",
                    (CONFLICT, time.time(), fingerprint),
                )
                return CONFLICT

            path = _atomic_dump(value, self._result_path(fingerprint))
            digest = _file_sha256(path)
            value_hash = value_hash or digest
            self._conn.execute(
                "UPDATE tasks SET status = ?, result_path = ?, "
                "result_value_hash = ?, result_file_sha256 = ?, result_size = ?, "
                "confirmation = NULL, error = NULL, updated_at = ? "
                "WHERE fingerprint = ?",
                (
                    COMPUTED,
                    path,
                    value_hash,
                    digest,
                    os.path.getsize(path),
                    time.time(),
                    fingerprint,
                ),
            )
            return COMPUTED

    def record_failure(self, fingerprint, error, kind="task"):
        """Record a definite task failure or an unconfirmable worker exit."""
        status = UNCONFIRMED if kind == "worker" else FAILED
        message = repr(error)
        if len(message) > 4000:
            message = message[:4000] + "..."
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ? "
                "WHERE fingerprint = ? AND status NOT IN (?, ?, ?)",
                (
                    status,
                    message,
                    time.time(),
                    fingerprint,
                    CONFIRMED,
                    COMPUTED,
                    CONFLICT,
                ),
            )

    def confirm(self, fingerprint, recovered=False):
        """Move a computed result to confirmed; return ``True`` when changed."""
        with self._lock:
            row = self._row(fingerprint)
            if row is None or row["status"] != COMPUTED:
                return False
            self._conn.execute(
                "UPDATE tasks SET status = ?, confirmation = ?, updated_at = ? "
                "WHERE fingerprint = ?",
                (
                    CONFIRMED,
                    "recovered" if recovered else "handed-over",
                    time.time(),
                    fingerprint,
                ),
            )
            return True

    def load(self, fingerprint):
        """Load the approved or computed value for a distinct task."""
        with self._lock:
            row = self._row(fingerprint)
            if row is None:
                raise KeyError(f"Unknown task fingerprint {fingerprint!r}")
            path = row["result_path"] or self._result_path(fingerprint)
            if not os.path.exists(path):
                raise KeyError(f"No persisted result for task {fingerprint!r}")
        return load(path)

    # ------------------------------------------------------------------
    # Reconciliation queries
    # ------------------------------------------------------------------
    def status_counts(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def status(self, fingerprint):
        """Return the recorded stage for one fact, or ``None`` if unknown."""
        with self._lock:
            row = self._row(fingerprint)
            return None if row is None else row["status"]

    def result_path(self, fingerprint):
        """Return the persisted file for an approved/computed fact."""
        with self._lock:
            row = self._row(fingerprint)
            if row is None:
                raise KeyError(f"Unknown task fingerprint {fingerprint!r}")
            return row["result_path"] or self._result_path(fingerprint)

    def pending_fingerprints(self):
        """Facts that still need work (not confirmed and not conflicting)."""
        return [
            row["fingerprint"]
            for row in self.inventory()
            if row["status"] in (PENDING, DISPATCHED, COMPUTED, FAILED, UNCONFIRMED)
        ]

    def inventory(self):
        """Return the expected shards and their recorded stages."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT fingerprint, description, first_ordinal, occurrences, "
                "group_key, status, attempts, result_path, result_file_sha256, "
                "confirmation, error FROM tasks ORDER BY first_ordinal"
            ).fetchall()
        return [dict(row) for row in rows]

    def report(self):
        """Return a JSON-serialisable reconciliation report."""
        rows = self.inventory()
        with self._lock:
            conflict_rows = self._conn.execute(
                "SELECT fingerprint, group_key, approved_value_hash, "
                "candidate_value_hash, approved_path, candidate_path, detected_at "
                "FROM conflicts WHERE resolved = 0 ORDER BY id"
            ).fetchall()

        statuses = Counter()
        groups = {}
        physical_records = 0
        raw_occurrences = sum(int(row["occurrences"]) for row in rows)
        recovered = 0
        for row in rows:
            status = row["status"]
            statuses[status] += 1
            if row["status"] in APPROVED_STATES and row["result_path"]:
                physical_records += 1
            if row["confirmation"] == "recovered":
                recovered += 1
            keys = [g for g in (row["group_key"] or "all").split(";") if g]
            for key in keys:
                group = groups.setdefault(
                    key,
                    {
                        "expected": 0,
                        "statuses": Counter(),
                        "conflicts": 0,
                        "complete": True,
                    },
                )
                group["expected"] += 1
                group["statuses"][status] += 1
                if status != CONFIRMED:
                    group["complete"] = False

        conflicts = [dict(row) for row in conflict_rows]
        for conflict in conflicts:
            keys = [g for g in (conflict["group_key"] or "all").split(";") if g]
            for key in keys:
                group = groups.setdefault(
                    key,
                    {
                        "expected": 0,
                        "statuses": Counter(),
                        "conflicts": 0,
                        "complete": True,
                    },
                )
                group["conflicts"] += 1
                group["complete"] = False

        complete = (
            bool(rows) and statuses.get(CONFIRMED, 0) == len(rows) and not conflicts
        )
        # A failure explicitly exempted from retry still blocks publication of
        # a newly derived artefact, but its group is the only affected scope.
        return {
            "expected_shards": len(rows),
            "raw_occurrences": raw_occurrences,
            "physical_records": physical_records,
            "statuses": dict(statuses),
            "groups": {
                key: {
                    "expected": group["expected"],
                    "statuses": dict(group["statuses"]),
                    "conflicts": group["conflicts"],
                    "complete": group["complete"],
                }
                for key, group in groups.items()
            },
            "conflicts": conflicts,
            "recovered": recovered,
            "complete": complete,
        }

    def conflicts(self, group=None):
        """Unresolved duplicate-result conflicts, optionally for one subtotal."""
        conflicts = self.report()["conflicts"]
        if group is not None:
            group = str(group)
            conflicts = [
                c
                for c in conflicts
                if group in {g for g in (c["group_key"] or "all").split(";") if g}
            ]
        return conflicts

    def resolve_conflict(self, fingerprint, use="candidate", candidate_hash=None):
        """Resolve one conflict by approving the candidate or the original."""
        if use not in ("candidate", "approved"):
            raise ValueError("use must be 'candidate' or 'approved'")
        with self._lock:
            query = (
                "SELECT * FROM conflicts WHERE fingerprint = ? AND resolved = 0 "
                "ORDER BY id DESC"
            )
            params = [fingerprint]
            if candidate_hash is not None:
                query = (
                    "SELECT * FROM conflicts WHERE fingerprint = ? AND resolved = 0 "
                    "AND candidate_value_hash = ? ORDER BY id DESC"
                )
                params.append(candidate_hash)
            row = self._conn.execute(query, params).fetchone()
            if row is None:
                raise KeyError(f"No unresolved conflict for {fingerprint!r}")

            if use == "candidate":
                path = self._result_path(fingerprint)
                concurrency_safe_rename(row["candidate_path"], path)
                digest = _file_sha256(path)
                self._conn.execute(
                    "UPDATE tasks SET status = ?, result_path = ?, "
                    "result_value_hash = ?, result_file_sha256 = ?, result_size = ?, "
                    "confirmation = ?, updated_at = ? WHERE fingerprint = ?",
                    (
                        CONFIRMED,
                        path,
                        row["candidate_value_hash"],
                        digest,
                        os.path.getsize(path),
                        "conflict-resolved",
                        time.time(),
                        fingerprint,
                    ),
                )
            else:
                self._conn.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE fingerprint = ?",
                    (CONFIRMED, time.time(), fingerprint),
                )
            self._conn.execute(
                "UPDATE conflicts SET resolved = 1 WHERE id = ?", (row["id"],)
            )
            return self.load(fingerprint)

    # ------------------------------------------------------------------
    # Publication gate
    # ------------------------------------------------------------------
    def publish(self, path):
        """Publish unique approved results, only when all shards are confirmed.

        The destination and its manifest are replaced atomically.  If the
        ledger is incomplete, ``IncompleteResultsError`` is raised before the
        existing destination is touched, preserving the last complete original.
        """
        path = os.fspath(path)
        report = self.report()
        if not report["complete"]:
            raise IncompleteResultsError(path, report)

        rows = self.inventory()
        values = [self.load(row["fingerprint"]) for row in rows]
        manifest = {
            "schema": "joblib.resume.publication/v1",
            "count": len(values),
            "raw_occurrences": report["raw_occurrences"],
            "shards": [
                {
                    "fingerprint": row["fingerprint"],
                    "group": row["group_key"],
                    "occurrences": row["occurrences"],
                }
                for row in rows
            ],
            "report": report,
        }
        _atomic_dump(values, path)
        _atomic_json(manifest, f"{path}.manifest.json")
        return manifest

    def clear(self):
        """Remove all records, values and conflicts from this ledger."""
        if getattr(self, "_conn", None) is not None:
            self.close()
            self._conn = None
        rm_subdirs(self.location)


def publish_results(ledger, path):
    """Convenience wrapper for :meth:`ResumeLedger.publish`."""
    return ledger.publish(path)
