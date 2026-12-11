"""End-to-end walkthrough of the two inbound ticket batches.

Run with::

    python -m ticket_archive.demo

It prints the released three-column reads after each material event, then
shows the audit trail for the replaced and cancelled forms.
"""

# ruff: noqa: T201

from __future__ import annotations

from .archive import Archive
from .model import TicketForm


def _source(form_no, origin_no, value, **kwargs):
    return TicketForm(
        form_no=form_no, kind="source", origin_no=origin_no, value=value, **kwargs
    )


def batch_one() -> Archive:
    archive = Archive()
    archive.import_many(
        [
            _source("T-1", "A-1", 4, activity="活动甲", run_no=17, device="旧设备"),
            _source("T-2", "B-1", 6, activity="活动甲", run_no=17, device="新设备"),
            _source("T-3", "C-1", 3, activity="活动甲", run_no=17, device="独立设备"),
        ]
    )
    archive.import_form(
        TicketForm(
            form_no="K-1",
            kind="correction",
            origin_no="A-1",
            value=5,
            note="表单指向旧设备那一次",
        )
    )
    return archive


def batch_two() -> Archive:
    archive = Archive()
    archive.import_many(
        [
            _source("T-1", "A-1", 4, activity="复位活动", run_no=9, start_batch="批前"),
            _source("T-2", "B-1", 6, activity="复位活动", run_no=9, start_batch="批后"),
            _source("T-3", "C-1", 3, activity="独立活动", run_no=9),
        ]
    )
    archive.import_form(
        TicketForm(form_no="K-5", kind="correction", targets=("A-1", "B-1"), value=5)
    )
    archive.release("K-5 待核")
    archive.import_form(
        TicketForm(form_no="F-1", kind="supplement", origin_no="A-1", value=5)
    )
    archive.release("补证 F-1 生效")
    archive.import_form(TicketForm(form_no="X-1", kind="cancellation", cancels="F-1"))
    archive.release("F-1 正式撤销")
    archive.import_form(
        TicketForm(form_no="F-1", kind="supplement", origin_no="A-1", value=5)
    )
    archive.import_form(
        TicketForm(form_no="K-5", kind="correction", targets=("A-1", "B-1"), value=5)
    )
    archive.release("迟到重送")
    return archive


def _print_release(archive: Archive) -> None:
    for release in archive.releases():
        rows = ", ".join(
            f"{row.origin_no}/{row.run_no}={row.measured_value}" for row in release.rows
        )
        pending = ", ".join(release.pending_form_nos) or "无"
        print(
            f"v{release.version} {release.label}: {rows} | "
            f"合计 {release.total} | 待核 {pending}"
        )


def main() -> None:
    print("== 第一批：设备换代 ==")
    first = batch_one()
    _print_release(first)
    same_run = first.find(activity="活动甲", run_no=17)
    print(
        "按活动名+测次号可匹配到:",
        ", ".join(f"{item.origin_no}({item.device})" for item in same_run),
    )
    print("旧设备发生:", first.occurrence("A-1"))
    print("新设备发生:", first.occurrence("B-1"))
    print()
    print("== 第二批：复位批号、歧义校订、补证与撤销 ==")
    second = batch_two()
    _print_release(second)
    current = second.current()
    print(
        "现行:",
        [(row.origin_no, row.measured_value) for row in current.rows],
        "合计",
        current.total,
        "待核",
        current.pending_form_nos,
    )
    for form_no in ("K-5", "F-1", "X-1"):
        record = second.form(form_no)
        print(
            f"{form_no}: {record.form.kind.value} {record.status.value}"
            f" ({record.reason})"
        )
    print()
    print("== 当前归档（三列）==")
    print(second.to_csv(labels="zh"), end="")


if __name__ == "__main__":
    main()
