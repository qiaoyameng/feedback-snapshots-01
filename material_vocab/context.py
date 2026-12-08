"""Version-aware callback contexts and per-row context validators.

The callback context always carries the snapshot pinned by the batch, so any
callback-side resolution observes the batch's selected version even after the
registry head has moved to a newer vocabulary.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .model import ContextViolation, ProcessingStats
from .snapshot import VocabSnapshot

ContextValidator = Callable[["RowContext", "Any"], Any]


@dataclass(frozen=True, slots=True)
class CallbackContext:
    """Batch-scoped context handed to lifecycle/row callbacks."""

    batch_id: str
    version_id: str
    snapshot: VocabSnapshot
    source_preference: tuple[str, ...]
    stats: ProcessingStats

    def resolve(self, name: Any, source_preference: tuple[str, ...] | None = None):
        return self.snapshot.resolve(
            name,
            source_preference if source_preference is not None else self.source_preference,
            counters=self.stats,
        )


@dataclass(frozen=True, slots=True)
class RowContext:
    """Original-row context for a single record being processed."""

    batch: CallbackContext
    row_index: int
    position: int
    row: Mapping[str, Any]
    alias_field: str | None
    alias: str | None

    def get(self, key: str, default: Any = None) -> Any:
        return self.row.get(key, default)


@runtime_checkable
class BatchCallback(Protocol):
    def on_batch_start(self, context: CallbackContext) -> None: ...

    def on_row(self, row_context: RowContext, result: Any) -> None: ...

    def on_batch_finish(self, report: Any) -> None: ...

    def on_batch_cancel(self, report: Any) -> None: ...


def _violation(
    result: Any,
    rule: str,
    code: str,
    message: str,
    field_name: str | None = None,
) -> ContextViolation:
    return ContextViolation(rule=rule, code=code, message=message, field=field_name)


def category_context_rule(
    category_key: str = "category",
    term_attribute: str = "category",
    code: str = "context_category_mismatch",
    rule_name: str = "category_context",
) -> ContextValidator:
    """Check that the row's category matches the resolved term's category.

    This is inherently row-context dependent: the same alias can resolve to the
    same term for every row while rows carry different categories, producing
    different pass/fail outcomes. It must never be served from the alias cache.
    """

    def check(row_context: RowContext, result: Any) -> ContextViolation | None:
        row_category = row_context.row.get(category_key)
        term = result.canonical if result is not None else None
        term_category = getattr(term, term_attribute, None) if term is not None else None
        if row_category is None or term_category is None:
            return None
        if str(row_category).strip() == str(term_category).strip():
            return None
        return _violation(
            result,
            rule_name,
            code,
            f"row category {row_category!r} does not match resolved term category "
            f"{term_category!r} (version {row_context.batch.version_id})",
            category_key,
        )

    check.__name__ = rule_name
    return check


def required_fields_rule(*keys: str, code: str = "context_missing_field", rule_name: str = "required_fields") -> ContextValidator:
    """Require the original row to carry every given context field."""

    def check(row_context: RowContext, result: Any) -> ContextViolation | None:
        missing = [key for key in keys if row_context.row.get(key) in (None, "")]
        if not missing:
            return None
        return _violation(
            result,
            rule_name,
            code,
            f"row {row_context.position} is missing required context field(s): {', '.join(missing)}",
            missing[0],
        )

    check.__name__ = rule_name
    return check


def normalize_violations(value: Any, rule_name: str) -> list[ContextViolation]:
    if value is None:
        return []
    if isinstance(value, ContextViolation):
        return [value]
    if isinstance(value, str):
        return [ContextViolation(rule=rule_name, code="context_check_failed", message=value)]
    if isinstance(value, (list, tuple)):
        violations: list[ContextViolation] = []
        for item in value:
            violations.extend(normalize_violations(item, rule_name))
        return violations
    raise TypeError(f"context validator {rule_name!r} returned unsupported value: {type(value)!r}")


class CallbackDispatcher:
    """Runs user callbacks with per-hook isolation and version-bound context."""

    def __init__(self, callbacks: Any = ()) -> None:
        self.row_hooks: list[tuple[str, Callable[..., Any]]] = []
        self.start_hooks: list[tuple[str, Callable[..., Any]]] = []
        self.finish_hooks: list[tuple[str, Callable[..., Any]]] = []
        self.cancel_hooks: list[tuple[str, Callable[..., Any]]] = []
        for callback in callbacks or ():
            self._register(callback)

    def _register(self, callback: Any) -> None:
        if callable(callback) and not hasattr(callback, "on_row"):
            self.row_hooks.append((getattr(callback, "__name__", "row_callback"), callback))
            return
        row_fn = getattr(callback, "on_row", None)
        if callable(row_fn):
            self.row_hooks.append((f"{type(callback).__name__}.on_row", row_fn))
        start_fn = getattr(callback, "on_batch_start", None)
        if callable(start_fn):
            self.start_hooks.append((f"{type(callback).__name__}.on_batch_start", start_fn))
        finish_fn = getattr(callback, "on_batch_finish", None)
        if callable(finish_fn):
            self.finish_hooks.append((f"{type(callback).__name__}.on_batch_finish", finish_fn))
        cancel_fn = getattr(callback, "on_batch_cancel", None)
        if callable(cancel_fn):
            self.cancel_hooks.append((f"{type(callback).__name__}.on_batch_cancel", cancel_fn))

    def fire_start(self, context: CallbackContext, warnings: list[str]) -> None:
        for name, hook in self.start_hooks:
            try:
                hook(context)
            except Exception as exc:  # noqa: BLE001 - callbacks must not kill the batch silently
                warnings.append(f"start callback {name!r} failed: {exc}")

    def fire_row(
        self,
        row_context: RowContext,
        result: Any,
        stats: ProcessingStats,
    ) -> list[str]:
        errors: list[str] = []
        for name, hook in self.row_hooks:
            stats.callback_calls += 1
            try:
                hook(row_context, result)
            except Exception as exc:  # noqa: BLE001 - isolate callback failure to this row
                stats.callback_errors += 1
                errors.append(f"callback {name!r} raised {type(exc).__name__}: {exc}")
        return errors

    def fire_finish(self, report: Any, warnings: list[str]) -> None:
        for name, hook in self.finish_hooks:
            try:
                hook(report)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"finish callback {name!r} failed: {exc}")

    def fire_cancel(self, report: Any, warnings: list[str]) -> None:
        for name, hook in self.cancel_hooks:
            try:
                hook(report)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"cancel callback {name!r} failed: {exc}")
