"""The two materials and their verifiable usage contracts.

Both materials describe the *same* order fragment. Only the correction
material carries the original record version and the editable range of a
line; the board material is a read-only view by construction.

The marshmallow schemas below are the usage contract: every field name and
type is checked on load, unknown fields are rejected and every payload can be
round-tripped through ``dump``/``load``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from marshmallow import (
    RAISE,
    Schema,
    ValidationError,
    fields,
    post_load,
    validates_schema,
)
from reconcile.errors import ContractError

if TYPE_CHECKING:
    from datetime import datetime

FragmentRow = tuple[int, str, int]


@dataclass(frozen=True)
class ItemFragment:
    """One visible line of the shared order fragment."""

    item_id: str
    line_no: int
    balance: int


@dataclass(frozen=True)
class BoardMaterial:
    """Kanban image: the fragment without any origin or editable scope."""

    order_id: str
    snapshot_version: int
    captured_at: datetime
    items: tuple[ItemFragment, ...]


@dataclass(frozen=True)
class CorrectionLine:
    """One line of the correction image.

    ``balance`` is the balance visible on both images. ``new_balance`` is the
    requested write-back. ``origin_item_token`` identifies the exact
    incarnation of the item the correction was drawn against, so a
    delete-and-rebuild of an item with the same id cannot be mistaken for it.
    """

    item_id: str
    line_no: int
    balance: int
    new_balance: int
    origin_item_token: str
    min_balance: int
    max_balance: int


@dataclass(frozen=True)
class CorrectionMaterial:
    """Supplemental bill image: fragment plus origin version and edit scope."""

    correction_id: str
    order_id: str
    snapshot_version: int
    origin_version: int
    captured_at: datetime
    items: tuple[CorrectionLine, ...]


class ItemFragmentSchema(Schema):
    class Meta:
        unknown = RAISE

    item_id = fields.String(required=True)
    line_no = fields.Integer(required=True, validate=lambda value: value >= 0)
    balance = fields.Integer(required=True)

    @post_load
    def _build(self, data: dict, **_: object) -> ItemFragment:
        return ItemFragment(**data)


class BoardMaterialSchema(Schema):
    class Meta:
        unknown = RAISE

    order_id = fields.String(required=True)
    snapshot_version = fields.Integer(required=True, validate=lambda value: value >= 0)
    captured_at = fields.DateTime(required=True)
    items = fields.List(fields.Nested(ItemFragmentSchema), required=True)

    @post_load
    def _build(self, data: dict, **_: object) -> BoardMaterial:
        return BoardMaterial(
            order_id=data["order_id"],
            snapshot_version=data["snapshot_version"],
            captured_at=data["captured_at"],
            items=tuple(data["items"]),
        )


class CorrectionLineSchema(Schema):
    class Meta:
        unknown = RAISE

    item_id = fields.String(required=True)
    line_no = fields.Integer(required=True, validate=lambda value: value >= 0)
    balance = fields.Integer(required=True)
    new_balance = fields.Integer(required=True)
    origin_item_token = fields.String(required=True)
    min_balance = fields.Integer(required=True)
    max_balance = fields.Integer(required=True)

    @validates_schema
    def _check_range(self, data: dict, **_: object) -> None:
        if data["min_balance"] > data["max_balance"]:
            raise ValidationError(
                {"max_balance": ["must be greater than or equal to min_balance"]}
            )
        if not data["min_balance"] <= data["new_balance"] <= data["max_balance"]:
            raise ValidationError(
                {"new_balance": ["must stay within the editable range"]}
            )

    @post_load
    def _build(self, data: dict, **_: object) -> CorrectionLine:
        return CorrectionLine(**data)


class CorrectionMaterialSchema(Schema):
    class Meta:
        unknown = RAISE

    correction_id = fields.String(required=True)
    order_id = fields.String(required=True)
    snapshot_version = fields.Integer(required=True, validate=lambda value: value >= 0)
    origin_version = fields.Integer(required=True, validate=lambda value: value >= 0)
    captured_at = fields.DateTime(required=True)
    items = fields.List(fields.Nested(CorrectionLineSchema), required=True)

    @validates_schema
    def _check_versions(self, data: dict, **_: object) -> None:
        if data["origin_version"] > data["snapshot_version"]:
            raise ValidationError(
                {"origin_version": ["cannot be newer than the snapshot version"]}
            )

    @post_load
    def _build(self, data: dict, **_: object) -> CorrectionMaterial:
        return CorrectionMaterial(
            correction_id=data["correction_id"],
            order_id=data["order_id"],
            snapshot_version=data["snapshot_version"],
            origin_version=data["origin_version"],
            captured_at=data["captured_at"],
            items=tuple(data["items"]),
        )


_BOARD_SCHEMA = BoardMaterialSchema()
_CORRECTION_SCHEMA = CorrectionMaterialSchema()


def parse_board(payload: dict) -> BoardMaterial:
    """Parse a kanban payload under its strict contract."""
    try:
        return _BOARD_SCHEMA.load(payload)
    except ValidationError as exc:
        raise ContractError(f"board material rejected: {exc.messages}") from exc


def parse_correction(payload: dict) -> CorrectionMaterial:
    """Parse a supplemental-bill payload under its strict contract."""
    try:
        return _CORRECTION_SCHEMA.load(payload)
    except ValidationError as exc:
        raise ContractError(f"correction material rejected: {exc.messages}") from exc


def dump_board(material: BoardMaterial) -> dict:
    return _BOARD_SCHEMA.dump(material)


def dump_correction(material: CorrectionMaterial) -> dict:
    return _CORRECTION_SCHEMA.dump(material)


def board_fragment_rows(material: BoardMaterial) -> tuple[FragmentRow, ...]:
    """Canonical rendering of the shared fragment from a board image."""
    return tuple(
        (line.line_no, line.item_id, line.balance)
        for line in sorted(material.items, key=lambda item: item.line_no)
    )


def correction_fragment_rows(material: CorrectionMaterial) -> tuple[FragmentRow, ...]:
    """Canonical rendering of the shared fragment from a correction image."""
    return tuple(
        (line.line_no, line.item_id, line.balance)
        for line in sorted(material.items, key=lambda item: item.line_no)
    )
