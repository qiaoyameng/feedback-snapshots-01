"""旧兼容工具的行为模拟器（只读校验用）。

旧工具把每个物理行读作一条 ``原件号|整数金额|备注``：

* 按物理行切分（LF；兼容 CRLF 行尾时去掉行尾 CR）；
* 竖线是固定分隔符，每行必须恰好三个字段；
* 备注没有续行或转义语义，所以备注里的真实换行会制造额外物理行。

本模块用于证明正式兼容成品“可直接导回”，以及带换行材料为何失败。
"""

from __future__ import annotations

from dataclasses import dataclass


class LegacyImportError(ValueError):
    """旧工具无法把文本导回为一条条记录。"""


@dataclass(frozen=True)
class LegacyRecord:
    line_number: int
    original_id: str
    amount: int
    note: str


def split_physical_lines(text: str) -> list[tuple[int, str]]:
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    return [(line_number, line.rstrip("\r")) for line_number, line in enumerate(raw_lines, start=1)]


def parse_legacy_line(line: str, line_number: int = 1) -> LegacyRecord:
    fields = line.split("|")
    if len(fields) != 3:
        raise LegacyImportError(
            f"第 {line_number} 个物理行应有 3 个以竖线分隔的字段，"
            f"实际得到 {len(fields)} 个字段: {line!r}"
        )
    original_id, amount_text, note = fields
    try:
        amount = int(amount_text)
    except ValueError as exc:
        raise LegacyImportError(
            f"第 {line_number} 个物理行的金额不是整数: {amount_text!r}"
        ) from exc
    return LegacyRecord(
        line_number=line_number,
        original_id=original_id,
        amount=amount,
        note=note,
    )


def read_legacy_text(text: str) -> list[LegacyRecord]:
    """按旧工具语义把整份 UTF-8 文本读回为记录列表。"""

    return [
        parse_legacy_line(line, line_number)
        for line_number, line in split_physical_lines(text)
    ]
