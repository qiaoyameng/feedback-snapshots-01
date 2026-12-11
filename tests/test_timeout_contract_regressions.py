"""Regressions for timeout-field contract degradation.

Business background (calibration-sheet timeout; the old season defaults to
30 seconds, the new season to 45):

* the dictionary export may omit a field when its value equals the default
  under the season contract (sparse dictionary);
* the legacy array export keeps a fixed field position, so every sheet still
  has a re-readable effective timeout;
* the signoff manifest only lists explicit on-site signatures; sheets that
  take the default never enter it.

Two artifacts can re-read to the same value (e.g. both 30 seconds) while one
stems from an on-site signature and the other merely from the default. An
independent verifier checks the dictionary, the array and the manifest
against the source materials and the contract, so degradations such as
reattributing a signoff, adding or dropping one signature, or mixing exports
from different seasons fail even when every business read value is equal.
"""

from dataclasses import dataclass
from typing import Optional

import pytest
from attrs import Factory, define, field

from cattrs import BaseConverter, Converter

TIMEOUT_FIELD = "timeout"

# Provenance markers: explicit on-site signature / default adopted /
# historical value only, origin unknown.
SIGNED = "signed"
DEFAULTED = "defaulted"
UNKNOWN = "unknown"


@define(frozen=True)
class SourceSheet:
    """Raw source material for one calibration sheet.

    ``field_present`` says whether the sheet actually carries a timeout
    field, ``signed`` whether it holds an on-site signature, and ``note`` is
    an attached remark kept on file only (it never enters an export).
    """

    sheet: str
    season: str
    station: str
    generation: int
    field_present: bool
    field_value: Optional[int] = None
    signed: bool = False
    note: Optional[str] = None
    export_key: Optional[str] = None

    @property
    def key(self) -> str:
        """Dictionary export key; stations sharing a paper number key by station."""
        return self.export_key or self.sheet

    @property
    def provenance(self) -> str:
        if self.signed:
            return SIGNED
        if self.field_present:
            return UNKNOWN
        return DEFAULTED


@define(frozen=True)
class ExportContract:
    """Export contract for one season."""

    season: str
    default_timeout: int
    omit_default_in_dict: bool = True
    dict_has_field: bool = True


@define(frozen=True)
class Signoff:
    """One on-site signoff row in the manifest."""

    sheet: str
    season: str
    station: str
    generation: int
    value: int


@define(frozen=True)
class Artifact:
    """The three exports of one season: sparse dict, fixed array, manifest."""

    contract: ExportContract
    dict_export: dict[str, dict]
    array_export: list[int]
    manifest: list[Signoff]


def effective_timeout(source: SourceSheet, contract: ExportContract) -> int:
    """Re-readable effective timeout: the field value wins, else the season default."""
    if source.field_present:
        return source.field_value
    return contract.default_timeout


def dict_keeps_field(source: SourceSheet, contract: ExportContract) -> bool:
    """Whether the dictionary export retains the timeout field of a sheet."""
    if not contract.dict_has_field:
        return False
    if not source.field_present:
        return False
    return not (
        contract.omit_default_in_dict and source.field_value == contract.default_timeout
    )


def build_artifact(sources: list, contract: ExportContract) -> Artifact:
    """Produce the three exports from source materials under a contract."""
    dict_export = {}
    array_export = []
    manifest = []
    for source in sources:
        value = effective_timeout(source, contract)
        array_export.append(value)
        if dict_keeps_field(source, contract):
            dict_export[source.key] = {TIMEOUT_FIELD: value}
        else:
            dict_export[source.key] = {}
        if source.signed:
            if not source.field_present:
                raise ValueError("an on-site signoff must carry an explicit field")
            manifest.append(
                Signoff(
                    source.sheet,
                    source.season,
                    source.station,
                    source.generation,
                    source.field_value,
                )
            )
    return Artifact(contract, dict_export, array_export, manifest)


def verify_artifact(
    sources: list, contract: ExportContract, artifact: Artifact
) -> None:
    """Independently verify all three exports against sources and contract.

    Any degradation (changed read value, sparse-dict breach, extra/missing/
    reattributed signoff) raises AssertionError instead of merely comparing
    re-read values.
    """
    assert artifact.contract == contract

    assert len(artifact.array_export) == len(sources), "array length mismatch"
    for index, source in enumerate(sources):
        expected = effective_timeout(source, contract)
        assert artifact.array_export[index] == expected, (
            f"array position {index} ({source.sheet}) timeout degraded: "
            f"{artifact.array_export[index]} != {expected}"
        )

    assert set(artifact.dict_export) == {s.key for s in sources}
    for source in sources:
        exported = artifact.dict_export[source.key]
        if dict_keeps_field(source, contract):
            assert exported == {TIMEOUT_FIELD: effective_timeout(source, contract)}, (
                f"{source.sheet} dictionary should keep the timeout field"
            )
        else:
            assert TIMEOUT_FIELD not in exported, (
                f"{source.sheet} dictionary should not carry the timeout field"
            )

    expected_manifest = [
        Signoff(
            source.sheet,
            source.season,
            source.station,
            source.generation,
            source.field_value,
        )
        for source in sources
        if source.signed
    ]
    assert artifact.manifest == expected_manifest, (
        "manifest mismatch (extra, missing or reattributed signoff)"
    )


@define
class ProofRegistry:
    """Registry of delivered signoff proofs, keyed by (season, station, generation)."""

    _by_key: dict = field(default=Factory(dict))

    def record(self, signoff: Signoff) -> None:
        key = (signoff.season, signoff.station, signoff.generation)
        if key in self._by_key:
            raise ValueError(f"a proof already exists for {key}")
        self._by_key[key] = signoff

    def require(self, season: str, station: str, generation: int) -> Signoff:
        key = (season, station, generation)
        try:
            return self._by_key[key]
        except KeyError:
            raise KeyError(
                f"no signoff proof for (season, station, generation): {key}"
            ) from None

    def deliver(self, artifact: Artifact, source: SourceSheet) -> Signoff:
        """Re-deliver a proof and cross-check it; it cannot substitute across stations."""
        signoff = self.require(source.season, source.station, source.generation)
        assert signoff in artifact.manifest, "proof does not match the manifest"
        return signoff


REQUIRED_PIECES = ("dict", "array", "manifest")


def assemble_release(pieces: dict) -> dict:
    """Refuse to release anything until all three exports have arrived."""
    missing = [name for name in REQUIRED_PIECES if name not in pieces]
    if missing:
        raise RuntimeError(f"release incomplete, missing pieces: {missing}")
    return pieces


# ---------------------------------------------------------------------
# Scenario one: sheets A/B/C/D, old default 30, new default 45
# ---------------------------------------------------------------------

OLD_SEASON = "2025-old"
NEW_SEASON = "2026-new"
STATION = "S1"


def _scenario_one_sources() -> list:
    return [
        # A: no timeout submitted, remark says the default is adopted, unsigned.
        SourceSheet("A", OLD_SEASON, STATION, 1, False, note="adopt default"),
        # B: explicit on-site signature of 30.
        SourceSheet("B", OLD_SEASON, STATION, 1, True, 30, signed=True),
        # C: explicit on-site signature of 25.
        SourceSheet("C", OLD_SEASON, STATION, 1, True, 25, signed=True),
        # D: only the historical array value 30 survives; sheet and signature lost.
        SourceSheet("D", OLD_SEASON, STATION, 1, True, 30, signed=False),
    ]


@pytest.mark.parametrize("converter_cls", [BaseConverter, Converter])
def test_old_season_three_artifacts(converter_cls):
    """Old season: dict drops A/B, keeps C=25; array 30/30/25/30; manifest B and C."""
    converter = converter_cls()
    sources = _scenario_one_sources()
    contract = ExportContract(OLD_SEASON, default_timeout=30)

    artifact = build_artifact(sources, contract)

    assert converter.structure(artifact.dict_export, dict) == artifact.dict_export
    assert converter.structure(artifact.array_export, list) == artifact.array_export

    verify_artifact(sources, contract, artifact)

    # Sparse dictionary: neither A nor B carries the field, only C keeps 25.
    # D's 30 equals the default and is omitted too; its difference from A
    # lives in the source material (unknown vs defaulted), not in the export.
    assert TIMEOUT_FIELD not in artifact.dict_export["A"]
    assert TIMEOUT_FIELD not in artifact.dict_export["B"]
    assert artifact.dict_export["C"] == {TIMEOUT_FIELD: 25}
    assert TIMEOUT_FIELD not in artifact.dict_export["D"]

    # The legacy array keeps positions, so all four sheets remain re-readable.
    assert artifact.array_export == [30, 30, 25, 30]

    # The manifest only trusts real signatures: B and C; A is default, D unknown.
    assert [entry.sheet for entry in artifact.manifest] == ["B", "C"]
    assert [entry.value for entry in artifact.manifest] == [30, 25]

    provenance = {s.sheet: s.provenance for s in sources}
    assert provenance == {"A": DEFAULTED, "B": SIGNED, "C": SIGNED, "D": UNKNOWN}


def test_unsigned_default_and_signed_equal_value_are_distinguishable():
    """A and B both re-read 30, but one is a default and the other a signature."""
    sources = {s.sheet: s for s in _scenario_one_sources()}
    contract = ExportContract(OLD_SEASON, default_timeout=30)
    artifact = build_artifact(list(sources.values()), contract)

    assert effective_timeout(sources["A"], contract) == 30
    assert effective_timeout(sources["B"], contract) == 30
    assert sources["A"].provenance == DEFAULTED
    assert sources["B"].provenance == SIGNED
    assert not any(entry.sheet == "A" for entry in artifact.manifest)
    assert any(entry.sheet == "B" for entry in artifact.manifest)


def test_degradation_extra_signoff_on_unsigned_value_only_sheet_fails():
    """D carries a value without a signature: an added signoff must fail."""
    sources = _scenario_one_sources()
    contract = ExportContract(OLD_SEASON, default_timeout=30)
    artifact = build_artifact(sources, contract)

    tampered = Artifact(
        artifact.contract,
        artifact.dict_export,
        artifact.array_export,
        [*artifact.manifest, Signoff("D", OLD_SEASON, STATION, 1, 30)],
    )
    with pytest.raises(AssertionError, match="manifest mismatch"):
        verify_artifact(sources, contract, tampered)


def test_degradation_swap_defaulted_and_signed_manifest_fails():
    """Moving B's signoff onto A (also 30) keeps every read value yet must fail."""
    sources = _scenario_one_sources()
    contract = ExportContract(OLD_SEASON, default_timeout=30)
    artifact = build_artifact(sources, contract)

    swapped_manifest = [
        Signoff("A", OLD_SEASON, STATION, 1, 30),
        Signoff("C", OLD_SEASON, STATION, 1, 25),
    ]
    tampered = Artifact(
        artifact.contract, artifact.dict_export, artifact.array_export, swapped_manifest
    )
    # Business values are all equal; only signoff attribution changed.
    assert tampered.array_export == artifact.array_export
    assert len(tampered.manifest) == len(artifact.manifest)
    with pytest.raises(AssertionError, match="manifest mismatch"):
        verify_artifact(sources, contract, tampered)


def test_new_season_default_45_only_material_a_changes():
    """New default 45: only A changes to 45; B keeps 30, C 25, D historical 30."""
    old_sources = _scenario_one_sources()
    old_contract = ExportContract(OLD_SEASON, default_timeout=30)
    old_artifact = build_artifact(old_sources, old_contract)

    new_contract = ExportContract(NEW_SEASON, default_timeout=45)
    # The same source materials carry across seasons; only the season tag moves.
    new_sources = [
        SourceSheet(
            s.sheet,
            NEW_SEASON,
            s.station,
            s.generation,
            s.field_present,
            s.field_value,
            s.signed,
            s.note,
        )
        for s in old_sources
    ]
    new_artifact = build_artifact(new_sources, new_contract)

    verify_artifact(new_sources, new_contract, new_artifact)

    # A takes the new default 45 and stays in its original array slot (first).
    assert new_artifact.array_export[0] == 45
    assert new_artifact.array_export == [45, 30, 25, 30]

    # B's 30 no longer equals default 45, so it must appear in the new dict.
    assert new_artifact.dict_export["B"] == {TIMEOUT_FIELD: 30}
    assert new_artifact.dict_export["C"] == {TIMEOUT_FIELD: 25}
    # A omits the field; D's historical 30 differs from the new default and stays.
    assert TIMEOUT_FIELD not in new_artifact.dict_export["A"]
    assert new_artifact.dict_export["D"] == {TIMEOUT_FIELD: 30}

    # Both seasons have the same number of on-site signoffs: B and C; D never does.
    assert [e.sheet for e in new_artifact.manifest] == ["B", "C"]
    assert len(new_artifact.manifest) == len(old_artifact.manifest)

    # Historical artifacts remain valid under the old contract, never rewritten.
    verify_artifact(old_sources, old_contract, old_artifact)
    assert old_artifact.array_export == [30, 30, 25, 30]


def test_new_season_array_tampered_back_to_old_default_fails():
    """Writing A's new-season slot back to the old default 30 must be caught."""
    old_sources = _scenario_one_sources()
    new_contract = ExportContract(NEW_SEASON, default_timeout=45)
    new_sources = [
        SourceSheet(
            s.sheet,
            NEW_SEASON,
            s.station,
            s.generation,
            s.field_present,
            s.field_value,
            s.signed,
            s.note,
        )
        for s in old_sources
    ]
    artifact = build_artifact(new_sources, new_contract)
    tampered = Artifact(
        artifact.contract,
        artifact.dict_export,
        [30, *artifact.array_export[1:]],
        artifact.manifest,
    )
    with pytest.raises(AssertionError, match="array position 0"):
        verify_artifact(new_sources, new_contract, tampered)


def test_d_cannot_be_backfilled_as_field_signoff():
    """D re-reads 30 but its origin is unknown, so no season may backfill a signoff."""
    for season, default in ((OLD_SEASON, 30), (NEW_SEASON, 45)):
        sources = [
            SourceSheet(
                s.sheet,
                season,
                s.station,
                s.generation,
                s.field_present,
                s.field_value,
                s.signed,
                s.note,
            )
            for s in _scenario_one_sources()
        ]
        contract = ExportContract(season, default_timeout=default)
        artifact = build_artifact(sources, contract)
        verify_artifact(sources, contract, artifact)

        d_sheet = next(s for s in sources if s.sheet == "D")
        assert d_sheet.provenance == UNKNOWN
        assert effective_timeout(d_sheet, contract) == 30
        assert not any(e.sheet == "D" for e in artifact.manifest)


# ---------------------------------------------------------------------
# Scenario two: two stations sharing paper number 17 across seasons
# ---------------------------------------------------------------------

PAPER_NO = "paper-17"
STATION_JIA = "station-jia"
STATION_YI = "station-yi"


def _station_17_sources(season: str) -> list:
    if season == OLD_SEASON:
        # Old season: jia explicitly signs 30, yi omits and takes the default.
        return [
            SourceSheet(
                PAPER_NO,
                season,
                STATION_JIA,
                2,
                True,
                30,
                signed=True,
                export_key=STATION_JIA,
            ),
            SourceSheet(PAPER_NO, season, STATION_YI, 2, False, export_key=STATION_YI),
        ]
    # New season: jia omits and takes the default, yi explicitly signs 45.
    return [
        SourceSheet(PAPER_NO, season, STATION_JIA, 3, False, export_key=STATION_JIA),
        SourceSheet(
            PAPER_NO,
            season,
            STATION_YI,
            3,
            True,
            45,
            signed=True,
            export_key=STATION_YI,
        ),
    ]


def _station_17_contract(season: str, default: int) -> ExportContract:
    # This business export uses a sparse dictionary without a timeout column.
    return ExportContract(season, default_timeout=default, dict_has_field=False)


def test_station_17_old_and_new_releases():
    """Each season's three exports verify independently: reads, dict, signoff count."""
    old_sources = _station_17_sources(OLD_SEASON)
    new_sources = _station_17_sources(NEW_SEASON)
    old_contract = _station_17_contract(OLD_SEASON, 30)
    new_contract = _station_17_contract(NEW_SEASON, 45)

    old_artifact = build_artifact(old_sources, old_contract)
    new_artifact = build_artifact(new_sources, new_contract)
    verify_artifact(old_sources, old_contract, old_artifact)
    verify_artifact(new_sources, new_contract, new_artifact)

    # The sparse dictionary has no timeout column in either season and keys by station.
    assert set(old_artifact.dict_export) == {STATION_JIA, STATION_YI}
    assert all(
        TIMEOUT_FIELD not in payload for payload in old_artifact.dict_export.values()
    )
    assert all(
        TIMEOUT_FIELD not in payload for payload in new_artifact.dict_export.values()
    )

    # Both stations read 45 this season: jia via default, yi via signature.
    jia, yi = new_sources
    assert effective_timeout(jia, new_contract) == 45
    assert effective_timeout(yi, new_contract) == 45
    assert new_artifact.array_export == [45, 45]

    # Each season has exactly one signoff, but attribution flips between them.
    assert [(e.station, e.value) for e in old_artifact.manifest] == [(STATION_JIA, 30)]
    assert [(e.station, e.value) for e in new_artifact.manifest] == [(STATION_YI, 45)]
    assert len(old_artifact.manifest) == len(new_artifact.manifest) == 1


def test_station_17_swap_attribution_with_same_reads_fails():
    """Reattributing the single signoff while reads and count stay equal must fail."""
    sources = _station_17_sources(NEW_SEASON)
    contract = _station_17_contract(NEW_SEASON, 45)
    artifact = build_artifact(sources, contract)

    tampered_manifest = [Signoff(PAPER_NO, NEW_SEASON, STATION_JIA, 3, 45)]
    tampered = Artifact(
        artifact.contract,
        artifact.dict_export,
        artifact.array_export,
        tampered_manifest,
    )
    # Reads and signoff count are unchanged; only attribution moves yi -> jia.
    assert tampered.array_export == artifact.array_export == [45, 45]
    assert len(tampered.manifest) == len(artifact.manifest) == 1
    with pytest.raises(AssertionError, match="manifest mismatch"):
        verify_artifact(sources, contract, tampered)


def test_proof_cannot_cross_station_or_season():
    """An old station-17 proof can be re-delivered but not substitute across stations."""
    old_sources = _station_17_sources(OLD_SEASON)
    new_sources = _station_17_sources(NEW_SEASON)
    old_contract = _station_17_contract(OLD_SEASON, 30)
    new_contract = _station_17_contract(NEW_SEASON, 45)
    old_artifact = build_artifact(old_sources, old_contract)
    new_artifact = build_artifact(new_sources, new_contract)

    registry = ProofRegistry()
    jia_old = next(s for s in old_sources if s.station == STATION_JIA)
    yi_new = next(s for s in new_sources if s.station == STATION_YI)
    registry.record(old_artifact.manifest[0])
    registry.record(new_artifact.manifest[0])

    # The same proof can be re-delivered and still cross-checks.
    assert registry.deliver(old_artifact, jia_old) == old_artifact.manifest[0]
    assert registry.deliver(old_artifact, jia_old) == old_artifact.manifest[0]

    jia_new = next(s for s in new_sources if s.station == STATION_JIA)
    yi_old = next(s for s in old_sources if s.station == STATION_YI)

    # New-season jia takes the default and has no proof on record.
    with pytest.raises(KeyError):
        registry.deliver(new_artifact, jia_new)
    # Old-season yi has no signoff either.
    with pytest.raises(KeyError):
        registry.deliver(old_artifact, yi_old)
    # New-season yi's proof exists on record but does not match the old manifest.
    with pytest.raises(AssertionError):
        registry.deliver(old_artifact, yi_new)


def test_disconnect_keeps_old_release_until_new_set_complete():
    """During an outage only the complete old release is usable; partial new is refused."""
    old_sources = _station_17_sources(OLD_SEASON)
    new_sources = _station_17_sources(NEW_SEASON)
    old_contract = _station_17_contract(OLD_SEASON, 30)
    new_contract = _station_17_contract(NEW_SEASON, 45)
    old_artifact = build_artifact(old_sources, old_contract)
    new_artifact = build_artifact(new_sources, new_contract)

    old_release = assemble_release(
        {
            "dict": old_artifact.dict_export,
            "array": old_artifact.array_export,
            "manifest": old_artifact.manifest,
        }
    )
    verify_artifact(
        old_sources,
        old_contract,
        Artifact(
            old_contract,
            old_release["dict"],
            old_release["array"],
            old_release["manifest"],
        ),
    )

    # New dictionary arrived but array and manifest have not: refuse the release.
    with pytest.raises(RuntimeError, match="missing pieces"):
        assemble_release({"dict": new_artifact.dict_export})

    # Once complete, all three new-season exports can be released together.
    new_release = assemble_release(
        {
            "dict": new_artifact.dict_export,
            "array": new_artifact.array_export,
            "manifest": new_artifact.manifest,
        }
    )
    verify_artifact(
        new_sources,
        new_contract,
        Artifact(
            new_contract,
            new_release["dict"],
            new_release["array"],
            new_release["manifest"],
        ),
    )


def test_mixed_new_dict_with_old_array_fails_but_full_new_set_passes():
    """A new dict paired with an old array fails, unlike a genuine full new release."""
    old_sources = _station_17_sources(OLD_SEASON)
    new_sources = _station_17_sources(NEW_SEASON)
    old_contract = _station_17_contract(OLD_SEASON, 30)
    new_contract = _station_17_contract(NEW_SEASON, 45)
    old_artifact = build_artifact(old_sources, old_contract)
    new_artifact = build_artifact(new_sources, new_contract)

    mismatched = Artifact(
        new_contract,
        new_artifact.dict_export,
        old_artifact.array_export,
        old_artifact.manifest,
    )
    with pytest.raises(AssertionError, match="array position"):
        verify_artifact(new_sources, new_contract, mismatched)

    # Control: a genuine full new-season release passes, and so does the old one.
    verify_artifact(new_sources, new_contract, new_artifact)
    verify_artifact(old_sources, old_contract, old_artifact)


@dataclass
class _PlainCarrier:
    """Confirms exports round-trip through a converter without custom types."""

    sheet: str
    value: int


def test_artifacts_roundtrip_through_converters(genconverter):
    """The raw export data structures round-trip and still verify independently."""
    sources = _scenario_one_sources()
    contract = ExportContract(OLD_SEASON, default_timeout=30)
    artifact = build_artifact(sources, contract)

    raw = genconverter.unstructure(artifact)
    rebuilt = genconverter.structure(raw, Artifact)
    verify_artifact(sources, contract, rebuilt)

    carrier = _PlainCarrier("B", artifact.array_export[1])
    assert (
        genconverter.structure(genconverter.unstructure(carrier), _PlainCarrier)
        == carrier
    )
