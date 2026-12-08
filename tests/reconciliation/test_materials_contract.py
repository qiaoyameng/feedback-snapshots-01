"""The two materials satisfy verifiable marshmallow usage contracts."""

from __future__ import annotations

import pytest

from reconcile.errors import ContractError
from reconcile.materials import (
    board_fragment_rows,
    correction_fragment_rows,
    dump_board,
    dump_correction,
    parse_board,
    parse_correction,
)
from tests.reconciliation.conftest import VISIBLE


def test_board_and_correction_show_identical_fragment(images):
    board, correction = images
    assert board_fragment_rows(board) == correction_fragment_rows(correction)
    assert len(board_fragment_rows(board)) == len(VISIBLE)


def test_only_correction_carries_origin_version_and_editable_range(images):
    board, correction = images
    assert not hasattr(board, "origin_version")
    assert correction.origin_version == 1
    line = correction.items[0]
    assert line.min_balance <= line.new_balance <= line.max_balance
    assert not hasattr(board.items[0], "new_balance")


def test_board_contract_round_trips(images):
    board, _ = images
    payload = dump_board(board)
    assert parse_board(payload) == board


def test_correction_contract_round_trips(images):
    _, correction = images
    payload = dump_correction(correction)
    assert parse_correction(payload) == correction


def test_board_contract_rejects_unknown_field(images):
    board, _ = images
    payload = dump_board(board)
    payload["unexpected"] = 1
    with pytest.raises(ContractError):
        parse_board(payload)


def test_correction_contract_rejects_unknown_field(images):
    _, correction = images
    payload = dump_correction(correction)
    payload["items"][0]["shadow"] = True
    with pytest.raises(ContractError):
        parse_correction(payload)


def test_correction_contract_rejects_value_outside_editable_range(images):
    _, correction = images
    payload = dump_correction(correction)
    line = payload["items"][0]
    line["new_balance"] = line["max_balance"] + 1
    with pytest.raises(ContractError):
        parse_correction(payload)


def test_correction_contract_rejects_future_origin_version(images):
    _, correction = images
    payload = dump_correction(correction)
    payload["origin_version"] = payload["snapshot_version"] + 1
    with pytest.raises(ContractError):
        parse_correction(payload)


def test_board_contract_rejects_wrong_type(images):
    board, _ = images
    payload = dump_board(board)
    payload["snapshot_version"] = "one"
    with pytest.raises(ContractError):
        parse_board(payload)
