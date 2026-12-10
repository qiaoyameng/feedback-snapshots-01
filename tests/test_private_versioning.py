"""Tests for versioned private dictionaries and provenance."""

import copy

import pytest

from pydicom import DataElement, Dataset
from pydicom._private_dict import private_dictionaries
from pydicom.datadict import (
    DEFAULT_PRIVATE_VERSION,
    add_private_dict_entries,
    get_private_entry,
    private_dictionary_versions_for,
)


CREATOR = "FICTIONAL BENCH 1.0"
GROUP = 0x0041


@pytest.fixture
def clean_private_dicts():
    """Restore the private dictionary registries after each test."""
    saved = copy.deepcopy(private_dictionaries)
    from pydicom import datadict

    saved_versions = copy.deepcopy(datadict.private_dictionary_versions)
    saved_sources = copy.deepcopy(datadict.private_dictionary_sources)
    try:
        yield
    finally:
        private_dictionaries.clear()
        private_dictionaries.update(saved)
        datadict.private_dictionary_versions.clear()
        datadict.private_dictionary_versions.update(saved_versions)
        datadict.private_dictionary_sources.clear()
        datadict.private_dictionary_sources.update(saved_sources)


def add_a_station() -> None:
    """Register the old dictionary used by station A (integer)."""
    add_private_dict_entries(
        CREATOR,
        {0x00411001: ("IS", "1", "Bench gain")},
        "A-2020",
        source="Station A conformance statement (old)",
    )


def add_b_station() -> None:
    """Register the new dictionary used by station B (two text options)."""
    add_private_dict_entries(
        CREATOR,
        {0x00411001: ("CS", "1", "Bench mode")},
        "B-2024",
        source="Station B conformance statement (new)",
    )
    add_private_dict_entries(
        CREATOR,
        {0x00411001: ("CS", "1", "Bench mode")},
        DEFAULT_PRIVATE_VERSION,
        source="Station B conformance statement (new)",
    )


def make_raw_elem(vr: str, value: bytes, tell: int = 0):
    from pydicom.dataelem import RawDataElement
    from pydicom.tag import Tag

    return RawDataElement(Tag(0x00411001), vr, len(value), value, tell, True, True)


def test_versions_are_looked_up_independently(clean_private_dicts):
    add_a_station()
    add_b_station()

    assert private_dictionary_versions_for(CREATOR) == [
        DEFAULT_PRIVATE_VERSION,
        "A-2020",
        "B-2024",
    ]

    assert get_private_entry(0x00411001, CREATOR, "A-2020")[:3] == (
        "IS",
        "1",
        "Bench gain",
    )
    assert get_private_entry(0x00411001, CREATOR, "B-2024")[:3] == (
        "CS",
        "1",
        "Bench mode",
    )

    # Not supplying a version falls back to the built-in version rather than
    #   silently using one of the site-specific versions
    assert get_private_entry(0x00411001, CREATOR)[:3] == (
        "CS",
        "1",
        "Bench mode",
    )


def test_default_version_is_used_when_no_version_declared(clean_private_dicts):
    """The built-in dictionary remains the fallback for older datasets."""
    add_private_dict_entries(
        CREATOR,
        {0x00411001: ("IS", "1", "Bench gain")},
        DEFAULT_PRIVATE_VERSION,
        source="Built-in dictionary",
    )
    add_private_dict_entries(
        CREATOR,
        {0x00411002: ("CS", "1", "Bench mode")},
        "B-2024",
        source="Station B",
    )

    assert get_private_entry(0x00411001, CREATOR)[:3] == (
        "IS",
        "1",
        "Bench gain",
    )
    # A field only defined by the site version also resolves
    assert get_private_entry(0x00411002, CREATOR)[:3] == (
        "CS",
        "1",
        "Bench mode",
    )
    assert private_dictionary_versions_for(CREATOR) == [
        DEFAULT_PRIVATE_VERSION,
        "B-2024",
    ]


def test_reopen_with_declared_version_gives_original_interpretation(
    clean_private_dicts,
):
    """A reopened dataset should keep the interpretation of its old dictionary."""
    from pydicom import dcmread
    from pydicom.filebase import DicomBytesIO

    add_a_station()
    add_b_station()

    ds = Dataset()
    ds.set_original_encoding(True, True)
    ds.add_new(0x00410010, "LO", CREATOR)
    ds.declare_private_version(GROUP, CREATOR, "A-2020")
    ds.add_new(0x00411001, "IS", 42)

    fp = DicomBytesIO(b"")
    ds.save_as(fp)
    fp.seek(0)

    # Station B's newer dictionary is the ambient one when the archive reopens
    #   station A's dataset, but the declared version keeps the old
    #   interpretation
    reopened = dcmread(
        fp,
        force=True,
        private_versions={(GROUP, CREATOR): "A-2020"},
    )
    assert reopened[0x00411001].VR == "IS"
    assert reopened[0x00411001].value == 42
    assert reopened[0x00411001].name == "[Bench gain]"
    assert reopened[0x00411001].private_dictionary_source == (
        "Station A conformance statement (old)"
    )


def test_reopen_without_declared_version_uses_only_the_matching_dictionary(
    clean_private_dicts,
):
    """Without a declared version a uniquely-defining dictionary is used."""
    from pydicom import dcmread
    from pydicom.filebase import DicomBytesIO

    add_a_station()

    ds = Dataset()
    ds.set_original_encoding(True, True)
    ds.add_new(0x00410010, "LO", CREATOR)
    ds.add_new(0x00411002, "UN", b"\x01\x00")
    ds.add_new(0x00411001, "IS", 42)

    fp = DicomBytesIO(b"")
    ds.save_as(fp)
    fp.seek(0)

    reopened = dcmread(fp, force=True)
    assert reopened[0x00411001].VR == "IS"
    assert reopened[0x00411001].value == 42


def test_same_creator_does_not_leak_between_stations(clean_private_dicts):
    from pydicom.dataelem import convert_raw_data_element

    add_a_station()
    add_b_station()

    ds_a = Dataset()
    ds_a.add_new(0x00410010, "LO", CREATOR)
    ds_a.declare_private_version(GROUP, CREATOR, "A-2020")
    ds_a.add_new(0x00411001, "IS", 42)

    ds_b = Dataset()
    ds_b.add_new(0x00410010, "LO", CREATOR)
    ds_b.declare_private_version(GROUP, CREATOR, "B-2024")
    ds_b.add_new(0x00411001, "CS", ["AUTO", "MANUAL"])

    # Reverse arrival order should not change the interpretation
    raw_b = make_raw_elem(None, b"MANUAL  ", tell=123)
    elem_b = convert_raw_data_element(raw_b, ds=ds_b)
    assert elem_b.VR == "CS"
    assert elem_b.value == "MANUAL"
    assert elem_b.private_missing_version is None
    assert elem_b.private_creator_version == "B-2024"

    raw_a = make_raw_elem(None, b"42\x00\x00\x00", tell=456)
    ds_a.add_new(0x00410010, "LO", CREATOR)
    ds_a.declare_private_version(GROUP, CREATOR, "A-2020")
    elem_a = convert_raw_data_element(raw_a, ds=ds_a)
    assert elem_a.VR == "IS"
    assert elem_a.value == 42
    assert elem_a.private_creator_version == "A-2020"

    # The declaration wins regardless of the registration order
    assert ds_a[0x00411001].private_creator_version == "A-2020"
    assert ds_a[0x00411001].private_dictionary_source == (
        "Station A conformance statement (old)"
    )
    assert ds_a[0x00411001].name == "[Bench gain]"

    assert ds_b[0x00411001].private_creator_version == "B-2024"
    assert ds_b[0x00411001].private_dictionary_source == (
        "Station B conformance statement (new)"
    )
    assert ds_b[0x00411001].name == "[Bench mode]"


def test_unregistered_version_is_not_used_and_is_reported(clean_private_dicts):
    from pydicom.dataelem import RawDataElement
    from pydicom.tag import Tag

    ds = Dataset()
    ds.add_new(0x00410010, "LO", CREATOR)
    ds.declare_private_version(GROUP, CREATOR, "C-2026")
    ds.add_new(0x00411001, "UN", b"\x01\x00")

    report = ds.private_version_report()
    assert report == [
        {
            "tag": Tag(0x00411001),
            "private_creator": CREATOR,
            "version": "C-2026",
            "file_tell": None,
            "raw_value": b"\x01\x00",
        }
    ]

    # The field is not interpreted using another version's dictionary
    assert ds[0x00411001].VR == "UN"
    assert ds[0x00411001].value == b"\x01\x00"
    assert ds[0x00411001].private_dictionary_missing is True


def test_registering_later_only_updates_affected_elements(clean_private_dicts):
    add_a_station()
    add_b_station()

    # An element already interpreted with the old version keeps its basis
    ds_old = Dataset()
    ds_old.add_new(0x00410010, "LO", CREATOR)
    ds_old.declare_private_version(GROUP, CREATOR, "A-2020")
    ds_old.add_new(0x00411001, "IS", 17)
    old_version = ds_old[0x00411001].private_creator_version
    old_source = ds_old[0x00411001].private_dictionary_source
    old_name = ds_old[0x00411001].name
    old_value = ds_old[0x00411001].value

    assert old_version == "A-2020"
    assert old_value == 17
    assert old_name == "[Bench gain]"
    assert old_source == "Station A conformance statement (old)"

    # Register the previously missing version; only elements declared with it
    # are affected
    ds_new = Dataset()
    ds_new.add_new(0x00410010, "LO", CREATOR)
    ds_new.declare_private_version(GROUP, CREATOR, "C-2026")
    ds_new.add_new(0x00411001, "UN", b"\x02\x00")
    assert ds_new[0x00411001].private_dictionary_missing is True

    add_private_dict_entries(
        CREATOR,
        {0x00411001: ("US", "1", "Bench channel")},
        "C-2026",
        source="Station C conformance statement",
    )

    # Old element is unchanged
    assert ds_old[0x00411001].private_creator_version == old_version
    assert ds_old[0x00411001].private_dictionary_source == old_source

    # The previously-affected element now resolves using C's dictionary when
    #   its raw content is interpreted again (e.g. on reopening)
    ds_new = Dataset()
    ds_new.add_new(0x00410010, "LO", CREATOR)
    ds_new.declare_private_version(GROUP, CREATOR, "C-2026")
    ds_new[0x00411001] = make_raw_elem(None, b"\x02\x00")
    assert ds_new[0x00411001].VR == "US"
    assert ds_new[0x00411001].value == 2
    assert ds_new[0x00411001].private_dictionary_source == (
        "Station C conformance statement"
    )
    assert ds_new.private_version_report() == []


def test_reverse_arrival_gives_same_interpretation(clean_private_dicts):
    from pydicom.dataelem import convert_raw_data_element

    add_a_station()
    add_b_station()

    def read_station(version: str, raw: bytes, vr: str) -> DataElement:
        ds = Dataset()
        ds.add_new(0x00410010, "LO", CREATOR)
        ds.declare_private_version(GROUP, CREATOR, version)
        elem = convert_raw_data_element(
            make_raw_elem(vr, raw, tell=10),
            ds=ds,
        )
        return elem

    a_first = read_station("A-2020", b"7\x00\x00\x00", "IS")
    b_first = read_station("B-2024", b"MANUAL  ", "CS")

    # Re-register in the opposite order and repeat
    private_dictionaries.clear()
    from pydicom import datadict

    datadict.private_dictionary_versions.clear()
    datadict.private_dictionary_sources.clear()
    add_b_station()
    add_a_station()

    assert read_station("A-2020", b"7\x00\x00\x00", "IS") == a_first
    assert read_station("B-2024", b"MANUAL  ", "CS") == b_first
    assert a_first.value == 7
    assert b_first.value == "MANUAL"
