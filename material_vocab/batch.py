"""Batch sessions: load incoming rows against one pinned vocabulary version."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .context import (
    CallbackContext,
    CallbackDispatcher,
    RowContext,
    normalize_violations,
)
from .errors import VocabBatchClosed
from .model import (
    CANDIDATE_ALIAS_KEYS,
    ProcessingStats,
    RowError,
    RowErrorCode,
    RowResult,
)
from .snapshot import VocabSnapshot

_AUTO = object()


@dataclass(slots=True)
class LoadReport:
    """Complete result of a batch load, with errors kept in original row order."""

    batch_id: str
    version_id: str
    source_preference: tuple[str, ...]
    total: int
    results: list[RowResult] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    stats: ProcessingStats | None = None
    cancelled: bool = False
    cancel_after_index: int | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(1 for result in self.results if result.ok)

    @property
    def failed(self) -> int:
        return self.total - self.succeeded

    def errors_for(self, row_index: int) -> list[RowError]:
        return [error for error in self.errors if error.row_index == row_index]

    def error_at(self, row_index: int) -> RowError | None:
        for error in self.errors:
            if error.row_index == row_index:
                return error
        return None

    def result_at(self, row_index: int) -> RowResult | None:
        for result in self.results:
            if result.row_index == row_index:
                return result
        return None

    def resolved(self) -> dict[int, str]:
        """Map original row index -> canonical term id for successful rows."""
        return {
            result.row_index: result.canonical_id
            for result in self.results
            if result.ok and result.canonical_id is not None
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "version_id": self.version_id,
            "source_preference": list(self.source_preference),
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "cancel_after_index": self.cancel_after_index,
            "stats": self.stats.as_dict() if self.stats is not None else None,
            "errors": [error.to_dict() for error in self.errors],
            "warnings": list(self.warnings),
        }


class BatchSession:
    """A long-lived batch pinned to exactly one ``VocabSnapshot``.

    Publishing a newer vocabulary version never mutates this session's snapshot;
    cancelling or closing one session only affects that session.
    """

    def __init__(
        self,
        snapshot: VocabSnapshot,
        *,
        batch_id: str | None = None,
        source_preference: Sequence[str] | None = None,
        alias_field: str | CallableAny | None = None,
        validators: Sequence[Any] = (),
        callbacks: Sequence[Any] = (),
        max_hops: int = 64,
    ) -> None:
        self.snapshot = snapshot
        self.version_id = snapshot.version_id
        self.batch_id = batch_id or f"batch-{uuid.uuid4().hex[:12]}"
        self.source_preference = (
            tuple(source_preference) if source_preference else snapshot.default_preference
        )
        self.alias_field = alias_field
        self.validators: tuple[Any, ...] = tuple(validators)
        self._callback_specs: tuple[Any, ...] = tuple(callbacks)
        self.max_hops = max_hops
        self._cancel_event = threading.Event()
        self._closed = False
        self.stats: ProcessingStats | None = None
        self.last_report: LoadReport | None = None

    # ---------------------------------------------------------- lifecycle
    def cancel(self) -> None:
        """Request cooperative cancellation between rows."""
        self._cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def close(self) -> None:
        self._closed = True
        self._cancel_event.set()

    @property
    def closed(self) -> bool:
        return self._closed

    def resolve(self, name: Any, source_preference: Sequence[str] | None = None):
        return self.snapshot.resolve(
            name,
            source_preference if source_preference is not None else self.source_preference,
        )

    # ------------------------------------------------------------- loading
    def load(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        alias_field: Any = _AUTO,
        validators: Sequence[Any] | None = None,
        callbacks: Sequence[Any] | None = None,
    ) -> LoadReport:
        """Process every row in original order and return the full report."""
        if self._closed:
            raise VocabBatchClosed(f"batch {self.batch_id!r} is closed")
        field = self.alias_field if alias_field is _AUTO else alias_field
        merged_validators = tuple(self.validators) + tuple(validators or ())
        dispatcher = CallbackDispatcher(list(self._callback_specs) + list(callbacks or ()))

        stats = ProcessingStats(batch_id=self.batch_id, version_id=self.version_id)
        context = CallbackContext(
            batch_id=self.batch_id,
            version_id=self.version_id,
            snapshot=self.snapshot,
            source_preference=self.source_preference,
            stats=stats,
        )
        warnings: list[str] = []
        dispatcher.fire_start(context, warnings)
        started = time.perf_counter()
        results: list[RowResult] = []
        errors: list[RowError] = []
        for result in self._iter_rows(
            records, field=field, validators=merged_validators, dispatcher=dispatcher,
            stats=stats, context=context, warnings=warnings,
        ):
            results.append(result)
            errors.extend(result.errors)
        stats.elapsed_seconds = time.perf_counter() - started
        stats.cancelled = self._cancel_event.is_set()
        cancel_after = len(results) - 1 if stats.cancelled else None
        stats.cancel_after_index = cancel_after
        report = LoadReport(
            batch_id=self.batch_id,
            version_id=self.version_id,
            source_preference=self.source_preference,
            total=len(results),
            results=results,
            errors=errors,
            stats=stats,
            cancelled=stats.cancelled,
            cancel_after_index=cancel_after,
            warnings=warnings,
        )
        if report.cancelled:
            dispatcher.fire_cancel(report, warnings)
        else:
            dispatcher.fire_finish(report, warnings)
        self.stats = stats
        self.last_report = report
        return report

    def iter_load(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        alias_field: Any = _AUTO,
        validators: Sequence[Any] | None = None,
        callbacks: Sequence[Any] | None = None,
    ) -> Iterator[RowResult]:
        """Stream rows one at a time for memory-bounded processing.

        Per-row callbacks and context validators still run; lifecycle callbacks
        are not fired in streaming mode. Read ``session.stats`` after exhaustion
        for counters.
        """
        if self._closed:
            raise VocabBatchClosed(f"batch {self.batch_id!r} is closed")
        field = self.alias_field if alias_field is _AUTO else alias_field
        merged_validators = tuple(self.validators) + tuple(validators or ())
        dispatcher = CallbackDispatcher(list(self._callback_specs) + list(callbacks or ()))
        stats = ProcessingStats(batch_id=self.batch_id, version_id=self.version_id)
        context = CallbackContext(
            batch_id=self.batch_id,
            version_id=self.version_id,
            snapshot=self.snapshot,
            source_preference=self.source_preference,
            stats=stats,
        )
        started = time.perf_counter()
        yield from self._iter_rows(
            records, field=field, validators=merged_validators, dispatcher=dispatcher,
            stats=stats, context=context, warnings=[],
        )
        stats.elapsed_seconds = time.perf_counter() - started
        self.stats = stats

    # ------------------------------------------------------------- internals
    def _extract_alias(self, row: Mapping[str, Any], field: Any) -> tuple[str | None, str | None]:
        if field is None:
            for key in CANDIDATE_ALIAS_KEYS:
                if key in row and row[key] is not None and str(row[key]) != "":
                    return key, str(row[key])
            return None, None
        if callable(field):
            value = field(row)
            return getattr(field, "__name__", "custom_alias"), None if value is None else str(value)
        field_name = str(field)
        value = row.get(field_name)
        return field_name, None if value is None else str(value)

    def _iter_rows(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        field: Any,
        validators: Sequence[Any],
        dispatcher: CallbackDispatcher,
        stats: ProcessingStats,
        context: CallbackContext,
        warnings: list[str],
    ) -> Iterator[RowResult]:
        for row_index, row in enumerate(records):
            if self._cancel_event.is_set():
                stats.cancelled = True
                stats.cancel_after_index = row_index - 1
                return
            if not isinstance(row, Mapping):
                raise TypeError(f"row {row_index} must be a mapping, got {type(row)!r}")
            alias_field_name, alias = self._extract_alias(row, field)
            row_context = RowContext(
                batch=context,
                row_index=row_index,
                position=row_index + 1,
                row=row,
                alias_field=alias_field_name,
                alias=alias,
            )
            result = RowResult(
                row_index=row_index,
                position=row_index + 1,
                raw=row,
                alias=alias,
                alias_field=alias_field_name,
            )
            if alias is None or alias == "":
                result.errors.append(
                    self._make_error(
                        row_index, RowErrorCode.ALIAS_MISSING, "row has no alias value",
                        alias=None, field=alias_field_name, raw=row,
                    )
                )
            else:
                outcome = self.snapshot.resolve(
                    alias, self.source_preference, max_hops=self.max_hops, counters=stats
                )
                result.outcome = outcome
                stats.hops_total += outcome.hops
                if outcome.ok:
                    stats.resolutions_ok += 1
                else:
                    result.errors.append(self._error_from_outcome(row_index, outcome, alias, alias_field_name, row))

            for validator in validators:
                stats.context_checks += 1
                rule_name = getattr(validator, "__name__", type(validator).__name__)
                try:
                    violations = normalize_violations(validator(row_context, result), rule_name)
                except Exception as exc:  # noqa: BLE001 - context check failure is a row error
                    stats.context_violations += 1
                    result.errors.append(
                        self._make_error(
                            row_index, RowErrorCode.VALIDATOR_ERROR,
                            f"context validator {rule_name!r} raised {type(exc).__name__}: {exc}",
                            alias=alias, field=alias_field_name, rule=rule_name, raw=row,
                        )
                    )
                    continue
                for violation in violations:
                    stats.context_violations += 1
                    result.errors.append(
                        self._make_error(
                            row_index,
                            violation.code or RowErrorCode.CONTEXT_FAILED,
                            violation.message,
                            alias=alias,
                            field=violation.field or alias_field_name,
                            rule=violation.rule or rule_name,
                            raw=row,
                        )
                    )

            callback_messages = dispatcher.fire_row(row_context, result, stats)
            for message in callback_messages:
                result.errors.append(
                    self._make_error(
                        row_index, RowErrorCode.CALLBACK_ERROR, message,
                        alias=alias, field=alias_field_name, raw=row,
                    )
                )

            stats.rows_seen += 1
            if result.errors:
                stats.rows_failed += 1
            else:
                stats.rows_succeeded += 1
            yield result

    def _make_error(
        self,
        row_index: int,
        code: str,
        message: str,
        *,
        alias: str | None,
        field: str | None,
        raw: Mapping[str, Any],
        chain: tuple[str, ...] = (),
        cycle: tuple[str, ...] | None = None,
        canonical_id: str | None = None,
        replacement: str | None = None,
        rule: str | None = None,
    ) -> RowError:
        return RowError(
            row_index=row_index,
            position=row_index + 1,
            code=code,
            message=message,
            version_id=self.version_id,
            alias=alias,
            field=field,
            chain=chain,
            cycle=cycle,
            canonical_id=canonical_id,
            replacement=replacement,
            rule=rule,
            raw=raw,
        )

    def _error_from_outcome(
        self,
        row_index: int,
        outcome: Any,
        alias: str | None,
        field_name: str | None,
        row: Mapping[str, Any],
    ) -> RowError:
        return self._make_error(
            row_index,
            outcome.code,
            outcome.message,
            alias=alias,
            field=field_name,
            raw=row,
            chain=outcome.chain,
            cycle=outcome.cycle,
            canonical_id=outcome.canonical_id,
            replacement=outcome.replacement,
        )


CallableAny = Any
