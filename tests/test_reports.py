"""Regression tests for the warehouse report sample (`cattrs.reports`).

The first block covers the array and field-mapping outlets sharing reports of
``Package[int]`` and ``Package[str]``; the second block covers the two rotating
calibration rules for ``Package[Item[int]]`` and hook preparation accounting.
"""

import pytest

from cattrs.reports import (
    RULE_V1,
    RULE_V2,
    CalibrationPreparation,
    HookPreparation,
    Item,
    Package,
    ReportReadError,
    SubmissionStatus,
    WarehouseDesk,
)

INT_STR_REPORT = tuple[Package[int], Package[str]]
ITEM_INT_REPORT = tuple[Package[Item[int]], ...]


def _int_str_packages():
    return (Package([1, 0], None), Package(["0", ""], "ext-2"))


# ---------------------------------------------------------------------------
# Dual-format outlets sharing one logical report.
# ---------------------------------------------------------------------------


def test_array_and_mapping_read_same_business_values():
    desk = WarehouseDesk()
    packages = _int_str_packages()

    array_id = desk.emit(packages, INT_STR_REPORT, "array")
    mapping_id = desk.emit(
        packages, INT_STR_REPORT, "mapping", explicit_nulls=frozenset({0})
    )

    array_report = desk.open(array_id)
    mapping_report = desk.open(mapping_id)

    assert array_report.read_all() == packages
    assert mapping_report.read_all() == packages

    read_back = array_report.read_all()
    assert type(read_back[0].items[1]) is int
    assert read_back[0].items[1] == 0
    assert type(read_back[1].items[0]) is str
    assert read_back[1].items[0] == "0"


def test_external_id_omission_vs_explicit_null_receipts():
    desk = WarehouseDesk()
    packages = _int_str_packages()

    array_id = desk.emit(packages, INT_STR_REPORT, "array")
    explicit_array_id = desk.emit(
        packages, INT_STR_REPORT, "array", explicit_nulls=frozenset({0})
    )
    mapping_id = desk.emit(packages, INT_STR_REPORT, "mapping")
    explicit_mapping_id = desk.emit(
        packages, INT_STR_REPORT, "mapping", explicit_nulls=frozenset({0})
    )

    array_wire = desk.report_wire(array_id)
    explicit_wire = desk.report_wire(explicit_array_id)
    mapping_wire = desk.report_wire(mapping_id)
    explicit_mapping_wire = desk.report_wire(explicit_mapping_id)

    # The omitted id stays a single cell; the explicit null keeps the cell.
    assert len(array_wire[0]) == 1
    assert explicit_wire[0] == [[1, 0], None]
    assert "external_id" not in mapping_wire[0]
    assert explicit_mapping_wire[0]["external_id"] is None

    array_receipt = desk.open(array_id).receipt()
    explicit_receipt = desk.open(explicit_array_id).receipt()
    mapping_receipt = desk.open(mapping_id).receipt()
    explicit_mapping_receipt = desk.open(explicit_mapping_id).receipt()

    assert array_receipt.packages[0].external_id_status is (
        SubmissionStatus.NOT_SUBMITTED
    )
    assert mapping_receipt.packages[0].external_id_status is (
        SubmissionStatus.NOT_SUBMITTED
    )
    assert explicit_receipt.packages[0].external_id_status is (
        SubmissionStatus.EXPLICIT_NULL
    )
    assert explicit_mapping_receipt.packages[0].external_id_status is (
        SubmissionStatus.EXPLICIT_NULL
    )
    for receipt in (
        array_receipt,
        explicit_receipt,
        mapping_receipt,
        explicit_mapping_receipt,
    ):
        assert receipt.packages[1].external_id_status is SubmissionStatus.PRESENT

    # Both omission styles read back as no id, and the package still exists.
    no_id_reports = (
        desk.open(array_id).read_all(),
        desk.open(explicit_array_id).read_all(),
        desk.open(mapping_id).read_all(),
        desk.open(explicit_mapping_id).read_all(),
    )
    for report in no_id_reports:
        assert report[0].external_id is None
        assert isinstance(report[0], Package)

    # Re-emitting the report preserves single-cell vs null-cell shapes.
    re_emitted = desk.emit(
        packages, INT_STR_REPORT, "array", explicit_nulls=frozenset({0})
    )
    assert desk.report_wire(re_emitted) == explicit_wire


def test_null_items_package_always_present():
    desk = WarehouseDesk()
    packages = (Package(None), Package(None, None))

    array_id = desk.emit(
        packages, INT_STR_REPORT, "array", explicit_nulls=frozenset({1})
    )
    mapping_id = desk.emit(
        packages, INT_STR_REPORT, "mapping", explicit_nulls=frozenset({1})
    )

    assert desk.report_wire(array_id) == [[None], [None, None]]
    for report_id in (array_id, mapping_id):
        report = desk.open(report_id).read_all()
        assert report == packages
        assert all(isinstance(package, Package) for package in report)
        assert all(package.items is None for package in report)


def test_int_keeps_type_and_subdicts_are_rejected():
    desk = WarehouseDesk()

    good = desk.read([[[1, 0]]], tuple[Package[int], ...], "array")[0]
    assert good.items == [1, 0]
    assert all(type(item) is int for item in good.items)

    for wire_format, wire in (
        ("array", [[[{"amount": 0}]]]),
        ("mapping", [{"entries": [{"amount": 0}]}]),
    ):
        with pytest.raises(ReportReadError) as exc_info:
            desk.read(wire, tuple[Package[int], ...], wire_format)
        assert "Package[int]" in exc_info.value.location
        assert "dict" in exc_info.value.reason


def test_string_list_keeps_empty_string():
    desk = WarehouseDesk()

    array_report = desk.read([[[""]]], tuple[Package[str], ...], "array")
    mapping_report = desk.read([{"entries": [""]}], tuple[Package[str], ...], "mapping")

    for report in (array_report, mapping_report):
        assert report[0].items == [""]
        assert report[0].items[0] == ""
        assert type(report[0].items[0]) is str


def test_two_consumer_sessions_keep_types_across_interleaved_reports():
    desk = WarehouseDesk()
    packages = _int_str_packages()

    first_array = desk.emit(packages, INT_STR_REPORT, "array")
    first_mapping = desk.emit(packages, INT_STR_REPORT, "mapping")
    # A second pair is generated before either session finishes reading.
    second_mapping = desk.emit(packages, INT_STR_REPORT, "mapping")
    second_array = desk.emit(packages, INT_STR_REPORT, "array")

    int_session = [first_array, second_mapping]
    str_session = [first_mapping, second_array]

    for report_id in int_session:
        int_package = desk.open(report_id).read_all()[0]
        assert int_package == packages[0]
        assert type(int_package.items[0]) is int

    for report_id in str_session:
        str_package = desk.open(report_id).read_all()[1]
        assert str_package == packages[1]
        assert type(str_package.items[0]) is str


def test_nested_conflict_names_package_and_field_other_report_readable():
    desk = WarehouseDesk()
    item_packages = [Package([Item(0)], "ok")]

    good_id = desk.emit(item_packages, ITEM_INT_REPORT, "mapping")
    good_report = desk.open(good_id)
    assert good_report.read_all() == tuple(item_packages)

    bad_mapping = [{"entries": [{"amount": "unknown"}]}]
    with pytest.raises(ReportReadError) as exc_info:
        desk.read(bad_mapping, ITEM_INT_REPORT, "mapping", rule_version=1)
    assert exc_info.value.location == "Package[Item[int]].entries[0].amount"

    bad_array = [[[{"amount": "unknown"}]]]
    with pytest.raises(ReportReadError) as exc_info:
        desk.read(bad_array, ITEM_INT_REPORT, "array", rule_version=1)
    assert exc_info.value.location == "Package[Item[int]][0][0].amount"

    # The already unpacked good report is unaffected by the failures.
    assert good_report.read_all() == tuple(item_packages)


def test_other_side_previous_format_does_not_change_results():
    desk = WarehouseDesk()
    packages = _int_str_packages()

    mapping_id = desk.emit(packages, INT_STR_REPORT, "mapping")
    array_id = desk.emit(packages, INT_STR_REPORT, "array")

    # Read the mapping outlet first, then the same logical report as an array.
    assert desk.open(mapping_id).read_all() == packages
    assert desk.open(array_id).read_all() == packages

    # And the reverse order on a fresh desk.
    other = WarehouseDesk()
    array_first = other.emit(packages, INT_STR_REPORT, "array")
    mapping_first = other.emit(packages, INT_STR_REPORT, "mapping")
    assert other.open(array_first).read_all() == packages
    assert other.open(mapping_first).read_all() == packages


# ---------------------------------------------------------------------------
# Rotating calibration rules.
# ---------------------------------------------------------------------------


V1_V2_WIRES = [
    (1, "mapping", {"entries": [{"amount": 0}]}, None),
    (1, "mapping", {"entries": [{"amount": 0, "tag": ""}]}, ""),
    (2, "mapping", {"entries": ["0"]}, None),
    (2, "mapping", {"entries": [["0", ""]]}, ""),
    (1, "array", [[{"amount": 0}]], None),
    (1, "array", [[{"amount": 0, "tag": ""}]], ""),
    (2, "array", [["0"]], None),
    (2, "array", [[["0", ""]]], ""),
]


@pytest.mark.parametrize("version, wire_format, wire, expected_tag", V1_V2_WIRES)
def test_four_originals_decode_to_int_zero(version, wire_format, wire, expected_tag):
    desk = WarehouseDesk()

    package = desk.read([wire], ITEM_INT_REPORT, wire_format, rule_version=version)[0]

    assert isinstance(package, Package)
    assert package.items is not None
    item = package.items[0]
    assert type(item) is Item
    assert item.amount == 0
    assert type(item.amount) is int
    assert item.tag == expected_tag


def test_string_specialization_keeps_string_zero():
    desk = WarehouseDesk()

    package = desk.read(
        [{"entries": ["0"]}], tuple[Package[Item[str]], ...], "mapping", rule_version=2
    )[0]

    assert package.items[0].amount == "0"
    assert type(package.items[0].amount) is str


def test_v1_unknown_amount_error_names_entries_index_zero_amount():
    desk = WarehouseDesk()

    with pytest.raises(ReportReadError) as exc_info:
        desk.read(
            [{"entries": [{"amount": "unknown"}]}],
            ITEM_INT_REPORT,
            "mapping",
            rule_version=RULE_V1.version,
        )

    assert exc_info.value.location == "Package[Item[int]].entries[0].amount"


def test_open_report_pins_rule_version_while_rules_rotate():
    desk = WarehouseDesk()
    v1_packages = [Package([Item(0), Item(0, "")], "old")]
    v2_packages = [Package([Item(0), Item(0, "")], "new")]

    old_id = desk.emit(v1_packages, ITEM_INT_REPORT, "mapping")
    old_report = desk.open(old_id)
    assert old_report.rule_version == RULE_V1.version

    desk.rotate_rules()
    assert desk.rule is RULE_V2

    new_id = desk.emit(v2_packages, ITEM_INT_REPORT, "mapping")
    new_report = desk.open(new_id)
    assert new_report.rule_version == RULE_V2.version

    # The already-open v1 report finishes under v1, including package by package.
    assert old_report.read_package(0) == v1_packages[0]
    assert old_report.read_all() == tuple(v1_packages)
    assert new_report.read_all() == tuple(v2_packages)


def test_new_version_failure_does_not_break_open_old_report():
    desk = WarehouseDesk()
    v1_packages = [Package([Item(0)], "old")]

    old_id = desk.emit(v1_packages, ITEM_INT_REPORT, "mapping")
    old_report = desk.open(old_id)
    desk.rotate_rules()

    # A scalar dict is a v1 shape, invalid under the v2 pair/scalar rule.
    with pytest.raises(ReportReadError):
        desk.read(
            [{"entries": [{"amount": 1}]}],
            ITEM_INT_REPORT,
            "mapping",
            rule_version=RULE_V2.version,
        )

    assert old_report.rule_version == RULE_V1.version
    assert old_report.read_all() == tuple(v1_packages)


def test_hook_preparation_count_identical_for_100k_and_ten_packages():
    desk = WarehouseDesk()
    ten = [Package([Item(0)]) for _ in range(10)]
    hundred_thousand = [Package([Item(0)]) for _ in range(100_000)]

    small_mapping = desk.emit(ten, ITEM_INT_REPORT, "mapping")
    large_mapping = desk.emit(hundred_thousand, ITEM_INT_REPORT, "mapping")
    small_array = desk.emit(ten, ITEM_INT_REPORT, "array")
    large_array = desk.emit(hundred_thousand, ITEM_INT_REPORT, "array")

    for report_id in (small_mapping, large_mapping, small_array, large_array):
        desk.open(report_id).read_all()

    assert len(desk.mapping_outlet.hook_preparations) == 2
    assert len(desk.array_outlet.hook_preparations) == 2

    prepared_targets = {
        preparation.target
        for preparation in desk.hook_preparations()
        if isinstance(preparation, HookPreparation)
    }
    assert prepared_targets == {Package[Item[int]], Item[int]}

    assert desk.open(large_mapping).read_all() == tuple(hundred_thousand)


def test_preparations_are_separately_queryable_per_type_and_rule():
    desk = WarehouseDesk()
    item_packages = [Package([Item(0)])]
    scalar_packages = [Package([1])]

    item_report = desk.emit(item_packages, ITEM_INT_REPORT, "mapping")
    desk.open(item_report).read_all()

    # A new received type adds one package preparation, queryable on its own.
    scalar_report = desk.emit(scalar_packages, tuple[Package[int], ...], "mapping")
    desk.open(scalar_report).read_all()
    mapping_targets = [
        preparation.target for preparation in desk.mapping_outlet.hook_preparations
    ]
    assert mapping_targets == [Package[Item[int]], Item[int], Package[int]]

    calibrations = [
        (preparation.target, preparation.rule_version)
        for preparation in desk.calibration_preparations
        if isinstance(preparation, CalibrationPreparation)
    ]
    assert calibrations == [(Package[Item[int]], 1), (Package[int], 1)]

    # Rotating the rule version adds a calibration preparation only; the
    # structure hooks themselves are version-independent and are reused.
    hook_count_before = len(desk.mapping_outlet.hook_preparations)
    desk.rotate_rules()
    rotated_report = desk.emit(item_packages, ITEM_INT_REPORT, "mapping")
    desk.open(rotated_report).read_all()

    assert len(desk.mapping_outlet.hook_preparations) == hook_count_before
    calibrations = [
        (preparation.target, preparation.rule_version)
        for preparation in desk.calibration_preparations
    ]
    assert calibrations.count((Package[Item[int]], 1)) == 1
    assert calibrations.count((Package[Item[int]], 2)) == 1
