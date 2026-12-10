# Copyright 2008-2026 pydicom authors. See LICENSE file for details.
"""Tests for the calibration archive and delivery workflow."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from pydicom.calibration import (
    ApprovedInterval,
    CalibrationError,
    CalibrationGroup,
    TerminalProfile,
    archive_dataset,
    deliver_group,
    deliver_groups,
    evaluate,
    load_archive,
    solve_common_pair,
)
from pydicom.dataset import Dataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

D = Decimal
Interval = ApprovedInterval


def make_dataset(values):
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    ds.SOPInstanceUID = generate_uid()
    ds.Manufacturer = "FICTIONAL DEVICES"
    ds.add_new(0x00191001, "LO", "BENCH^CALIBRATION")
    ds.add_new(0x00191002, "DS", values)
    return ds


class TestEvaluate:
    """Per-coefficient tolerance and pairwise interval evaluation."""

    def test_leading_space_and_exponent_are_readable(self):
        result = evaluate(
            ["  1.2300e2", "1.20e0"],
            ["0.2", "0.01"],
            [Interval("119", "123", "1.19", "1.23")],
        )
        assert result.ok
        assert result.approved_pair == (D("123.00"), D("1.20"))
        assert [c.text for c in result.coefficients] == ["  1.2300e2", "1.20e0"]

    def test_explicit_empty_and_zero_are_distinguishable(self):
        zero = Dataset()
        zero.add_new(0x00191003, "DS", ["0"])
        empty = Dataset()
        empty.add_new(0x00191003, "DS", [""])
        assert archive_dataset(zero)["00191003"]["Value"] == [0.0]
        assert "Value" not in archive_dataset(empty)["00191003"]

        result = evaluate(
            ["0", ""], ["0.01", "0.01"], [Interval("-0.01", "0.01", "-0.01", "0.01")]
        )
        assert not result.ok
        assert result.coefficients[0].numeric
        assert result.coefficients[0].value == 0
        assert result.coefficients[1].value is None
        assert "explicit empty" in (result.reason or "")

    def test_exponent_and_long_decimal_fall_on_either_side(self):
        # The exponent spelling and the long decimal are the same source
        # magnitude; one is inside the tolerance, the other outside.
        intervals = [Interval("1.2", "1.23", "1.2", "1.23")]
        tolerant = evaluate(["1.2300e0"], ["0.02"], intervals)
        strict = evaluate(["1.2300000000000000001"], ["1e-20"], intervals)
        assert tolerant.status == "ok"
        assert not strict.ok
        assert strict.coefficients[0].value == D("1.2300000000000000001")

    def test_pair_individually_ok_but_no_approved_interval(self):
        # Each coefficient is near an approved bound, but the two closest
        # values belong to different approved pairs.
        intervals = [
            Interval("1.20", "1.24", "2.00", "2.04"),
            Interval("1.30", "1.34", "2.10", "2.14"),
        ]
        result = evaluate(["1.23", "2.13"], ["0.05", "0.05"], intervals)
        assert result.status == "ambiguous"
        assert result.approved_pair is None
        assert all(c.accepted for c in result.coefficients)
        assert "no approved interval" in (result.reason or "")

    def test_rejected_item_keeps_other_items_deliverable(self):
        intervals = [Interval("1.20", "1.24", "2.00", "2.04")]
        good = evaluate(["1.22", "2.02"], ["0.01", "0.01"], intervals)
        bad = evaluate(["", "2.02"], ["0.01", "0.01"], intervals)
        assert good.ok
        assert not bad.ok


class TestArchive:
    """DICOM header archiving keeps DS text recoverable."""

    def test_round_trip_after_json_read_write(self, tmp_path):
        ds = make_dataset(["  1.2300e2", "0.00", "", "1.2300000000000000001"])
        path = tmp_path / "header.json"
        archive = archive_dataset(ds)
        path.write_text(json.dumps(archive), encoding="utf-8")

        model = json.loads(path.read_text(encoding="utf-8"))
        assert model["00191002"]["Value"] == [123.0, 0.0, None, 1.23]
        assert model["00191002"]["OriginalValue"] == [
            "1.2300e2",
            "0.00",
            None,
            "1.2300000000000000001",
        ]

        restored = load_archive(json.loads(path.read_text(encoding="utf-8")))
        values = restored[0x00191002].value
        assert [str(v) for v in values] == [
            "1.2300e2",
            "0.00",
            "None",
            "1.2300000000000000001",
        ]
        assert values[0].original_string == "1.2300e2"
        assert values[1].original_string == "0.00"
        assert values[2] is None
        assert values[3].original_string == "1.2300000000000000001"


class TestDelivery:
    """Native files for two legacy terminals."""

    @staticmethod
    def _profiles():
        first = TerminalProfile(
            "first-legacy",
            (
                Interval("1.20", "1.24", "2.00", "2.04"),
                Interval("1.30", "1.34", "2.10", "2.14"),
            ),
            max_decimals=2,
        )
        second = TerminalProfile(
            "second-legacy",
            (
                Interval("1.21", "1.25", "2.01", "2.05"),
                Interval("1.29", "1.33", "2.09", "2.13"),
            ),
            max_decimals=3,
        )
        return first, second

    def test_both_terminal_files_read_same_pair(self, tmp_path):
        first, second = self._profiles()
        group = CalibrationGroup("G-1", ("1.235", "2.025"), "0.02", "0.02")
        result = deliver_group(group, first, second, tmp_path)

        assert result.delivered
        # The first terminal accepts at most 2 decimal places, so the common
        # pair must be writable at that precision by both terminals.
        assert result.common_pair == (D("1.23"), D("2.02"))
        for terminal in result.terminals:
            assert terminal.values == result.common_pair
            assert terminal.filename is not None
            assert Path(terminal.filename).is_file()

    def test_edge_value_uses_common_approved_pair(self, tmp_path):
        first, second = self._profiles()
        group = CalibrationGroup("G-edge", ("1.24", "2.04"), "0.02", "0.02")
        result = deliver_group(group, first, second, tmp_path)
        assert result.delivered
        assert result.common_pair == (D("1.24"), D("2.04"))

    def test_per_terminal_read_back_matches_decimal_pair(self, tmp_path):
        from pydicom import dcmread

        first, second = self._profiles()
        group = CalibrationGroup("G-2", ("1.235", "2.025"), "0.02", "0.02")
        result = deliver_group(group, first, second, tmp_path)

        for delivered in result.terminals:
            ds = dcmread(delivered.filename)
            texts = [str(v) for v in ds[0x00191002].value]
            assert texts == list(delivered.texts)
            assert tuple(D(t) for t in texts) == result.common_pair
            assert ds.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
            assert ds[0x00191001].value == group.group_id

    def test_no_common_pair_holds_both_terminals(self, tmp_path):
        # Each terminal can write one of the values, but the approved pairs
        # never overlap.
        first = TerminalProfile(
            "first-legacy",
            (
                Interval("1.20", "1.24", "2.00", "2.04"),
                Interval("1.30", "1.34", "2.10", "2.14"),
            ),
        )
        second = TerminalProfile(
            "second-legacy",
            (
                Interval("1.20", "1.24", "2.10", "2.14"),
                Interval("1.30", "1.34", "2.00", "2.04"),
            ),
        )
        group = CalibrationGroup("G-held", ("1.22", "2.02"), "0.02", "0.02")
        result = deliver_group(group, first, second, tmp_path)

        assert result.status == "held"
        assert result.common_pair is None
        assert all(t.status == "held" for t in result.terminals)
        assert not list(tmp_path.glob("G-held-*.dcm"))

    def test_other_groups_still_deliver(self, tmp_path):
        first = TerminalProfile(
            "first-legacy", (Interval("1.20", "1.24", "2.00", "2.04"),), max_decimals=2
        )
        second = TerminalProfile(
            "second-legacy", (Interval("1.21", "1.25", "2.01", "2.05"),), max_decimals=2
        )
        groups = [
            CalibrationGroup("G-ok", ("1.22", "2.02"), "0.02", "0.02"),
            CalibrationGroup("G-bad", ("9.99", "9.99"), "0.02", "0.02"),
        ]
        results = deliver_groups(groups, first, second, tmp_path)
        assert results[0].delivered
        assert results[1].status == "held"
        assert (tmp_path / "G-ok-first-legacy.dcm").is_file()
        assert not list(tmp_path.glob("G-bad-*.dcm"))


class TestInterval:
    def test_bad_bounds(self):
        with pytest.raises(CalibrationError):
            Interval("2", "1", "0", "1")

    def test_contains_is_inclusive(self):
        interval = Interval("1", "2", "3", "4")
        assert interval.contains(D("1"), D("4"))
        assert interval.contains(D("2"), D("3"))
        assert not interval.contains(D("2.0001"), D("3"))
