"""出口规则与兼容文本合同（带版次）。

规则版次是缓存与复用判定的一部分：同一源对象、同一出口规则版次的
出件才允许复用；合同版次改变后，旧文本出件不能充作新合同的输出。
"""

from __future__ import annotations

from dataclasses import dataclass

MACHINE_RULE_VERSION = "machine-record-v1"

#: 旧工具兼容合同第一版：每行 ``原件号|整数金额|备注``，LF 分隔，无尾换行。
TEXT_CONTRACT_V1 = "legacy-line-v1"

#: 兼容合同第二版：物理行语法不变（旧工具仍可直接导回），
#: 仅约定文件以最终换行结束。版次不同，文本出件必须按新合同重新产生。
TEXT_CONTRACT_V2 = "legacy-line-v2"


class ContractError(ValueError):
    """出口合同本身无法满足。"""

    code = "contract_error"


class FieldNotExportable(ContractError):
    """字段内容无法落入 ``原件号|整数金额|备注`` 的物理行语法。

    旧工具把每个物理行读作一条记录，竖线固定分隔，备注没有续行或
    转义语义，因此备注/原件号中的换行或竖线都会使该条兼容导出失败。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str,
        value: str,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.field = field
        self.value = value


@dataclass(frozen=True)
class TextContract:
    """一份兼容文本合同的不可变规则。"""

    version: str
    line_ending: str = "\n"
    trailing_newline: bool = False
    grammar: str = "原件号|整数金额|备注（每物理行一条，UTF-8）"

    def encode_line(self, original_id: str, amount: int, note: str) -> str:
        if not isinstance(original_id, str) or not original_id:
            raise FieldNotExportable(
                "empty_original_id",
                "原件号必须是非空字符串",
                field="original_id",
                value=repr(original_id),
            )
        if "|" in original_id:
            raise FieldNotExportable(
                "pipe_in_original_id",
                "原件号不得包含固定分隔符竖线",
                field="original_id",
                value=original_id,
            )
        if "\n" in original_id or "\r" in original_id:
            raise FieldNotExportable(
                "line_break_in_original_id",
                "原件号不得包含物理行换行",
                field="original_id",
                value=repr(original_id),
            )
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise FieldNotExportable(
                "amount_not_integer",
                "金额必须是整数",
                field="amount",
                value=repr(amount),
            )
        if not isinstance(note, str):
            raise FieldNotExportable(
                "note_not_string",
                "备注必须是字符串",
                field="note",
                value=repr(note),
            )
        if "|" in note:
            raise FieldNotExportable(
                "pipe_in_note",
                "备注不得包含固定分隔符竖线（无转义语义）",
                field="note",
                value=note,
            )
        if "\n" in note or "\r" in note:
            raise FieldNotExportable(
                "newline_in_note",
                "备注包含实际换行；旧工具按物理行读数且备注无续行/转义，"
                "该条无法按兼容合同导出",
                field="note",
                value=note,
            )
        return f"{original_id}|{amount:d}|{note}"

    def render_document(self, lines: list[str]) -> str:
        document = self.line_ending.join(lines)
        if self.trailing_newline and lines:
            document += self.line_ending
        return document


TEXT_CONTRACTS: dict[str, TextContract] = {
    TEXT_CONTRACT_V1: TextContract(
        version=TEXT_CONTRACT_V1,
        trailing_newline=False,
    ),
    TEXT_CONTRACT_V2: TextContract(
        version=TEXT_CONTRACT_V2,
        trailing_newline=True,
    ),
}


def get_text_contract(version: str) -> TextContract:
    try:
        return TEXT_CONTRACTS[version]
    except KeyError as exc:
        raise ContractError(f"未知兼容合同版次: {version!r}") from exc
