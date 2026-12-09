"""Joblib-backed incremental pivot report engine."""

from __future__ import annotations

import os
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from joblib import Memory, Parallel, delayed

from .compute import (
    compute_metric_cached,
    metric_dependencies,
    metric_universe,
)
from .delta import build_delta
from .ledger import IngestDecision, Ledger
from .model import Metric, Transaction
from .store import Version, VersionStore


class PublishFailure(RuntimeError):
    """Raised when a recomputation job fails before a version is issued.

    The previously issued version remains current and readable; the failed
    attempt is recorded separately for diagnosis.
    """

    def __init__(
        self,
        message: str,
        *,
        attempt_id: str,
        previous_version_id: str | None,
        original: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.attempt_id = attempt_id
        self.previous_version_id = previous_version_id
        self.original = original


@dataclass
class PublishResult:
    version: Version
    delta: dict[str, Any]
    scope: dict[str, Any]
    cache_report: dict[str, Any]
    decisions: list[IngestDecision] = field(default_factory=list)

    @property
    def version_id(self) -> str:
        return self.version.version_id

    @property
    def values(self) -> dict[str, dict[str, Any]]:
        """All metric values, independently readable."""
        return self.version.all_values()

    @property
    def transactions(self) -> tuple[Transaction, ...]:
        return self.version.transactions

    def value(self, metric: Metric | str) -> dict[str, Any]:
        return self.version.value(metric)


class ReportEngine:
    """Build and issue daily region x expense-type pivot reports.

    Parameters
    ----------
    root:
        Directory holding issued versions, current pointers, attempts and the
        per-metric value files.
    cache_location:
        Joblib cache directory.  Defaults to ``<root>/joblib_cache``.
    n_jobs, backend:
        Forwarded to :class:`joblib.Parallel`.  The default launches real
        Joblib tasks with the process backend.  ``backend="sequential"`` is
        accepted for deterministic tests.
    task:
        Callable used for each metric computation.  It must have the same
        signature as :func:`daily_pivot.compute.compute_metric_cached`.
        Overriding it is mainly useful for fault-injection tests.
    """

    def __init__(
        self,
        root: os.PathLike | str,
        cache_location: os.PathLike | str | None = None,
        *,
        n_jobs: int = 2,
        backend: str = "loky",
        task: Any = compute_metric_cached,
        verbose: int = 0,
    ) -> None:
        self.root = os.fspath(root)
        self.store = VersionStore(self.root)
        if cache_location is None:
            cache_location = os.path.join(self.root, "joblib_cache")
        self.cache_location = os.fspath(cache_location)
        self.memory = Memory(location=self.cache_location, verbose=verbose)
        self._cached_task = self.memory.cache(task)
        self.task = task
        self.n_jobs = n_jobs
        self.backend = backend
        self.verbose = verbose

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def current(self, report_date: str | None = None) -> Version | None:
        return self.store.current(report_date)

    def latest(self) -> Version | None:
        return self.store.latest()

    def load_ledger(self, report_date: str | None = None) -> Ledger:
        """Load the confirmed ledger state that a new report starts from."""
        baseline = (
            self.store.latest_previous_for(report_date)
            if report_date
            else self.store.latest()
        )
        return Ledger(() if baseline is None else baseline.transactions)

    def ingest(
        self,
        transactions: Iterable[Transaction],
        report_date: str | None = None,
    ) -> list[IngestDecision]:
        """Resolve confirmed versions without issuing a version."""
        ledger = self.load_ledger(report_date)
        return ledger.ingest_many(transactions)

    def publish(
        self,
        report_date: str,
        incoming: Iterable[Transaction] = (),
        *,
        transactions: Iterable[Transaction] | None = None,
        fail_metrics: Iterable[Metric | str] = (),
        grid: dict[str, Iterable[str]] | None = None,
    ) -> PublishResult:
        """Issue a new version for ``report_date``.

        ``incoming`` entries are merged into the confirmed ledger of the
        previous issued version.  ``transactions`` can be supplied instead to
        rebuild the complete ledger from scratch (useful for imports and
        tests); both are accepted for convenience.

        On failure a :class:`PublishFailure` is raised and the previous
        version is left untouched and readable.
        """
        previous = self.store.latest_previous_for(report_date)
        previous_id = None if previous is None else previous.version_id

        if transactions is not None:
            ledger = Ledger(transactions)
            decisions: list[IngestDecision] = list(ledger.decisions)
        else:
            ledger = Ledger(() if previous is None else previous.transactions)
            decisions = list(ledger.decisions) + list(ledger.ingest_many(incoming))

        old_transactions = () if previous is None else previous.transactions
        new_transactions = ledger.active()

        number = self.store.next_number(report_date)
        grid_spec = self._grid_from(previous, grid)
        metrics = metric_universe(
            old_transactions,
            new_transactions,
            regions=grid_spec["regions"],
            expense_types=grid_spec["expense_types"],
            cells=grid_spec["cells"],
        )
        old_values = self._load_old_values(previous, metrics)

        affected_labels = self._affected_labels(
            old_transactions, new_transactions, metrics
        )
        affected = [metric for metric in metrics if metric.label in affected_labels]
        affected_labels = {metric.label for metric in affected}
        forced_failures = {
            metric.label if isinstance(metric, Metric) else str(metric)
            for metric in fail_metrics
        }

        # A forced failure must correspond to a real task, never a cached hit.
        for label in forced_failures:
            metric = next((m for m in metrics if m.label == label), None)
            if metric is not None:
                self.drop_cached_metric(metric, new_transactions)

        # Classify every metric before running anything:
        #   hit       unchanged and its previous dependency key is cached
        #   repair    unchanged but the local cache is missing
        #   affected  its dependency set changed because of confirmations
        #   new       absent from the previous issued version
        categories: dict[str, str] = {}
        previous_labels = set() if previous is None else set(previous.metric_entries())
        for metric in metrics:
            if metric.label in affected_labels:
                categories[metric.label] = "affected"
            elif metric.label not in previous_labels:
                categories[metric.label] = "new"
            elif self._is_cached(metric, old_transactions):
                categories[metric.label] = "hit"
            else:
                categories[metric.label] = "repair"

        # Rebuilt values are read from the previous version for hits; if a
        # previous value is unexpectedly unreadable the metric becomes a
        # repair instead of silently disappearing.
        values: dict[Metric, dict[str, Any]] = {}
        hit_metrics: list[Metric] = []
        repair_metrics: list[Metric] = []
        for metric in metrics:
            category = categories[metric.label]
            if category == "hit":
                payload = old_values.get(metric)
                if payload is None:
                    categories[metric.label] = "repair"
                    repair_metrics.append(metric)
                else:
                    values[metric] = payload
                    hit_metrics.append(metric)
            elif category == "repair":
                repair_metrics.append(metric)

        task_metrics = [
            metric
            for metric in metrics
            if categories[metric.label] in {"affected", "repair", "new"}
        ]
        task_cache_hit: dict[str, bool] = {}
        for metric in task_metrics:
            if categories[metric.label] == "repair":
                task_cache_hit[metric.label] = False
            else:
                task_cache_hit[metric.label] = self._is_cached(
                    metric, new_transactions
                )

        task_count = len(task_metrics)
        scope: dict[str, Any] = {
            "report_date": report_date,
            "version_number": number,
            "previous_version_id": previous_id,
            "affected_metrics": sorted(affected_labels),
            "task_metrics": sorted(metric.label for metric in task_metrics),
            "cache_hit_metrics": sorted(metric.label for metric in hit_metrics),
            "cache_repair_metrics": sorted(
                metric.label for metric in repair_metrics
            ),
            "unchanged_with_healthy_cache": sorted(
                metric.label for metric in hit_metrics
            ),
            "task_count": task_count,
            "task_cache_hit_metrics": sorted(
                label for label, hit in task_cache_hit.items() if hit
            ),
            "recompute_reasons": {
                metric.label: {
                    "hit": "healthy_cache_reused",
                    "repair": "cache_missing_recovered_from_source",
                    "affected": "affected_by_correction",
                    "new": "new_version",
                }[categories[metric.label]]
                for metric in metrics
            },
            "ingest_decisions": [decision.to_json() for decision in decisions],
        }

        # A late copy of an older revision (or any re-import that resolves to
        # the same confirmed state) must not publish another version.  With
        # nothing affected, new or repaired there is no task to run and the
        # current version stays exactly as issued.
        if previous is not None and not task_metrics and not forced_failures:
            scope["no_op"] = True
            scope["no_op_reason"] = "no_confirmed_change"
            scope["version_number"] = previous.number
            delta = build_delta(
                from_version_id=previous_id,
                to_version_id=previous.version_id,
                old_transactions=old_transactions,
                new_transactions=new_transactions,
                old_values=old_values,
                new_values=old_values,
                cache_hits=hit_metrics,
            )
            cache_report = {
                "cache_location": self.cache_location,
                "backend": self.backend,
                "n_jobs": self.n_jobs,
                "tasks_submitted": 0,
                "hits": sorted(metric.label for metric in hit_metrics),
                "misses": [],
                "repairs": [],
                "metrics": {
                    metric.label: {
                        "status": "cache_hit",
                        "cache_hit": True,
                        "task_started": False,
                        "executed": False,
                        "reason": "healthy_cache_reused",
                        "dependency_count": old_values[metric].get(
                            "dependency_count", 0
                        ),
                    }
                    for metric in hit_metrics
                },
                "summary": {
                    "task_count": 0,
                    "executed": 0,
                    "cache_hits": len(hit_metrics),
                    "cache_repairs": 0,
                    "untouched_cache_hits": len(hit_metrics),
                },
            }
            return PublishResult(
                version=previous,
                delta=delta,
                scope=scope,
                cache_report=cache_report,
                decisions=decisions,
            )

        # Submit one real Joblib batch for the affected, repaired and new
        # metrics.  Untouched metrics with a healthy cache start no task.
        if task_metrics:
            try:
                outputs = self._run_tasks(task_metrics, new_transactions)
            except PublishFailure:
                raise
            except BaseException as exc:
                raise self._fail(
                    report_date=report_date,
                    number=number,
                    previous_id=previous_id,
                    scope=scope,
                    error=repr(exc),
                    traceback_text=traceback.format_exc(),
                    failed_labels=[metric.label for metric in task_metrics],
                ) from exc

            for metric, payload in zip(task_metrics, outputs):
                if metric.label in forced_failures:
                    # The value reached the cache before the failure was
                    # detected; remove it so the retry genuinely recomputes.
                    self.drop_cached_metric(metric, new_transactions)
                    raise self._fail(
                        report_date=report_date,
                        number=number,
                        previous_id=previous_id,
                        scope=scope,
                        error=f"Forced failure for metric {metric.label}",
                        failed_labels=[metric.label],
                    )
                values[metric] = payload

        # A metric can only be missing here if the batch output was short,
        # which would be a Joblib contract violation.
        missing = [metric for metric in metrics if metric not in values]
        if missing:  # pragma: no cover - defensive
            raise RuntimeError(f"Missing values for metrics: {missing}")

        executed = [
            metric
            for metric in task_metrics
            if not task_cache_hit[metric.label]
        ]
        reused_task_results = [
            metric
            for metric in task_metrics
            if task_cache_hit[metric.label]
        ]
        scope["recomputed_metrics"] = sorted(
            metric.label for metric in executed
        )
        scope["reused_task_cache_metrics"] = sorted(
            metric.label for metric in reused_task_results
        )
        scope["cache_hit_count"] = len(hit_metrics)
        scope["cache_repair_count"] = len(repair_metrics)
        scope["business_delta_metrics"] = sorted(
            set(scope["affected_metrics"]) - set(scope["cache_repair_metrics"])
        )

        cache_report: dict[str, Any] = {
            "cache_location": self.cache_location,
            "backend": self.backend,
            "n_jobs": self.n_jobs,
            "tasks_submitted": task_count,
            "hits": sorted(
                [metric.label for metric in hit_metrics]
                + [metric.label for metric in reused_task_results]
            ),
            "misses": sorted(metric.label for metric in executed),
            "repairs": sorted(metric.label for metric in repair_metrics),
            "metrics": {},
            "summary": {
                "task_count": task_count,
                "executed": len(executed),
                "cache_hits": len(hit_metrics) + len(reused_task_results),
                "cache_repairs": len(repair_metrics),
                "untouched_cache_hits": len(hit_metrics),
            },
        }
        for metric in hit_metrics:
            cache_report["metrics"][metric.label] = {
                "status": "cache_hit",
                "cache_hit": True,
                "task_started": False,
                "executed": False,
                "reason": "healthy_cache_reused",
                "dependency_count": values[metric].get("dependency_count", 0),
            }
        for metric in task_metrics:
            category = categories[metric.label]
            cached = task_cache_hit[metric.label]
            cache_report["metrics"][metric.label] = {
                "status": (
                    "new"
                    if category == "new"
                    else "recomputed_cache_repair"
                    if category == "repair"
                    else "recomputed_affected"
                    if not cached
                    else "affected_cache_reused"
                ),
                "cache_hit": cached,
                "task_started": True,
                "executed": not cached,
                "reason": scope["recompute_reasons"][metric.label],
                "business_delta": category != "repair",
                "dependency_count": values[metric].get("dependency_count", 0),
            }

        delta = build_delta(
            from_version_id=previous_id,
            to_version_id=self.store.make_version_id(report_date, number),
            old_transactions=old_transactions,
            new_transactions=new_transactions,
            old_values=old_values,
            new_values=values,
            cache_repairs=repair_metrics,
            affected_metrics=affected,
            recomputed_metrics=executed,
            cache_hits=hit_metrics,
        )

        version = self.store.publish(
            report_date=report_date,
            number=number,
            previous_version_id=previous_id,
            transactions=new_transactions,
            values=values,
            scope=scope,
            cache_report=cache_report,
            delta=delta,
            grid=grid_spec,
        )
        return PublishResult(
            version=version,
            delta=delta,
            scope=scope,
            cache_report=cache_report,
            decisions=decisions,
        )

    # ------------------------------------------------------------------
    # Cache inspection / repair helpers
    # ------------------------------------------------------------------
    def _task_args(
        self, metric: Metric, transactions: Iterable[Transaction]
    ) -> tuple:
        dependencies = metric_dependencies(metric, transactions)
        return (
            metric.kind,
            metric.region or "",
            metric.expense_type or "",
            dependencies,
        )

    def cache_call_id(
        self, metric: Metric, transactions: Iterable[Transaction]
    ) -> tuple[str, str]:
        args = self._task_args(metric, transactions)
        return (
            self._cached_task.func_id,
            self._cached_task._get_args_id(*args),
        )

    def _is_cached(
        self, metric: Metric, transactions: Iterable[Transaction]
    ) -> bool:
        return bool(
            self._cached_task.check_call_in_cache(
                *self._task_args(metric, transactions)
            )
        )

    def is_cached(self, metric: Metric, transactions: Iterable[Transaction]) -> bool:
        return self._is_cached(metric, transactions)

    def drop_cached_metric(
        self, metric: Metric, transactions: Iterable[Transaction]
    ) -> None:
        """Simulate local cache loss for one metric of ``transactions``."""
        self._cached_task.store_backend.clear_item(
            self.cache_call_id(metric, transactions)
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _run_tasks(
        self,
        task_metrics: Sequence[Metric],
        transactions: Sequence[Transaction],
    ) -> list[dict[str, Any]]:
        inputs = [
            (metric, self._task_args(metric, transactions))
            for metric in task_metrics
        ]
        outputs = Parallel(n_jobs=self.n_jobs, backend=self.backend)(
            delayed(self._cached_task)(*args) for _, args in inputs
        )
        if len(outputs) != len(inputs):  # pragma: no cover - defensive
            raise RuntimeError("Joblib returned an unexpected number of results")
        return outputs

    def _fail(
        self,
        *,
        report_date: str,
        number: int,
        previous_id: str | None,
        scope: dict[str, Any],
        error: str,
        failed_labels: Iterable[str],
        traceback_text: str = "",
    ) -> PublishFailure:
        attempt_id = self.store.record_failure(
            report_date=report_date,
            number=number,
            payload={
                "report_date": report_date,
                "version_number": number,
                "previous_version_id": previous_id,
                "error": error,
                "traceback": traceback_text,
                "scope": scope,
                "failed_metrics": sorted(failed_labels),
                "failed_at": time.time(),
            },
        )
        return PublishFailure(
            f"Recomputation failed for {report_date}; previous version "
            f"{previous_id!r} is still current. Failed attempt: {attempt_id}",
            attempt_id=attempt_id,
            previous_version_id=previous_id,
        )

    def _load_old_values(
        self, previous: Version | None, metrics: Sequence[Metric]
    ) -> dict[Metric, dict[str, Any]]:
        if previous is None:
            return {}
        values: dict[Metric, dict[str, Any]] = {}
        for metric in metrics:
            try:
                values[metric] = previous.value(metric)
            except KeyError:
                continue
        return values

    @staticmethod
    def _affected_labels(
        old_transactions: Iterable[Transaction],
        new_transactions: Iterable[Transaction],
        metrics: Sequence[Metric],
    ) -> set[str]:
        """Dependency-set changes, closed over the affected subtotals.

        A cell change touches its region subtotal, its expense-type subtotal
        and the grand total.  Metrics on unrelated pivot branches keep their
        dependency set and are not recomputed.
        """
        old = tuple(old_transactions)
        new = tuple(new_transactions)
        labels = {
            metric.label
            for metric in metrics
            if metric_dependencies(metric, old) != metric_dependencies(metric, new)
        }
        affected_cells = {
            (metric.region, metric.expense_type)
            for metric in metrics
            if metric.kind == "cell" and metric.label in labels
        }
        regions = {region for region, _ in affected_cells}
        expense_types = {expense_type for _, expense_type in affected_cells}
        for metric in metrics:
            if metric.kind == "region" and metric.region in regions:
                labels.add(metric.label)
            elif metric.kind == "type" and metric.expense_type in expense_types:
                labels.add(metric.label)
            elif metric.kind == "grand" and affected_cells:
                labels.add(metric.label)
        return labels

    @staticmethod
    def _grid_from(
        previous: Version | None,
        grid: dict[str, Iterable[str]] | None,
    ) -> dict[str, list]:
        """Combine an explicit grid with the grid stored in the last version.

        The grid makes it possible to report an explicit empty cell next to a
        cell that exists but offsets to zero.
        """
        regions: set[str] = set()
        expense_types: set[str] = set()
        cells: set[tuple[str, str]] = set()
        if previous is not None:
            stored = previous.grid
            regions.update(stored.get("regions", ()))
            expense_types.update(stored.get("expense_types", ()))
            cells.update(tuple(cell) for cell in stored.get("cells", ()))
        if grid:
            regions.update(grid.get("regions", ()))
            expense_types.update(grid.get("expense_types", ()))
            cells.update(tuple(cell) for cell in grid.get("cells", ()))
        return {
            "regions": sorted(regions),
            "expense_types": sorted(expense_types),
            "cells": [list(cell) for cell in sorted(cells)],
        }

    def unpublish_check(self, report_date: str) -> dict[str, Any]:
        """Return the publish health of a date (used by diagnostics/tests)."""
        return {
            "current_version_id": self.store.current_id(report_date),
            "failures": self.store.list_failures(),
        }
