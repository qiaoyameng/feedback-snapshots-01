"""结算源对象与机器端结构化记录（cattrs 序列化）。

机器读口的规范载荷是三个业务字段：原件号、整数金额、备注。
源对象另外携带源修订号，用于判定“同一源对象”以及修订变化后的
证据绑定（内容碰巧相同也不能沿用旧修订的已核记录）。
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import cattrs
from attrs import define

from .contracts import MACHINE_RULE_VERSION, TEXT_CONTRACT_V1


@define(frozen=True)
class SourceItem:
    """签单中的一条源记录。"""

    item_id: str
    amount: int
    note: str
    revision: str

    def validate(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("原件号必须是非空字符串")
        if isinstance(self.amount, bool) or not isinstance(self.amount, int):
            raise ValueError(f"金额必须是整数: {self.amount!r}")
        if not isinstance(self.note, str):
            raise ValueError("备注必须是字符串")
        if not isinstance(self.revision, str) or not self.revision:
            raise ValueError("源修订号必须是非空字符串")

    def to_machine_record(self) -> MachineRecord:
        return MachineRecord(
            record_id=self.item_id,
            amount=self.amount,
            note=self.note,
        )


@define(frozen=True)
class SignatureSheet:
    """一份签单：若干源条目 + 本单声明的两个出口规则版次。"""

    sheet_id: str
    items: tuple[SourceItem, ...]
    machine_rule_version: str = MACHINE_RULE_VERSION
    text_contract_version: str = TEXT_CONTRACT_V1

    def __attrs_post_init__(self) -> None:
        if not self.sheet_id:
            raise ValueError("签单号不能为空")
        seen: set[str] = set()
        for item in self.items:
            item.validate()
            if item.item_id in seen:
                raise ValueError(f"同一签单内原件号重复: {item.item_id}")
            seen.add(item.item_id)

    def to_dict(self) -> dict:
        return {
            "sheet_id": self.sheet_id,
            "machine_rule_version": self.machine_rule_version,
            "text_contract_version": self.text_contract_version,
            "items": [
                {
                    "item_id": item.item_id,
                    "amount": item.amount,
                    "note": item.note,
                    "revision": item.revision,
                }
                for item in self.items
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> SignatureSheet:
        return cls(
            sheet_id=data["sheet_id"],
            items=tuple(
                SourceItem(
                    item_id=row["item_id"],
                    amount=row["amount"],
                    note=row["note"],
                    revision=row["revision"],
                )
                for row in data["items"]
            ),
            machine_rule_version=data.get(
                "machine_rule_version", MACHINE_RULE_VERSION
            ),
            text_contract_version=data.get(
                "text_contract_version", TEXT_CONTRACT_V1
            ),
        )


@define(frozen=True)
class MachineRecord:
    """机器端一条结构化记录：原件号 / 整数金额 / 备注。"""

    record_id: str
    amount: int
    note: str

    def chinese_view(self) -> dict[str, object]:
        return {
            "原件号": self.record_id,
            "整数金额": self.amount,
            "备注": self.note,
        }


def make_machine_converter() -> cattrs.Converter:
    """机器端专用 cattrs 转换器（结构化记录的唯一编解码入口）。"""

    return cattrs.Converter()


def encode_machine_record(
    record: MachineRecord,
    converter: cattrs.Converter | None = None,
) -> bytes:
    conv = converter or make_machine_converter()
    payload = conv.unstructure(record)
    return (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def decode_machine_record(
    data: bytes | str,
    converter: cattrs.Converter | None = None,
) -> MachineRecord:
    conv = converter or make_machine_converter()
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    payload = json.loads(text)
    return conv.structure(payload, MachineRecord)


def encode_machine_bundle(
    records: Sequence[MachineRecord],
    converter: cattrs.Converter | None = None,
) -> bytes:
    conv = converter or make_machine_converter()
    payload = [conv.unstructure(record) for record in records]
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )


def decode_machine_bundle(
    data: bytes | str,
    converter: cattrs.Converter | None = None,
) -> list[MachineRecord]:
    conv = converter or make_machine_converter()
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    payload = json.loads(text)
    if not isinstance(payload, list):
        raise ValueError("机器成品必须是记录数组")
    return [conv.structure(row, MachineRecord) for row in payload]
