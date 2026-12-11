"""Immutable value objects for the ticket archive."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from .render import render_csv, render_rows


class FormKind(str, Enum):
    """What a received form asserts."""

    SOURCE = "source"
    CORRECTION = "correction"
    SUPPLEMENT = "supplement"
    CANCELLATION = "cancellation"


class FormStatus(str, Enum):
    """The state of a form in the current archive replay."""

    APPLIED = "applied"
    PENDING = "pending"
    CANCELLED = "cancelled"
    DUPLICATE = "duplicate"


_KIND_ALIASES = {
    "source": FormKind.SOURCE,
    "ticket": FormKind.SOURCE,
    "来票": FormKind.SOURCE,
    "原始票": FormKind.SOURCE,
    "源票": FormKind.SOURCE,
    "correction": FormKind.CORRECTION,
    "correct": FormKind.CORRECTION,
    "校订": FormKind.CORRECTION,
    "更正": FormKind.CORRECTION,
    "修订": FormKind.CORRECTION,
    "supplement": FormKind.SUPPLEMENT,
    "supplementary": FormKind.SUPPLEMENT,
    "补证": FormKind.SUPPLEMENT,
    "补充": FormKind.SUPPLEMENT,
    "补票": FormKind.SUPPLEMENT,
    "cancellation": FormKind.CANCELLATION,
    "cancel": FormKind.CANCELLATION,
    "revocation": FormKind.CANCELLATION,
    "撤销": FormKind.CANCELLATION,
    "作废": FormKind.CANCELLATION,
}


def coerce_kind(value: FormKind | str) -> FormKind:
    """Accept an English value, a Chinese label, or a :class:`FormKind`."""

    if isinstance(value, FormKind):
        return value
    try:
        return _KIND_ALIASES[value.strip().lower()]
    except (AttributeError, KeyError) as exc:
        raise ValueError(f"unknown form kind: {value!r}") from exc


def _pick(data: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data:
            return data[key]
    return default


def _as_targets(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(
            part.strip() for part in value.replace("|", ";").split(";") if part.strip()
        )
    return tuple(str(item) for item in value)


def _as_number(value: Any) -> int | float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        return float(text)


def _as_run_no(value: Any) -> int | str | None:
    number = _as_number(value)
    return value if number is None else number


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class TicketForm:
    """One received ticket form.

    ``origin_no`` is the occurrence identity for a source ticket.  For a
    correction or supplement it is accepted as a convenience spelling of the
    single target occurrence.  Corrections use ``targets`` because a malformed
    form can cite more than one occurrence; such a form must stay pending
    instead of being guessed onto one occurrence.
    """

    form_no: str
    kind: FormKind
    origin_no: str | None = None
    activity: str | None = None
    run_no: int | str | None = None
    start_batch: str | None = None
    device: str | None = None
    value: int | float | None = None
    targets: tuple[str, ...] = ()
    cancels: str | None = None
    expected_value: int | float | None = None
    revision: int = 1
    note: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", coerce_kind(self.kind))
        object.__setattr__(self, "form_no", _text(self.form_no) or "")
        object.__setattr__(self, "origin_no", _text(self.origin_no))
        object.__setattr__(self, "activity", _text(self.activity))
        object.__setattr__(self, "start_batch", _text(self.start_batch))
        object.__setattr__(self, "device", _text(self.device))
        object.__setattr__(self, "cancels", _text(self.cancels))
        object.__setattr__(self, "run_no", _as_run_no(self.run_no))
        object.__setattr__(self, "value", _as_number(self.value))
        object.__setattr__(self, "expected_value", _as_number(self.expected_value))
        object.__setattr__(
            self,
            "targets",
            tuple(
                target for target in (_text(item) for item in self.targets) if target
            ),
        )
        if self.kind is FormKind.SOURCE and self.origin_no is None:
            object.__setattr__(self, "origin_no", self.form_no)
        if (
            self.kind in (FormKind.CORRECTION, FormKind.SUPPLEMENT)
            and not self.targets
            and self.origin_no is not None
        ):
            object.__setattr__(self, "targets", (self.origin_no,))
        if self.kind is FormKind.CANCELLATION and self.cancels is None and self.targets:
            object.__setattr__(self, "cancels", self.targets[0])

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> TicketForm:
        """Build a form from an English or Chinese JSON/CSV-style mapping."""

        kind = coerce_kind(_pick(data, "kind", "type", "类型", "表单类型"))
        targets = _as_targets(
            _pick(data, "targets", "target", "目标", "目标原票号", "target_origin_nos")
        )
        origin_no = _pick(data, "origin_no", "原票号", "回条编号", "原回条编号")
        value = _pick(data, "value", "measured_value", "测量值", "读数")
        expected = _pick(data, "expected_value", "原值", "修改前值", "before")
        cancels = _pick(data, "cancels", "cancels_form_no", "撤销表单", "撤销")
        if kind is FormKind.CANCELLATION and cancels is None and targets:
            cancels = targets[0]

        return cls(
            form_no=str(
                _pick(data, "form_no", "form", "表单号", "票号", "编号", default="")
            ),
            kind=kind,
            origin_no=None if origin_no is None else str(origin_no),
            activity=_pick(data, "activity", "活动名", "项目"),
            run_no=_pick(data, "run_no", "测次号", "测次"),
            start_batch=_pick(data, "start_batch", "启动批号", "批号"),
            device=_pick(data, "device", "设备", "设备代次"),
            value=value,
            targets=targets,
            cancels=None if cancels is None else str(cancels),
            expected_value=expected,
            revision=int(_pick(data, "revision", "版本", default=1) or 1),
            note=str(_pick(data, "note", "备注", default="") or ""),
            extra={
                key: item
                for key, item in data.items()
                if key
                not in {
                    "form_no",
                    "form",
                    "表单号",
                    "票号",
                    "编号",
                    "kind",
                    "type",
                    "类型",
                    "表单类型",
                    "origin_no",
                    "原票号",
                    "回条编号",
                    "原回条编号",
                    "activity",
                    "活动名",
                    "项目",
                    "run_no",
                    "测次号",
                    "测次",
                    "start_batch",
                    "启动批号",
                    "批号",
                    "device",
                    "设备",
                    "设备代次",
                    "value",
                    "measured_value",
                    "测量值",
                    "读数",
                    "targets",
                    "target",
                    "目标",
                    "目标原票号",
                    "target_origin_nos",
                    "cancels",
                    "cancels_form_no",
                    "撤销表单",
                    "撤销",
                    "expected_value",
                    "原值",
                    "修改前值",
                    "before",
                    "revision",
                    "版本",
                    "note",
                    "备注",
                }
            },
        )

    def validate(self) -> None:
        """Raise :class:`ValueError` if the form cannot be interpreted."""

        if not self.form_no:
            raise ValueError("form_no is required")
        if self.kind is FormKind.SOURCE:
            if not self.origin_no:
                raise ValueError("source form needs an origin_no")
            if self.run_no is None:
                raise ValueError("source form needs a run_no")
            if self.value is None:
                raise ValueError("source form needs a value")
        elif self.kind in (FormKind.CORRECTION, FormKind.SUPPLEMENT):
            if self.value is None:
                raise ValueError(f"{self.kind.value} form needs a value")
        elif self.kind is FormKind.CANCELLATION and not self.cancels:
            raise ValueError("cancellation form needs the form_no it cancels")

    def payload(self) -> tuple[Any, ...]:
        """Content used to distinguish resends from conflicting reuse."""

        return (
            self.kind,
            self.origin_no,
            self.activity,
            self.run_no,
            self.start_batch,
            self.device,
            self.value,
            self.targets,
            self.cancels,
            self.expected_value,
            self.revision,
            self.note,
        )

    def source_identity(self) -> tuple[Any, ...]:
        """The immutable facts belonging to a source occurrence."""

        return (self.activity, self.run_no, self.start_batch, self.device, self.value)


@dataclass(frozen=True)
class FormRecord:
    """A form together with its state at one point in time."""

    form: TicketForm
    status: FormStatus
    reason: str = ""
    sequence: int = 0

    @property
    def form_no(self) -> str:
        return self.form.form_no

    @property
    def kind(self) -> FormKind:
        return self.form.kind


@dataclass(frozen=True)
class Occurrence:
    """One physical measurement occurrence.

    ``baseline_value`` is always what the original ticket said.  It remains
    available even after a correction replaces ``current_value``.
    """

    origin_no: str
    activity: str | None
    run_no: int | str | None
    start_batch: str | None
    device: str | None
    baseline_value: int | float
    current_value: int | float
    source_form_no: str
    forms: tuple[FormRecord, ...] = ()


@dataclass(frozen=True)
class ReleaseRow:
    """One row of a released archive read, exactly the three agreed columns."""

    origin_no: str
    run_no: int | str | None
    measured_value: int | float


@dataclass(frozen=True)
class Release:
    """An immutable snapshot of the effective ledger."""

    version: int
    rows: tuple[ReleaseRow, ...]
    total: int | float
    pending: tuple[FormRecord, ...]
    forms: tuple[FormRecord, ...]
    label: str | None = None

    @property
    def released_total(self) -> int | float:
        return self.total

    @property
    def pending_form_nos(self) -> tuple[str, ...]:
        return tuple(record.form_no for record in self.pending)

    def form_record(self, form_no: str) -> FormRecord | None:
        for record in self.forms:
            if record.form_no == form_no:
                return record
        return None

    def form_status(self, form_no: str) -> FormStatus | None:
        record = self.form_record(form_no)
        return None if record is None else record.status

    def to_rows(self, labels: str = "en") -> list[dict[str, Any]]:
        return render_rows(self, labels=labels)

    def to_csv(self, labels: str = "zh") -> str:
        return render_csv(self, labels=labels)


@dataclass(frozen=True)
class ImportResult:
    """The outcome of one import attempt."""

    form_no: str
    status: FormStatus
    reason: str = ""
    duplicate: bool = False
    created_occurrence: str | None = None
