"""Event-sourced import and release logic for ticket archives."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping
from typing import Any

from .model import (
    FormKind,
    FormRecord,
    FormStatus,
    ImportResult,
    Occurrence,
    Release,
    ReleaseRow,
    TicketForm,
)
from .render import render_csv, render_rows


class TicketError(Exception):
    """An import or lookup was refused."""


def _release(ledger: _Ledger, version: int, label: str | None = None) -> Release:
    rows = tuple(
        ReleaseRow(
            origin_no=origin_no,
            run_no=data["run_no"],
            measured_value=data["current_value"],
        )
        for origin_no, data in ledger.occurrences.items()
    )
    pending = tuple(
        record for record in ledger.forms if record.status is FormStatus.PENDING
    )
    return Release(
        version=version,
        rows=rows,
        total=sum(row.measured_value for row in rows),
        pending=pending,
        forms=tuple(ledger.forms),
        label=label,
    )


class _Ledger:
    """The replay-only state behind an :class:`Archive`."""

    def __init__(self) -> None:
        self.forms: list[FormRecord] = []
        self.by_no: dict[str, FormRecord] = {}
        self.occurrences: dict[str, dict[str, Any]] = {}

    def rebuild(self) -> None:
        forms_by_no = {record.form_no: record for record in self.forms}
        occurrences: dict[str, dict[str, Any]] = {}
        status: dict[str, tuple[FormStatus, str]] = {}

        for record in self.forms:
            form = record.form
            if form.kind is not FormKind.SOURCE:
                continue
            occurrences[form.origin_no] = {
                "origin_no": form.origin_no,
                "activity": form.activity,
                "run_no": form.run_no,
                "start_batch": form.start_batch,
                "device": form.device,
                "baseline_value": form.value,
                "current_value": form.value,
                "source_form_no": form.form_no,
                "sequence": record.sequence,
                "applied": [],
                "pending": [],
            }
            status[form.form_no] = (FormStatus.APPLIED, "")

        cancelled: set[str] = set()
        for record in self.forms:
            form = record.form
            if form.kind is not FormKind.CANCELLATION:
                continue
            target = forms_by_no.get(form.cancels)
            if target is None:
                status[form.form_no] = (
                    FormStatus.PENDING,
                    f"撤销对象 {form.cancels} 尚未收到",
                )
                continue
            if target.form.kind is FormKind.SOURCE:
                status[form.form_no] = (
                    FormStatus.PENDING,
                    f"{form.cancels} 是原始发生票，不能撤销",
                )
                continue
            status[form.form_no] = (FormStatus.APPLIED, "")
            cancelled.add(form.cancels)

        # Import order is event order, so later forms may settle earlier ones.
        # Loop until no further cancellation or correction can be applied.
        changed = True
        while changed:
            changed = False
            for record in self.forms:
                form = record.form
                if form.kind is not FormKind.CANCELLATION:
                    continue
                if status[form.form_no][0] is not FormStatus.PENDING:
                    continue
                target = forms_by_no.get(form.cancels)
                if target is None or target.form.kind is FormKind.SOURCE:
                    continue
                status[form.form_no] = (FormStatus.APPLIED, "")
                cancelled.add(form.cancels)
                changed = True

        for record in self.forms:
            form = record.form
            if form.kind not in (FormKind.CORRECTION, FormKind.SUPPLEMENT):
                continue

            if form.form_no in cancelled:
                status[form.form_no] = (
                    FormStatus.CANCELLED,
                    f"已被 {self._canceller(form.form_no)} 撤销",
                )
                continue

            if len(form.targets) != 1:
                if not form.targets:
                    reason = "未指向任何发生"
                else:
                    reason = (
                        f"同时引用 {len(form.targets)} 次发生"
                        f"（{', '.join(form.targets)}），只允许改一处"
                    )
                status[form.form_no] = (FormStatus.PENDING, reason)
                for target in form.targets:
                    if target in occurrences:
                        occurrences[target]["pending"].append(record)
                continue

            target = form.targets[0]
            source = occurrences.get(target)
            if source is None:
                status[form.form_no] = (
                    FormStatus.PENDING,
                    f"所指发生 {target} 尚未收到",
                )
                continue

            if (
                form.kind is FormKind.CORRECTION
                and form.expected_value is not None
                and form.expected_value != source["current_value"]
            ):
                status[form.form_no] = (
                    FormStatus.PENDING,
                    f"预期原值 {form.expected_value} 与发生 {target} 的当前值"
                    f" {source['current_value']} 不符",
                )
                source["pending"].append(record)
                continue

            status[form.form_no] = (FormStatus.APPLIED, "")
            source["applied"].append(record)
            source["current_value"] = form.value

        for record in self.forms:
            if record.form.form_no in status:
                continue
            status[record.form.form_no] = (FormStatus.PENDING, "未绑定到发生")

        updated = [
            FormRecord(
                form=record.form,
                status=status[record.form.form_no][0],
                reason=status[record.form.form_no][1],
                sequence=record.sequence,
            )
            for record in self.forms
        ]
        self.forms = updated
        self.by_no = {record.form.form_no: record for record in updated}
        self.occurrences = occurrences
        for data in self.occurrences.values():
            data["applied"] = tuple(data["applied"])
            data["pending"] = tuple(data["pending"])

    def _canceller(self, form_no: str) -> str:
        for record in self.forms:
            if (
                record.form.kind is FormKind.CANCELLATION
                and record.form.cancels == form_no
            ):
                return record.form.form_no
        return "?"


def _occurrence(origin_no: str, data: Mapping[str, Any], ledger: _Ledger) -> Occurrence:
    source_form_no = data["source_form_no"]
    related_form_nos = {source_form_no}
    for record in ledger.forms:
        if origin_no in record.form.targets:
            related_form_nos.add(record.form_no)

    # A cancellation may arrive before the form it cancels, so link it with a
    # fixed point instead of relying on import order.
    changed = True
    while changed:
        changed = False
        for record in ledger.forms:
            if (
                record.form.kind is FormKind.CANCELLATION
                and record.form.cancels in related_form_nos
                and record.form_no not in related_form_nos
            ):
                related_form_nos.add(record.form_no)
                changed = True

    forms = [
        record
        for record in ledger.forms
        if record.form_no in related_form_nos or origin_no in record.form.targets
    ]

    return Occurrence(
        origin_no=origin_no,
        activity=data["activity"],
        run_no=data["run_no"],
        start_batch=data["start_batch"],
        device=data["device"],
        baseline_value=data["baseline_value"],
        current_value=data["current_value"],
        source_form_no=source_form_no,
        forms=tuple(forms),
    )


class Archive:
    """An ordered archive of imported forms and immutable releases.

    Import order is the event order.  Re-importing exactly the same form is a
    duplicate and keeps the first import's place; reusing an original return
    ticket number for different content is an error, because those numbers are
    the audit spine.
    """

    def __init__(self) -> None:
        self._ledger = _Ledger()
        self._releases: list[Release] = []
        self._version = 0

    # ------------------------------------------------------------------ import

    def import_form(self, form: TicketForm | Mapping[str, Any]) -> ImportResult:
        if not isinstance(form, TicketForm):
            form = TicketForm.from_mapping(form)
        form.validate()

        existing = self._ledger.by_no.get(form.form_no)
        if existing is not None:
            if existing.form.payload() == form.payload():
                return ImportResult(
                    form_no=form.form_no,
                    status=existing.status,
                    reason="重复来票，保留首次导入",
                    duplicate=True,
                )
            raise TicketError(f"原回条编号 {form.form_no} 已用于另一笔来票，不能重用")

        if form.kind is FormKind.SOURCE and form.origin_no in self._ledger.occurrences:
            raise TicketError(f"原回条编号 {form.origin_no} 已属于另一次发生，不能重用")

        sequence = (
            max((record.sequence for record in self._ledger.forms), default=-1) + 1
        )
        self._ledger.forms.append(
            FormRecord(
                form=form, status=FormStatus.PENDING, reason="待重放", sequence=sequence
            )
        )
        self._ledger.rebuild()

        final = self._ledger.by_no[form.form_no]
        return ImportResult(
            form_no=form.form_no,
            status=final.status,
            reason=final.reason,
            created_occurrence=(
                form.origin_no if form.kind is FormKind.SOURCE else None
            ),
        )

    def import_many(
        self, forms: Iterable[TicketForm | Mapping[str, Any]]
    ) -> list[ImportResult]:
        return [self.import_form(form) for form in forms]

    def import_mapping(self, data: Mapping[str, Any]) -> ImportResult:
        return self.import_form(TicketForm.from_mapping(data))

    def import_csv(self, text: str) -> list[ImportResult]:
        """Import a CSV with a header row; Chinese or English headers work."""

        reader = csv.DictReader(io.StringIO(text))
        return [self.import_form(TicketForm.from_mapping(row)) for row in reader]

    # ------------------------------------------------------------------- reads

    def occurrence(self, origin_no: str) -> Occurrence:
        try:
            data = self._ledger.occurrences[origin_no]
        except KeyError as exc:
            raise TicketError(f"找不到发生 {origin_no}") from exc
        return _occurrence(origin_no, data, self._ledger)

    def occurrences(self) -> tuple[Occurrence, ...]:
        return tuple(
            _occurrence(origin_no, data, self._ledger)
            for origin_no, data in sorted(
                self._ledger.occurrences.items(), key=lambda item: item[1]["sequence"]
            )
        )

    def find(
        self,
        *,
        activity: str | None = None,
        run_no: int | str | None = None,
        origin_no: str | None = None,
        start_batch: str | None = None,
        device: str | None = None,
    ) -> tuple[Occurrence, ...]:
        """Find every physical occurrence matching explicit attributes.

        Activity name plus run number is deliberately *not* treated as a
        unique key: it returns every matching occurrence so callers cannot
        silently collapse two devices into one row.
        """

        matches: list[Occurrence] = []
        for occurrence in self.occurrences():
            if origin_no is not None and occurrence.origin_no != origin_no:
                continue
            if activity is not None and occurrence.activity != activity:
                continue
            if run_no is not None and str(occurrence.run_no) != str(run_no):
                continue
            if start_batch is not None and occurrence.start_batch != start_batch:
                continue
            if device is not None and occurrence.device != device:
                continue
            matches.append(occurrence)
        return tuple(matches)

    def form(self, form_no: str) -> FormRecord:
        try:
            return self._ledger.by_no[form_no]
        except KeyError as exc:
            raise TicketError(f"找不到表单 {form_no}") from exc

    # ---------------------------------------------------------------- releases

    def release(self, label: str | None = None) -> Release:
        self._version += 1
        release = _release(self._ledger, self._version, label)
        self._releases.append(release)
        return release

    def releases(self) -> tuple[Release, ...]:
        return tuple(self._releases)

    def current(self) -> Release:
        """The current read without creating a new version."""

        return _release(self._ledger, self._version)

    def release_at(self, version: int) -> Release:
        for release in self._releases:
            if release.version == version:
                return release
        raise TicketError(f"找不到版本 {version}")

    # ----------------------------------------------------------------- exports

    def to_rows(self, labels: str = "en") -> list[dict[str, Any]]:
        return render_rows(self.current(), labels=labels)

    def to_csv(self, labels: str = "zh") -> str:
        return render_csv(self.current(), labels=labels)
