"""
Deterministic, resumable batch recomputation of signed equipment
retrofit records.

A :class:`RecomputeStore` keeps an on-disk, append-only journal of the
work that the after-sales department has confirmed for each trial
(stable trial number + the crew tickets actually consumed during that
trial).  Trial outputs are derived once, persisted and *never* change
afterwards: their value does not depend on completion order, on the
number of parallel workers, or on a batch being cancelled and reopened.
Every distinct ticket remains individually traceable, and a ticket that
has already been accounted for is never counted twice when a batch is
restarted.

The recomputation itself is embarrassingly parallel and is driven by
:class:`joblib.Parallel`, while only the trials actually touched by a
batch (plus the currently active workload) are read into memory.
"""

# License: BSD Style, 3 clauses.

import json
import os
import threading

from .disk import mkdirp
from .hashing import hash as joblib_hash
from .numpy_pickle import dump, load
from .parallel import Parallel, delayed

# On-disk layout version, so future format changes can be detected.
STORE_FORMAT_VERSION = 1

# Files and sub-directories used inside a store directory.
_JOURNAL_FILENAME = "journal.jsonl"
_META_FILENAME = "store.json"
_TRIALS_DIRNAME = "trials"
_MATERIALS_DIRNAME = "materials"


def pair_change(pair):
    """Return the signed change of an approved before/after pair.

    Parameters
    ----------
    pair: dict
        A pair approved for one equipment. ``pair["before"]`` and
        ``pair["after"]`` are the measurements taken before and after
        the retrofit; the change is ``after - before``.
    """
    return pair["after"] - pair["before"]


def average_group_change(pairs):
    """Average change of the approved pairs belonging to one crew group."""
    changes = [pair_change(pair) for pair in pairs]
    if not changes:
        raise ValueError("a group must contain at least one approved pair")
    return float(sum(changes)) / len(changes)


def trial_output(groups, tickets):
    """Compute the externally reported value of a trial.

    Every ticket consumed during the trial has equal weight, regardless
    of its crew.  The value contributed by a ticket is the average
    change of the approved pairs of that ticket's crew group.

    Parameters
    ----------
    groups: dict
        ``{group_name: [approved_pair, ...]}``.
    tickets: list of dict
        The tickets actually consumed, each holding a ``group`` name.

    Returns
    -------
    value: float
    per_ticket: list of dict
        ``{ticket_id, group, value}`` for every consumed ticket, in
        ticket order.
    """
    if not tickets:
        raise ValueError("a trial must consume at least one crew ticket")

    group_values = {}
    per_ticket = []
    for ticket in tickets:
        group = ticket["group"]
        if group not in group_values:
            if group not in groups:
                raise ValueError(
                    "ticket {!r} references unknown group {!r}".format(
                        ticket["ticket_id"], group
                    )
                )
            group_values[group] = average_group_change(groups[group])
        per_ticket.append(
            {
                "ticket_id": ticket["ticket_id"],
                "group": group,
                "value": group_values[group],
            }
        )

    value = sum(item["value"] for item in per_ticket) / len(per_ticket)
    return value, per_ticket


def _read_journal(path):
    """Read the journal, tolerating a torn trailing line."""
    entries = []
    if not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                # A crash in the middle of an append leaves a partial
                # line; the entry was never committed and is skipped.
                break
    return entries


def _append_journal(path, entry):
    """Append one journal entry durably (a single write call)."""
    line = json.dumps(entry, sort_keys=True) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _trial_dir(store_dir, trial_no):
    return os.path.join(store_dir, _TRIALS_DIRNAME, str(int(trial_no)))


def _result_path(store_dir, trial_no):
    return os.path.join(_trial_dir(store_dir, trial_no), "result.pkl")


def _evidence_path(store_dir, trial_no):
    return os.path.join(_trial_dir(store_dir, trial_no), "evidence.pkl")


def _compute_trial(groups, trial):
    """Pure computation executed by the parallel workers."""
    value, per_ticket = trial_output(groups, trial["tickets"])
    result = {
        "trial_no": int(trial["trial_no"]),
        "value": float(value),
        "per_ticket": per_ticket,
    }
    evidence = {
        "trial_no": int(trial["trial_no"]),
        "pairs": {
            group: [dict(pair) for pair in group_pairs]
            for group, group_pairs in groups.items()
        },
        "tickets": [dict(ticket) for ticket in trial["tickets"]],
        "per_ticket": per_ticket,
        "value": float(value),
        "change_hash": joblib_hash(result),
    }
    return result, evidence


class RecomputeStore:
    """Persistent store for deterministic, resumable batch recomputations.

    Parameters
    ----------
    location: str or os.PathLike
        Directory holding the store.  It is created if needed.  The same
        directory can be reopened by several processes, but only one
        batch at a time is expected to run against a given store.
    n_jobs: int, optional
        Number of parallel workers.  Changing ``n_jobs`` between runs
        never changes the issued values.
    verbose: int, optional
        Verbosity level forwarded to :class:`joblib.Parallel`.
    """

    def __init__(self, location, n_jobs=1, verbose=0):
        self.location = os.fspath(location)
        self.n_jobs = n_jobs
        self.verbose = verbose
        mkdirp(self.location)
        mkdirp(os.path.join(self.location, _TRIALS_DIRNAME))
        mkdirp(os.path.join(self.location, _MATERIALS_DIRNAME))
        self._journal_path = os.path.join(self.location, _JOURNAL_FILENAME)
        self._meta_path = os.path.join(self.location, _META_FILENAME)
        # Reentrant: reaudit() holds it while calling back into run().
        self._lock = threading.RLock()
        if not os.path.exists(self._meta_path):
            with open(self._meta_path, "w", encoding="utf-8") as handle:
                json.dump({"format_version": STORE_FORMAT_VERSION}, handle)

    def format_version(self):
        """On-disk layout version of the reopened store."""
        with open(self._meta_path, "r", encoding="utf-8") as handle:
            return json.load(handle)["format_version"]

    # ------------------------------------------------------------------
    # Journal / state introspection
    # ------------------------------------------------------------------
    def _entries(self):
        return _read_journal(self._journal_path)

    def _confirmed_trial_nos(self):
        confirmed = set()
        for entry in self._entries():
            if entry["event"] == "confirm_trial":
                confirmed.add(int(entry["trial"]["trial_no"]))
        return confirmed

    def _journal_trial(self, trial_no):
        """The ticket list recorded when a trial was first confirmed."""
        for entry in self._entries():
            if entry["event"] == "confirm_trial" and int(
                entry["trial"]["trial_no"]
            ) == int(trial_no):
                return entry["trial"]
        raise KeyError("trial {} is not confirmed".format(trial_no))

    def _material_snapshots(self):
        """Material revisions that have ever been used, oldest first."""
        snapshots = []
        for entry in self._entries():
            if entry["event"] == "material_revision":
                snapshots.append(entry)
        snapshots.sort(key=lambda entry: entry["version"])
        return snapshots

    def _load_material_version(self, version):
        path = os.path.join(
            self.location, _MATERIALS_DIRNAME, "v{}.pkl".format(version)
        )
        return load(path)

    def _materials_at(self, trial_no):
        """The material revision in force when the trial was confirmed."""
        trial_no = int(trial_no)
        snapshots = self._material_snapshots()
        in_force = snapshots[0] if snapshots else None
        for entry in snapshots:
            if entry["effective_from_trial"] <= trial_no:
                in_force = entry
            else:
                break
        if in_force is None:
            raise KeyError("no material revision covers trial {}".format(trial_no))
        return in_force["version"], self._load_material_version(in_force["version"])

    # ------------------------------------------------------------------
    # Material revisions
    # ------------------------------------------------------------------
    def submit_materials(self, groups, effective_from_trial=None, note=""):
        """Register a new revision of the equipment materials.

        Each revision is immutable once registered: recomputing an old
        trial always replays the materials that were in force at the
        time.  Only trials of crews actually affected by the revision
        are re-audited later.

        Parameters
        ----------
        groups: dict
            ``{group_name: [approved_pair, ...]}``.
        effective_from_trial: int, optional
            First trial number to which the revision applies.  Earlier
            trials keep using the previous revision.  Defaults to a
            revision effective for every trial.
        note: str, optional
            Free-form description of the correction.

        Returns
        -------
        version: int
        """
        with self._lock:
            snapshots = self._material_snapshots()
            version = 1 + max((entry["version"] for entry in snapshots), default=0)
            if effective_from_trial is None:
                effective_from_trial = 0
            effective_from_trial = int(effective_from_trial)

            payload = {
                "version": version,
                "effective_from_trial": effective_from_trial,
                "note": note,
                "groups": {
                    group: [dict(pair) for pair in group_pairs]
                    for group, group_pairs in groups.items()
                },
            }
            material_path = os.path.join(
                self.location,
                _MATERIALS_DIRNAME,
                "v{}.pkl".format(version),
            )
            dump(payload["groups"], material_path)
            _append_journal(
                self._journal_path,
                {
                    "event": "material_revision",
                    "version": version,
                    "effective_from_trial": effective_from_trial,
                    "note": note,
                    "material_hash": joblib_hash(payload["groups"]),
                },
            )
            return version

    def _affected_groups(self, new_groups):
        """Crew groups whose approved pairs differ in the new revision."""
        affected = set()
        snapshots = self._material_snapshots()
        if not snapshots:
            return set(new_groups)
        previous = self._load_material_version(snapshots[-1]["version"])
        for group, pairs in new_groups.items():
            if joblib_hash(pairs) != joblib_hash(previous.get(group, [])):
                affected.add(group)
        for group in previous:
            if group not in new_groups:
                affected.add(group)
        return affected

    # ------------------------------------------------------------------
    # Trial confirmation and recomputation
    # ------------------------------------------------------------------
    def confirm_trials(self, trials):
        """Register confirmed trials and their actually consumed tickets.

        Each trial is a dict with a stable ``trial_no`` and a ``tickets``
        list; every ticket has a ``ticket_id`` and a ``group`` name.
        Confirming a trial twice does not duplicate its tickets: the
        first confirmation is authoritative.
        """
        with self._lock:
            known = self._confirmed_trial_nos()
            for trial in trials:
                trial_no = int(trial["trial_no"])
                if trial_no in known:
                    continue
                if not trial["tickets"]:
                    raise ValueError(
                        "trial {} has no consumed tickets".format(trial_no)
                    )
                ticket_ids = [ticket["ticket_id"] for ticket in trial["tickets"]]
                if len(set(ticket_ids)) != len(ticket_ids):
                    raise ValueError(
                        "duplicate ticket ids inside trial {}".format(trial_no)
                    )
                recorded = {
                    "trial_no": trial_no,
                    "tickets": [dict(ticket) for ticket in trial["tickets"]],
                }
                _append_journal(
                    self._journal_path,
                    {"event": "confirm_trial", "trial": recorded},
                )
                known.add(trial_no)

    def run(self, trials=None, groups=None, n_jobs=None, verbose=None):
        """Recompute trials and persist their value and evidence.

        Already completed trials are reused as-is, so restarting after a
        cancellation neither recomputes them nor counts their tickets
        twice.  ``trials`` and ``groups`` are only needed for the first
        run; later runs resume from the journal without them.

        Parameters
        ----------
        trials: list of dict, optional
            Confirmed trials.  Unknown trials are confirmed on the fly.
        groups: dict, optional
            Current equipment materials.  Registered as the first
            material revision when the store is empty.
        n_jobs, verbose: optional
            Overrides for the worker count and verbosity.

        Returns
        -------
        list of dict
            One ``{trial_no, value, per_ticket}`` record per completed
            trial, ordered by trial number.
        """
        with self._lock:
            if trials is not None:
                self.confirm_trials(trials)
            if groups is not None and not self._material_snapshots():
                self.submit_materials(groups)

            confirmed = sorted(self._confirmed_trial_nos())
            if not confirmed:
                return []

            pending = [
                trial_no
                for trial_no in confirmed
                if not os.path.exists(_result_path(self.location, trial_no))
            ]

            if pending:
                if n_jobs is None:
                    n_jobs = self.n_jobs
                if verbose is None:
                    verbose = self.verbose
                work = []
                for trial_no in pending:
                    version, trial_groups = self._materials_at(trial_no)
                    trial = self._journal_trial(trial_no)
                    work.append((trial_groups, trial, version))

                outputs = Parallel(n_jobs=n_jobs, verbose=verbose)(
                    delayed(_compute_trial)(trial_groups, trial)
                    for trial_groups, trial, _version in work
                )

                for (trial_groups, trial, version), (result, evidence) in zip(
                    work, outputs
                ):
                    trial_no = result["trial_no"]
                    evidence["material_version"] = version
                    trial_dir = _trial_dir(self.location, trial_no)
                    mkdirp(trial_dir)
                    dump(result, _result_path(self.location, trial_no))
                    dump(evidence, _evidence_path(self.location, trial_no))
                    _append_journal(
                        self._journal_path,
                        {
                            "event": "complete_trial",
                            "trial_no": trial_no,
                            "value": result["value"],
                            "material_version": version,
                            "change_hash": evidence["change_hash"],
                        },
                    )

            return [self.get_result(trial_no) for trial_no in confirmed]

    # ------------------------------------------------------------------
    # Re-auditing after a material correction
    # ------------------------------------------------------------------
    def reaudit(
        self, groups, effective_from_trial=None, note="", n_jobs=None, verbose=None
    ):
        """Apply a material correction and re-audit only impacted trials.

        The new revision is stored alongside the previous ones, so old
        trials still report against the materials that were in force
        when they were issued.  Only trials that (i) fall under the new
        revision and (ii) actually consumed a ticket of a changed crew
        are recomputed.
        """
        with self._lock:
            affected_groups = self._affected_groups(groups)
            version = self.submit_materials(
                groups,
                effective_from_trial=effective_from_trial,
                note=note,
            )
            effective_from = int(
                effective_from_trial if effective_from_trial is not None else 0
            )

            impacted = []
            for trial_no in self._confirmed_trial_nos():
                if trial_no < effective_from:
                    continue
                trial = self._journal_trial(trial_no)
                consumed_groups = {ticket["group"] for ticket in trial["tickets"]}
                if consumed_groups & affected_groups:
                    impacted.append(trial_no)

            for trial_no in impacted:
                for path in (
                    _result_path(self.location, trial_no),
                    _evidence_path(self.location, trial_no),
                ):
                    if os.path.exists(path):
                        os.unlink(path)
                _append_journal(
                    self._journal_path,
                    {
                        "event": "invalidate_trial",
                        "trial_no": trial_no,
                        "material_version": version,
                    },
                )

        self.run(n_jobs=n_jobs, verbose=verbose)
        return {
            "version": version,
            "affected_groups": sorted(affected_groups),
            "impacted_trials": sorted(impacted),
        }

    # ------------------------------------------------------------------
    # Read side: results, evidence and batch extremes
    # ------------------------------------------------------------------
    def get_result(self, trial_no):
        """Return the persisted ``{trial_no, value, per_ticket}`` record."""
        return load(_result_path(self.location, int(trial_no)))

    def get_evidence(self, trial_no):
        """Reopen the full evidence (pairs, tickets, per-ticket values)."""
        return load(_evidence_path(self.location, int(trial_no)))

    def completed_trials(self):
        """Trial numbers with an issued value, ordered."""
        return [
            trial_no
            for trial_no in sorted(self._confirmed_trial_nos())
            if os.path.exists(_result_path(self.location, trial_no))
        ]

    def batch_extremes(self, trial_nos=None):
        """Minimum and maximum issued values with their reopening evidence.

        Parameters
        ----------
        trial_nos: list of int, optional
            Confirmed trials of the batch.  Defaults to every completed
            trial held by the store.

        Returns
        -------
        dict
            ``{"min": {"trial_no", "value", "evidence"},
               "max": {"trial_no", "value", "evidence"}}``.
        """
        if trial_nos is None:
            trial_nos = self.completed_trials()
        trial_nos = sorted(int(trial_no) for trial_no in trial_nos)
        if not trial_nos:
            raise ValueError("cannot compute extremes of an empty batch")

        results = [(trial_no, self.get_result(trial_no)) for trial_no in trial_nos]
        min_trial, min_result = min(results, key=lambda item: item[1]["value"])
        max_trial, max_result = max(results, key=lambda item: item[1]["value"])
        return {
            "min": {
                "trial_no": min_trial,
                "value": min_result["value"],
                "evidence": self.get_evidence(min_trial),
            },
            "max": {
                "trial_no": max_trial,
                "value": max_result["value"],
                "evidence": self.get_evidence(max_trial),
            },
        }

    def ticket_report(self):
        """Every distinct consumed ticket with its trial and contribution.

        Tickets are listed once each even if a batch is restarted, so
        completed tickets are never double counted.
        """
        report = []
        for trial_no in self.completed_trials():
            trial = self._journal_trial(trial_no)
            per_ticket = {
                item["ticket_id"]: item
                for item in self.get_result(trial_no)["per_ticket"]
            }
            for ticket in trial["tickets"]:
                contribution = per_ticket[ticket["ticket_id"]]
                report.append(
                    {
                        "trial_no": trial_no,
                        "ticket_id": ticket["ticket_id"],
                        "group": ticket["group"],
                        "value": contribution["value"],
                    }
                )
        return report
