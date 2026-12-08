"""Bounded diagnostics for :meth:`Schema.load <marshmallow.Schema.load>`.

The diagnostics API is opt-in::

    from marshmallow.diagnostics import Diagnostics

    diagnostics = Diagnostics(rule_generation="area-rules/7", page_order=12)
    try:
        schema.load(page, many=True, diagnostics=diagnostics)
    except ValidationError:
        report = diagnostics.report
        for record in report.records_for(message="Invalid area code."):
            print(record.original_slot, record.stage, record.evidence)

Design goals
------------

* Attribute every error to the stage that produced it and, where possible, to
  the *original* input slot, even when ``pre_load`` reorders or filters rows.
* Record every accepted/dropped field write with an independent receipt so a
  caller can tell a value that merely appeared in ``valid_data`` from a value
  that was actually written by the deserializer.
* Keep diagnostics bounded.  The default budget is 64 MiB; when it is
  exhausted, detail is dropped and the report records which evidence is
  missing instead of silently growing without limit.
* Support replay.  Replay re-runs only rules whose input is not already known
  to have succeeded, which means a 100k-row page does not send every row
  through an external expensive rule again.

Diagnostics data is deliberately *not* stored on the schema and is not shared
between ``load`` calls.  Records from different runs, page orders, rule
generations, or process exits therefore cannot be merged accidentally.
"""

from __future__ import annotations

# ruff: noqa: SLF001
import hashlib
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from marshmallow.exceptions import ValidationError

__all__ = [
    "DEFAULT_MAX_MEMORY_BYTES",
    "Diagnostics",
    "ErrorRecord",
    "ReplayOutcome",
    "RuleCache",
    "RunReport",
    "WriteReceipt",
    "digest_value",
]


DEFAULT_MAX_MEMORY_BYTES = 64 * 1024 * 1024
"""Default upper bound on diagnostics memory (64 MiB)."""

#: Stage names used in :class:`ErrorRecord` and :class:`WriteReceipt`.
STAGE_PRE_LOAD_COLLECTION = "pre_load_collection"
STAGE_PRE_LOAD_ITEM = "pre_load_item"
STAGE_DESERIALIZE = "deserialize"
STAGE_FIELD_VALIDATE = "field_validate"
STAGE_VALIDATES_SCHEMA_COLLECTION = "validates_schema_collection"
STAGE_VALIDATES_SCHEMA_ITEM = "validates_schema_item"
STAGE_POST_LOAD_ITEM = "post_load_item"
STAGE_POST_LOAD_COLLECTION = "post_load_collection"

_STAGES = (
    STAGE_PRE_LOAD_COLLECTION,
    STAGE_PRE_LOAD_ITEM,
    STAGE_DESERIALIZE,
    STAGE_FIELD_VALIDATE,
    STAGE_VALIDATES_SCHEMA_COLLECTION,
    STAGE_VALIDATES_SCHEMA_ITEM,
    STAGE_POST_LOAD_ITEM,
    STAGE_POST_LOAD_COLLECTION,
)
_STAGE_BITS = {stage: 1 << index for index, stage in enumerate(_STAGES)}

RunStatus = Literal["running", "ok", "validation_error", "exception", "process_exit"]


def digest_value(value: Any) -> str:
    """Return a short stable digest for a value.

    The digest is used to identify rule inputs and write receipts.  It is not a
    security primitive.
    """
    try:
        payload = repr(_canonical(value, depth=0)).encode("utf-8", "backslashreplace")
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive for pathological objects
        payload = b"<unrepresentable>"
    return hashlib.blake2b(payload, digest_size=8).hexdigest()


def _canonical(value: Any, *, depth: int) -> Any:
    if depth > 8:
        return "<max-depth>"
    if isinstance(value, Mapping):
        return {
            str(key): _canonical(val, depth=depth + 1)
            for key, val in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical(item, depth=depth + 1) for item in value]
    if isinstance(value, (str, bytes, int, float, bool)) or value is None:
        return value
    return repr(value)


def _message_text(messages: Any) -> str:
    """Extract a human-readable message from a ``ValidationError.messages`` value."""
    if isinstance(messages, str):
        return messages
    if isinstance(messages, (list, tuple)) and messages:
        return ", ".join(_message_text(item) for item in messages)
    if isinstance(messages, Mapping):
        return "; ".join(
            f"{key}: {_message_text(val)}" for key, val in messages.items()
        )
    return str(messages)


def _estimate_record_bytes(record: ErrorRecord) -> int:
    return 160 + len(record.message) * 2 + len(str(record.values)) * 2


@dataclass(slots=True)
class ErrorRecord:
    """One error observed during a load run.

    Every record carries the run, page order, rule generation and exit status
    it belongs to.  Use :attr:`key` or :func:`RunReport.groups` rather than
    grouping only by :attr:`message`.
    """

    run_id: str
    receipt: str
    stage: str
    message: str
    messages: Any
    field: str | None = None
    data_key: str | None = None
    rule: str | None = None
    current_slot: int | None = None
    original_slot: int | None = None
    page_order: Any = None
    order_id: str | None = None
    rule_generation: Any = None
    exit_status: RunStatus = "running"
    sequence: int = 0
    values: dict[str, Any] | None = None
    evidence: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[Any, ...]:
        """Context key that keeps identical messages from different runs apart."""
        return (
            self.run_id,
            self.rule_generation,
            self.page_order,
            self.order_id,
            self.stage,
            self.exit_status,
            self.field,
            self.data_key,
            self.rule,
            self.message,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "receipt": self.receipt,
            "stage": self.stage,
            "message": self.message,
            "messages": self.messages,
            "field": self.field,
            "data_key": self.data_key,
            "rule": self.rule,
            "current_slot": self.current_slot,
            "original_slot": self.original_slot,
            "page_order": self.page_order,
            "order_id": self.order_id,
            "rule_generation": self.rule_generation,
            "exit_status": self.exit_status,
            "sequence": self.sequence,
            "values": self.values,
            "evidence": list(self.evidence),
            "missing_evidence": list(self.missing_evidence),
        }


@dataclass(slots=True)
class WriteReceipt:
    """An independent receipt for a field value that was written or dropped."""

    receipt: str
    run_id: str
    stage: str
    action: Literal["accept", "drop", "replace"]
    slot: int | None
    current_slot: int | None
    field: str
    value_digest: str | None = None
    sequence: int = 0
    rule: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt,
            "run_id": self.run_id,
            "stage": self.stage,
            "action": self.action,
            "slot": self.slot,
            "current_slot": self.current_slot,
            "field": self.field,
            "value_digest": self.value_digest,
            "sequence": self.sequence,
            "rule": self.rule,
        }


class _RowTrace:
    """Compact per-row trace.

    Only fixed-size integers are stored so a 100k-row page fits comfortably
    below the default memory budget.  Full write receipts are kept only for
    rows that produce errors (or when ``capture_all_writes`` is enabled).
    """

    __slots__ = (
        "detailed",
        "dropped_mask",
        "error_count",
        "first_sequence",
        "slot",
        "stage_mask",
        "written_mask",
    )

    def __init__(self, slot: int) -> None:
        self.slot = slot
        self.stage_mask = 0
        self.written_mask = 0
        self.dropped_mask = 0
        self.error_count = 0
        self.first_sequence = 0
        self.detailed = False


class RuleCache:
    """A bounded cache of rule successes.

    Keys are ``(rule_generation, rule_name, value_digest)`` tuples.  Only
    successful outcomes are cached: a replay must re-run the rules that
    originally rejected rows so the rejection can be re-proven.
    """

    __slots__ = ("_entries", "_max_bytes", "_used_bytes", "hits", "misses", "skipped")

    def __init__(self, *, max_bytes: int = DEFAULT_MAX_MEMORY_BYTES) -> None:
        self._entries: dict[tuple[Any, str, str], None] = {}
        self._max_bytes = max_bytes
        self._used_bytes = 0
        self.hits = 0
        self.misses = 0
        self.skipped = 0

    def _key(self, generation: Any, rule: str, value: Any) -> tuple[Any, str, str]:
        return (generation, rule, digest_value(value))

    def digest_for(self, generation: Any, rule: str, value: Any) -> tuple[str, str]:
        return (rule, digest_value(value))

    def contains(self, generation: Any, rule: str, value: Any) -> bool:
        key = self._key(generation, rule, value)
        if key in self._entries:
            self.hits += 1
            return True
        self.misses += 1
        return False

    def peek(self, generation: Any, rule: str, value: Any) -> bool:
        return self._key(generation, rule, value) in self._entries

    def remember(self, generation: Any, rule: str, value: Any) -> bool:
        key = self._key(generation, rule, value)
        if key in self._entries:
            return True
        estimate = 96 + len(rule) * 2 + len(str(generation)) * 2
        if self._used_bytes + estimate > self._max_bytes:
            self.skipped += 1
            return False
        self._entries[key] = None
        self._used_bytes += estimate
        return True

    @property
    def used_bytes(self) -> int:
        return self._used_bytes

    def __len__(self) -> int:
        return len(self._entries)


class _Budget:
    __slots__ = ("exhausted", "limit", "used")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self.exhausted = False

    def reserve(self, size: int) -> bool:
        if self.exhausted:
            return False
        if self.used + size > self.limit:
            self.exhausted = True
            return False
        self.used += size
        return True

    def reserve_error(self, size: int) -> bool:
        """Reserve room for an error record, reusing dropped detail space.

        Error records are the primary incident evidence: they are kept even
        after the detail budget is exhausted, up to the overall hard limit.
        Write receipts are the first thing shed when space runs low.
        """
        if self.used + size > self.limit:
            self.exhausted = True
            return False
        self.used += size
        return True


class RunTrace:
    """Mutable trace for one ``Schema.load`` call.

    This is internal API; public access is through :class:`RunReport`.
    """

    __slots__ = (
        "_budget",
        "_cache",
        "_cache_hits",
        "_cache_misses",
        "_capture_all_writes",
        "_detail_limit",
        "_field_index",
        "_input_slots_by_id",
        "_missing_evidence",
        "_order_history",
        "_order_id",
        "_output_slots_by_id",
        "_records",
        "_replay",
        "_replay_failed",
        "_rows",
        "_rules_invoked",
        "_sequence",
        "_truncated",
        "_writes",
        "diagnostics",
        "many",
        "page_order",
        "rule_generation",
        "run_id",
        "schema",
        "started_at",
        "status",
        "status_detail",
    )

    def __init__(
        self,
        diagnostics: Diagnostics,
        schema: Any,
        *,
        many: bool,
        page_order: Any,
        rule_generation: Any,
        replay: bool,
    ) -> None:
        self.diagnostics = diagnostics
        self.schema = schema
        self.run_id = diagnostics.run_id or uuid.uuid4().hex
        self.many = many
        self.page_order = page_order
        self.rule_generation = rule_generation
        self.started_at = time.monotonic()
        self.status: RunStatus = "running"
        self.status_detail: str | None = None
        self._budget = _Budget(diagnostics.max_memory_bytes)
        self._records: list[ErrorRecord] = []
        self._writes: list[WriteReceipt] = []
        # Keep part of the budget free for incident evidence.  Row traces and
        # full write receipts are best-effort; error records are not.
        self._detail_limit = int(diagnostics.max_memory_bytes * 0.75)
        self._rows: list[_RowTrace] = []
        self._input_slots_by_id: dict[int, int] = {}
        self._output_slots_by_id: dict[int, int] = {}
        self._order_id: str | None = None
        self._order_history: list[tuple[str, str]] = []
        self._field_index: dict[str, int] = {}
        self._sequence = 0
        self._replay = replay
        self._cache = diagnostics.rule_cache
        self._cache_hits = 0
        self._cache_misses = 0
        self._rules_invoked = 0
        self._truncated = False
        self._missing_evidence: set[str] = set()
        self._capture_all_writes = diagnostics.capture_all_writes
        self._replay_failed = diagnostics._failed_rules

    @property
    def replay(self) -> bool:
        return self._replay

    # -- input binding -------------------------------------------------

    def begin(self, data: Any, *, field_names: Iterable[str] = ()) -> None:
        self._field_index = {name: index for index, name in enumerate(field_names)}
        if (
            self.many
            and isinstance(data, Sequence)
            and not isinstance(data, (str, bytes))
        ):
            for index, row in enumerate(data):
                self._input_slots_by_id[id(row)] = index
                self._add_row(index)
            order = tuple(range(len(data)))
            self._order_id = self._order_for(order)
            self._order_history.append(("input", self._order_id))
        else:
            self._add_row(0)
            self._order_id = self._order_for((0,))

    def _add_row(self, slot: int) -> None:
        if self._budget.used + 96 > self._detail_limit:
            # Keep a placeholder only while space allows; otherwise the row is
            # simply untraced and the report says slot-level detail is missing.
            if self._budget.used + 32 > self._detail_limit:
                self._mark_truncated("row_trace_budget")
                return
            self._budget.used += 32
            self._rows.append(_RowTrace(slot))
            return
        self._budget.used += 96
        self._rows.append(_RowTrace(slot))

    def _row(self, slot: int | None) -> _RowTrace | None:
        if slot is None or slot < 0 or slot >= len(self._rows):
            return None
        row = self._rows[slot]
        if row.slot != slot:  # pragma: no cover - defensive
            for candidate in self._rows:
                if candidate.slot == slot:
                    return candidate
            return None
        return row

    def resolve_input_slot(
        self, row: Any, position: int | None = None
    ) -> tuple[int | None, tuple[str, ...]]:
        """Resolve the original input slot for a row.

        Returns ``(slot, evidence)``.  ``slot`` is ``None`` when the original
        position cannot be proven; callers should then record the missing
        evidence on the error record.
        """
        if not self.many:
            return 0, ("single",)
        slot = self._input_slots_by_id.get(id(row))
        if slot is not None:
            return slot, ("identity",)
        slot = self._output_slots_by_id.get(id(row))
        if slot is not None:
            return slot, ("output_identity",)
        return None, ()

    def bind_output(self, row: Any, slot: int) -> None:
        if self.many and isinstance(row, Mapping):
            self._output_slots_by_id[id(row)] = slot

    def mark_stage(self, slot: int | None, stage: str) -> None:
        row = self._row(slot)
        if row is not None:
            row.stage_mask |= _STAGE_BITS.get(stage, 0)

    def observe_order(self, rows: Any, *, stage: str) -> None:
        if (
            not self.many
            or not isinstance(rows, Sequence)
            or isinstance(rows, (str, bytes))
        ):
            return
        order = []
        unresolved = False
        for position, row in enumerate(rows):
            slot, _evidence = self.resolve_input_slot(row, position)
            if slot is None:
                order.append(f"?{position}")
                unresolved = True
            else:
                order.append(slot)
                self.bind_output(row, slot)
        order_id = self._order_for(tuple(order))
        if unresolved:
            self._missing_evidence.add("original_slot")
        if order_id != self._order_id:
            self._order_id = order_id
            if self._budget.used + 64 <= self._detail_limit:
                self._budget.used += 64
                self._order_history.append((stage, order_id))
            else:
                self._mark_truncated("order_history_budget")
        else:
            self._order_id = order_id

    def current_order_id(self) -> str | None:
        return self._order_id

    @staticmethod
    def _order_for(order: tuple[Any, ...]) -> str:
        return hashlib.blake2b(repr(order).encode(), digest_size=8).hexdigest()

    # -- records -------------------------------------------------------

    def next_receipt(self) -> tuple[int, str]:
        self._sequence += 1
        sequence = self._sequence
        return sequence, f"{self.run_id[:12]}-{sequence:08x}"

    def record_error(
        self,
        *,
        stage: str,
        messages: Any,
        field: str | None = None,
        data_key: str | None = None,
        rule: str | None = None,
        current_slot: int | None = None,
        original_slot: int | None = None,
        values: Any = None,
        evidence: tuple[str, ...] = (),
        missing_evidence: tuple[str, ...] = (),
        exact_slot: bool = True,
    ) -> ErrorRecord | None:
        sequence, receipt = self.next_receipt()
        missing = list(missing_evidence)
        if self.many and (original_slot is None or not exact_slot):
            missing.append("original_slot")
        snapshot = self._snapshot(values) if values is not None else None
        if values is not None and snapshot is None:
            missing.append("partial_values")
        message = _message_text(messages)
        record = ErrorRecord(
            run_id=self.run_id,
            receipt=receipt,
            stage=stage,
            message=message,
            messages=messages,
            field=field,
            data_key=data_key,
            rule=rule,
            current_slot=current_slot,
            original_slot=original_slot,
            page_order=self.page_order,
            order_id=self._order_id,
            rule_generation=self.rule_generation,
            sequence=sequence,
            values=snapshot,
            evidence=evidence,
            missing_evidence=tuple(dict.fromkeys(missing)),
        )
        size = _estimate_record_bytes(record)
        if not self._budget.reserve_error(size):
            self._mark_truncated("error_record_budget")
            return None
        self._records.append(record)
        row = self._row(original_slot) if exact_slot else None
        if row is not None:
            row.error_count += 1
            row.detailed = True
        return record

    def record_write(
        self,
        *,
        slot: int | None,
        field_name: str,
        action: Literal["accept", "drop", "replace"],
        stage: str,
        value: Any = None,
        current_slot: int | None = None,
        rule: str | None = None,
    ) -> WriteReceipt | None:
        sequence, receipt = self.next_receipt()
        field_index = self._field_index.get(field_name)
        row = self._row(slot)
        full = self._capture_all_writes or (row is not None and row.detailed)
        value_digest = digest_value(value) if full and value is not None else None
        if row is not None and field_index is not None:
            bit = 1 << field_index
            if action == "accept":
                row.written_mask |= bit
            elif action == "drop":
                row.dropped_mask |= bit
            if row.first_sequence == 0:
                row.first_sequence = sequence
        record = WriteReceipt(
            receipt=receipt,
            run_id=self.run_id,
            stage=stage,
            action=action,
            slot=slot,
            current_slot=current_slot,
            field=field_name,
            value_digest=value_digest,
            sequence=sequence,
            rule=rule,
        )
        if full:
            size = 112 + len(field_name) * 2
            if self._budget.used + size > self._detail_limit:
                self._mark_truncated("write_receipt_budget")
                return None
            self._budget.used += size
            self._writes.append(record)
        return record

    def _snapshot(self, values: Any, *, max_keys: int = 24) -> dict[str, Any] | None:
        if not isinstance(values, Mapping):
            if isinstance(values, (str, bytes, int, float, bool)) or values is None:
                return {"value": values}
            return None
        result: dict[str, Any] = {}
        for index, (key, value) in enumerate(values.items()):
            if index >= max_keys:
                return None
            if isinstance(value, (str, bytes)) and len(value) > 256:
                result[str(key)] = f"{value[:256]!r}..."
            elif isinstance(value, (str, int, float, bool)) or value is None:
                result[str(key)] = value
            else:
                result[str(key)] = f"<{type(value).__name__}>"
        return result

    def _mark_truncated(self, evidence: str) -> None:
        self._truncated = True
        self._missing_evidence.add(evidence)

    # -- rule cache ----------------------------------------------------

    def was_cached(self, rule: str, value: Any, purpose: str = "value") -> bool:
        """Return whether this rule may be skipped for *value*."""
        if not self._replay:
            return False
        key = self._cache.digest_for(self.rule_generation, f"{rule}:{purpose}", value)
        if key[1] in self._replay_failed.get(f"{rule}:{purpose}", set()):
            return False
        cached = self._cache.peek(self.rule_generation, f"{rule}:{purpose}", value)
        if cached:
            self._cache_hits += 1
        return cached

    def count_rule(self) -> None:
        self._rules_invoked += 1

    def remember_success(self, rule: str, value: Any, purpose: str = "value") -> None:
        self._replay_failed.pop(f"{rule}:{purpose}", None)
        if self._cache.remember(self.rule_generation, f"{rule}:{purpose}", value):
            self._rules_invoked += 1

    def remember_failure(self, rule: str, value: Any, purpose: str = "value") -> None:
        key = self._cache.digest_for(self.rule_generation, f"{rule}:{purpose}", value)
        self._replay_failed.setdefault(f"{rule}:{purpose}", set()).add(key[1])

    # -- finish/report -------------------------------------------------

    def finish(
        self,
        status: RunStatus,
        *,
        detail: str | None = None,
        result: Any = None,
    ) -> RunReport:
        self.status = status
        self.status_detail = detail
        for record in self._records:
            record.exit_status = status
        return RunReport(
            diagnostics=self.diagnostics,
            trace=self,
            result=result,
        )

    def build_report(self) -> RunReport:
        return RunReport(diagnostics=self.diagnostics, trace=self, result=None)


class RunReport:
    """Immutable-ish view over one load run's diagnostics."""

    __slots__ = (
        "cache_hits",
        "cache_misses",
        "diagnostics",
        "evidence_gaps",
        "many",
        "memory_used_bytes",
        "order_history",
        "page_order",
        "records",
        "result",
        "rule_cache",
        "rule_generation",
        "rules_invoked",
        "run_id",
        "started_at",
        "status",
        "status_detail",
        "truncated",
        "writes",
    )

    def __init__(
        self, *, diagnostics: Diagnostics, trace: RunTrace, result: Any
    ) -> None:
        self.diagnostics = diagnostics
        self.run_id = trace.run_id
        self.many = trace.many
        self.page_order = trace.page_order
        self.rule_generation = trace.rule_generation
        self.status = trace.status
        self.status_detail = trace.status_detail
        self.started_at = trace.started_at
        self.records = tuple(trace._records)
        self.writes = tuple(trace._writes)
        self.order_history = tuple(trace._order_history)
        self.evidence_gaps = tuple(sorted(trace._missing_evidence))
        self.rule_cache = trace._cache
        self.cache_hits = trace._cache_hits
        self.cache_misses = trace._cache_misses
        self.rules_invoked = trace._rules_invoked
        self.truncated = trace._truncated
        self.memory_used_bytes = trace._budget.used
        self.result = result

    def __repr__(self) -> str:
        return (
            f"<RunReport run_id={self.run_id[:8]} status={self.status} "
            f"records={len(self.records)} gaps={len(self.evidence_gaps)}>"
        )

    # Queries ---------------------------------------------------------

    def records_for(
        self,
        *,
        message: str | None = None,
        stage: str | None = None,
        field: str | None = None,
        rule: str | None = None,
        original_slot: int | None = None,
    ) -> list[ErrorRecord]:
        records = self.records
        if message is not None:
            records = tuple(record for record in records if record.message == message)
        if stage is not None:
            records = tuple(record for record in records if record.stage == stage)
        if field is not None:
            records = tuple(record for record in records if record.field == field)
        if rule is not None:
            records = tuple(record for record in records if record.rule == rule)
        if original_slot is not None:
            records = tuple(
                record for record in records if record.original_slot == original_slot
            )
        return list(records)

    def affected_rows(self) -> list[int]:
        """Original slots touched by at least one error, in first-seen order."""
        seen: dict[int, None] = {}
        for record in self.records:
            if record.original_slot is not None:
                seen.setdefault(record.original_slot, None)
        return list(seen)

    def dependencies(self) -> dict[str, list[str]]:
        """Fields and rules that errors depend on."""
        fields: dict[str, None] = {}
        rules: dict[str, None] = {}
        stages: dict[str, None] = {}
        for record in self.records:
            if record.field is not None:
                fields.setdefault(record.field, None)
            if record.rule is not None:
                rules.setdefault(record.rule, None)
            stages.setdefault(record.stage, None)
        return {"fields": list(fields), "rules": list(rules), "stages": list(stages)}

    def writes_for(
        self, slot: int | None = None, *, field_name: str | None = None
    ) -> list[WriteReceipt]:
        writes = self.writes
        if slot is not None:
            writes = tuple(write for write in writes if write.slot == slot)
        if field_name is not None:
            writes = tuple(write for write in writes if write.field == field_name)
        return list(writes)

    def missing_evidence(self) -> list[str]:
        return list(self.evidence_gaps)

    def groups(self) -> dict[tuple[Any, ...], list[ErrorRecord]]:
        """Group records by full context, never by message alone."""
        grouped: dict[tuple[Any, ...], list[ErrorRecord]] = {}
        for record in self.records:
            grouped.setdefault(record.key, []).append(record)
        return grouped

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "many": self.many,
            "page_order": self.page_order,
            "rule_generation": self.rule_generation,
            "status": self.status,
            "status_detail": self.status_detail,
            "records": [record.to_dict() for record in self.records],
            "writes": [write.to_dict() for write in self.writes],
            "order_history": [list(item) for item in self.order_history],
            "missing_evidence": list(self.evidence_gaps),
            "cache": {
                "hits": self.cache_hits,
                "misses": self.cache_misses,
                "rules_invoked": self.rules_invoked,
            },
            "memory_used_bytes": self.memory_used_bytes,
            "truncated": self.truncated,
        }

    # Replay ----------------------------------------------------------

    def replay(
        self,
        schema: Any,
        data: Any,
        *,
        rows: Iterable[int] | None = None,
        page_order: Any = None,
        rule_generation: Any = None,
        max_memory_bytes: int | None = None,
    ) -> ReplayOutcome:
        """Replay a load with the diagnostics rule cache.

        Successful rule outcomes from the original run are reused, so per-item
        rules are not called again for unchanged inputs.  Inputs that were
        *rejected* in the original run are deliberately not cached and are
        evaluated again, which is how a replay either re-proves the rejection
        or shows the repair.

        ``data`` must be the complete page when collection-level rules are
        present; trimming it would change their meaning.  ``rows`` identifies
        affected rows for the outcome record, not a subset to load.
        """
        diagnostics = Diagnostics(
            run_id=None,
            page_order=self.page_order if page_order is None else page_order,
            rule_generation=(
                self.rule_generation if rule_generation is None else rule_generation
            ),
            max_memory_bytes=(
                self.diagnostics.max_memory_bytes
                if max_memory_bytes is None
                else max_memory_bytes
            ),
            rule_cache=self.rule_cache,
            replay=True,
            replay_of=self.run_id,
        )
        forced = set(rows if rows is not None else self.affected_rows())
        return _replay(schema, data, diagnostics=diagnostics, forced_slots=forced)


@dataclass(slots=True)
class ReplayOutcome:
    """Result of :meth:`RunReport.replay`."""

    result: Any
    error: BaseException | None
    report: RunReport
    forced_slots: frozenset[int]

    @property
    def succeeded(self) -> bool:
        return self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "error": None if self.error is None else repr(self.error),
            "forced_slots": sorted(self.forced_slots),
            "report": self.report.to_dict(),
        }


class Diagnostics:
    """Collect bounded diagnostics for one or more ``Schema.load`` runs.

    :param run_id: Optional stable run identifier.  A random one is generated
        per run when omitted.
    :param page_order: Opaque token identifying the page/order of the input.
        ``None`` is also meaningful: it records that page-order evidence was
        absent, rather than inventing one.
    :param rule_generation: Opaque token identifying the rule generation.
    :param max_memory_bytes: Diagnostics memory budget.  Defaults to 64 MiB.
    :param capture_all_writes: Store full value digests/receipts for every
        successful write.  This is convenient for small pages but can exceed
        the budget for large ones; when the budget is exhausted, detail is
        dropped and reported as missing evidence.
    :param rule_cache: Optional shared :class:`RuleCache`.
    :param replay: Internal flag used by :meth:`RunReport.replay`.
    """

    __slots__ = (
        "_current",
        "_failed_rules",
        "_reports",
        "capture_all_writes",
        "max_memory_bytes",
        "page_order",
        "replay",
        "replay_of",
        "rule_cache",
        "rule_generation",
        "run_id",
    )

    def __init__(
        self,
        *,
        run_id: str | None = None,
        page_order: Any = None,
        rule_generation: Any = None,
        max_memory_bytes: int = DEFAULT_MAX_MEMORY_BYTES,
        capture_all_writes: bool = False,
        rule_cache: RuleCache | None = None,
        replay: bool = False,
        replay_of: str | None = None,
    ) -> None:
        if max_memory_bytes <= 0:
            raise ValueError("max_memory_bytes must be positive")
        self.run_id = run_id
        self.page_order = page_order
        self.rule_generation = rule_generation
        self.max_memory_bytes = max_memory_bytes
        self.capture_all_writes = capture_all_writes
        self.rule_cache = (
            rule_cache
            if rule_cache is not None
            else RuleCache(max_bytes=max_memory_bytes)
        )
        self.replay = replay
        self.replay_of = replay_of
        self._reports: list[RunReport] = []
        self._current: RunTrace | None = None
        self._failed_rules: dict[str, set[str]] = {}

    @property
    def report(self) -> RunReport:
        """The most recent run report."""
        if self._current is not None and self._current.status == "running":
            return self._current.build_report()
        if not self._reports:
            raise RuntimeError("No load run has been recorded")
        return self._reports[-1]

    @property
    def reports(self) -> tuple[RunReport, ...]:
        if self._current is not None and self._current.status == "running":
            return (*self._reports, self._current.build_report())
        return tuple(self._reports)

    def begin(self, schema: Any, *, many: bool) -> RunTrace:
        generation = self.rule_generation
        if generation is None:
            generation = _schema_generation(schema)
        trace = RunTrace(
            self,
            schema,
            many=many,
            page_order=self.page_order,
            rule_generation=generation,
            replay=self.replay,
        )
        self._current = trace
        return trace

    def end(self, trace: RunTrace, report: RunReport) -> None:
        if self._current is trace:
            self._current = None
        self._reports.append(report)

    def __repr__(self) -> str:
        return (
            f"<Diagnostics runs={len(self._reports)} "
            f"budget={self.max_memory_bytes // (1024 * 1024)}MiB>"
        )


def _schema_generation(schema: Any) -> str:
    """Derive a stable-enough default rule generation token for a schema."""
    try:
        parts = []
        for name, field_obj in schema.fields.items():
            parts.append(
                (
                    name,
                    type(field_obj).__name__,
                    getattr(field_obj, "data_key", None),
                    getattr(field_obj, "attribute", None),
                    len(getattr(field_obj, "validators", ())),
                )
            )
        hooks = []
        for tag, entries in schema._hooks.items():
            for attr_name, many, _kwargs in entries:
                hooks.append((tag, attr_name, many))
        return digest_value((schema.__class__.__name__, parts, hooks))
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive
        return schema.__class__.__name__


def _replay(
    schema: Any,
    data: Any,
    *,
    diagnostics: Diagnostics,
    forced_slots: set[int],
) -> ReplayOutcome:
    result = None
    error: BaseException | None = None
    try:
        result = schema.load(data, diagnostics=diagnostics)
    except ValidationError as exc:
        error = exc
        result = exc.valid_data
    except BaseException as exc:  # noqa: BLE001 - surface process exits and errors
        error = exc
    report = diagnostics.report
    return ReplayOutcome(
        result=result,
        error=error,
        report=report,
        forced_slots=frozenset(forced_slots),
    )
