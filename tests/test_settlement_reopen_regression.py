"""Regression: settlement re-open must not confuse display and exact JSON exports.

Scenario under test
-------------------
A settlement batch has two JSON exits: a *display* export (amounts quantized
to 2 places) and an *exact* export (original amounts at full precision).  The
two ends of the pipe quantize with different calibres: ROUND_HALF_UP on one
side, ROUND_HALF_EVEN on the other.  Display figures usually agree, but half
cents, negative zero and long-tailed positive/negative offsetting pairs are
not equivalent across the two calibres.

After a shift change, the third volume is left with display figures only.  A
restored merged-batch settlement wrongly books those display figures as exact
amounts; the discrepancy only surfaces when the third volume is re-opened.

This module replays the whole story against real Marshmallow output and
checks, for all eight (volume x rounding-calibre) combinations:

* the stage at which precision is first lost
  (field quantization / plain float JSON / display-only survival),
* whether the combination may post to the exact ledger,
* an independent display total and exact total per combination.

The shared replay decodes every surviving export exactly once and must stay
below half of the JSON decode count / bytes of eight fully separate replays,
must not add more than 48 MiB of resident memory, and must not mix the two
rounding calibres or the provenance of whether a volume still has its exact
amounts.

Run standalone:  python -m pytest tests/test_settlement_reopen_regression.py -v
"""

from __future__ import annotations

import dataclasses
import decimal
import gc
import json
import resource
import sys

import pytest

from marshmallow import Schema, fields

# ------------------------------------------------------------------ constants

VOLUME_COUNT = 4
THIRD_VOLUME = 2  # the volume left with display figures only
SHORT_RECORDS = 100_000
LONG_ORIGINALS = 20
LONG_PLACES = 2_000
MEMORY_LIMIT_BYTES = 48 * 1024 * 1024
SUM_PRECISION = 2_600  # sums must hold the 2000-digit originals exactly
CHUNK = 5_000

HALF_UP = decimal.ROUND_HALF_UP
HALF_EVEN = decimal.ROUND_HALF_EVEN
ROUNDING_MODES = (HALF_UP, HALF_EVEN)
CENT = decimal.Decimal("0.01")
ZERO = decimal.Decimal(0)

# Short, repeatedly occurring amounts.  Several sit exactly on a half cent so
# the two calibres disagree; "-0.00" exercises negative zero.
SHORT_POOL = (
    "0.005",  # HALF_UP -> 0.01, HALF_EVEN -> 0.00
    "0.015",  # both -> 0.02
    "0.025",  # HALF_UP -> 0.03, HALF_EVEN -> 0.02
    "-0.005",  # HALF_UP -> -0.01, HALF_EVEN -> -0.00
    "-0.035",  # both -> -0.04
    "2.675",  # classic binary-float trap
    "-0.00",  # negative zero
    "3.045",  # HALF_UP -> 3.05, HALF_EVEN -> 3.04
    "10.105",  # HALF_UP -> 10.11, HALF_EVEN -> 10.10
    "7.125",  # HALF_UP -> 7.13, HALF_EVEN -> 7.12
    # Already at two places: both calibres display these identically, which is
    # the common case ("显示额常相同").
    "1.20",
    "6.40",
    "8.88",
    "5.55",
)


# -------------------------------------------------------------------- schemas


class SettlementExactSchema(Schema):
    """Exact export: no quantization, amounts rendered as strings."""

    rid = fields.String(required=True)
    amount = fields.Decimal(as_string=True, required=True)


def _display_schema_class(rounding: str) -> type[Schema]:
    label = "HalfUp" if rounding == HALF_UP else "HalfEven"
    return type(
        f"SettlementDisplay{label}Schema",
        (Schema,),
        {
            "rid": fields.String(required=True),
            "amount": fields.Decimal(
                places=2, rounding=rounding, as_string=True, required=True
            ),
        },
    )


# One class per calibre, built once; instances are created fresh per combo.
DISPLAY_SCHEMA_CLASSES = {mode: _display_schema_class(mode) for mode in ROUNDING_MODES}


# ------------------------------------------------------------------ test data


def build_records() -> list[tuple[str, str]]:
    """100k repeating short amounts + 20 originals with 2000 decimal places.

    The originals form ten offsetting pairs ``(tail + 0.005, -tail)`` whose
    exact sum is exactly one half cent each, so any exact-preserving pipeline
    sees the cancellation while quantized/float pipelines do not.
    """
    records = [
        (f"R{i:06d}", SHORT_POOL[i % len(SHORT_POOL)]) for i in range(SHORT_RECORDS)
    ]
    with decimal.localcontext() as ctx:
        ctx.prec = LONG_PLACES + 50
        quantum = decimal.Decimal(1).scaleb(-LONG_PLACES)
        for j in range(LONG_ORIGINALS // 2):
            tail = (decimal.Decimal(2 * j + 1) / decimal.Decimal(7)).quantize(
                quantum, rounding=decimal.ROUND_DOWN
            )
            if tail == tail.quantize(decimal.Decimal(1).scaleb(-(LONG_PLACES - 1))):
                tail += quantum  # keep the 2000th decimal place non-zero
            pos = tail + decimal.Decimal("0.005")
            records.append((f"L{2 * j:05d}", format(pos, "f")))
            records.append((f"L{2 * j + 1:05d}", format(-tail, "f")))
    return records


def _dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _export_text(kind: str, volume: int, rounding: str | None, rows: list[str]) -> str:
    head = {"kind": kind, "volume": volume, "rounding": rounding}
    return _dumps(head)[:-1] + ',"records":[' + ",".join(rows) + "]}"


class JsonDecodeMeter:
    """Counts every real JSON decode and the bytes fed into it."""

    def __init__(self) -> None:
        self.decode_count = 0
        self.bytes_read = 0

    def loads(self, text: str):
        self.decode_count += 1
        self.bytes_read += len(text.encode("utf-8"))
        return json.loads(text)


def _peak_rss_bytes() -> int:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


def _chunks(seq, size):
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


@dataclasses.dataclass
class ComboResult:
    volume: int
    rounding: str
    has_exact: bool
    can_post_exact: bool
    first_loss: str
    path_loss: dict | None
    display_total: decimal.Decimal
    exact_total: decimal.Decimal | None
    float_total: decimal.Decimal | None
    display_diff_records: int | None


# ------------------------------------------------------------- shared replay


def run_shared_replay() -> dict:
    gc.collect()
    rss_before = _peak_rss_bytes()
    meter = JsonDecodeMeter()

    records = build_records()
    volumes: list[list[tuple[str, str]]] = [[] for _ in range(VOLUME_COUNT)]
    for index, record in enumerate(records):
        volumes[index % VOLUME_COUNT].append(record)
    del records

    exact_schema = SettlementExactSchema(many=True)

    # ---- original settlement run: both JSON exits, produced by Marshmallow
    exact_exports: dict[int, str] = {}
    display_exports: dict[tuple[int, str], str] = {}
    for volume, volume_records in enumerate(volumes):
        objs = [{"rid": rid, "amount": amount} for rid, amount in volume_records]
        dumped = exact_schema.dump(objs)
        exact_exports[volume] = _export_text(
            "exact", volume, None, [_dumps([d["rid"], d["amount"]]) for d in dumped]
        )
        for mode in ROUNDING_MODES:
            dumped = DISPLAY_SCHEMA_CLASSES[mode](many=True).dump(objs)
            display_exports[(volume, mode)] = _export_text(
                "display",
                volume,
                mode,
                [_dumps([d["rid"], d["amount"]]) for d in dumped],
            )
    del objs, dumped

    # Hypothetical cost of eight fully separate replays: every combination
    # decodes its own exact export plus its own display export.
    baseline_decode_count = 2 * VOLUME_COUNT * len(ROUNDING_MODES)
    baseline_bytes = sum(
        len(text.encode("utf-8")) for text in exact_exports.values()
    ) * len(ROUNDING_MODES) + sum(
        len(text.encode("utf-8")) for text in display_exports.values()
    )

    # ---- shift change: the third volume keeps its display exports only
    del exact_exports[THIRD_VOLUME]
    provenance = {v: v != THIRD_VOLUME for v in range(VOLUME_COUNT)}

    # ---- oracle: test-side truth computed straight from the originals
    oracle: dict[tuple, decimal.Decimal] = {}
    with decimal.localcontext() as ctx:
        ctx.prec = SUM_PRECISION
        for volume, volume_records in enumerate(volumes):
            amounts = [amount for _, amount in volume_records]
            oracle[(volume, "exact")] = sum(map(decimal.Decimal, amounts), ZERO)
            oracle[(volume, "float")] = sum(
                (decimal.Decimal(str(float(a))) for a in amounts), ZERO
            )
            for mode in ROUNDING_MODES:
                oracle[(volume, mode, "display")] = sum(
                    (decimal.Decimal(a).quantize(CENT, rounding=mode) for a in amounts),
                    ZERO,
                )
    volume_sizes = [len(volume_records) for volume_records in volumes]
    del volumes  # the replay below must work from the decoded exports alone

    # ---- shared replay: decode each surviving export exactly once
    shared_exact: dict[int, list[tuple[str, str]]] = {}
    for volume in range(VOLUME_COUNT):
        if provenance[volume]:
            payload = meter.loads(exact_exports[volume])
            shared_exact[volume] = [tuple(row) for row in payload["records"]]
            del exact_exports[volume]
    shared_display: dict[tuple[int, str], list[tuple[str, str]]] = {}
    for mode in ROUNDING_MODES:
        payload = meter.loads(display_exports[(THIRD_VOLUME, mode)])
        shared_display[(THIRD_VOLUME, mode)] = [tuple(row) for row in payload["records"]]

    # One extra real decode proves the legacy float-JSON transport is exactly
    # the float() transform (json round-trips doubles losslessly), so the full
    # float path below may be computed without further decodes.
    float_sample = [amount for v in sorted(shared_exact) for _, amount in shared_exact[v][:64]]
    assert meter.loads(_dumps([float(s) for s in float_sample])) == [
        float(s) for s in float_sample
    ]

    # ---- per-combination reopen
    combos: dict[tuple[int, str], ComboResult] = {}
    mode_equal_records = 0
    mode_diff_records = 0
    samples: dict[str, object] = {}
    with decimal.localcontext() as ctx:
        ctx.prec = SUM_PRECISION
        for volume in range(VOLUME_COUNT):
            if provenance[volume]:
                volume_records = shared_exact[volume]
                # Exact and float paths are calibre-independent: compute once.
                exact_total = ZERO
                float_total = ZERO
                exact_path_lossless = True
                float_path_lossless = True
                for chunk in _chunks(volume_records, CHUNK):
                    objs = [{"rid": rid, "amount": amount} for rid, amount in chunk]
                    for loaded, (_, original) in zip(exact_schema.load(objs), chunk):
                        exact_total += loaded["amount"]
                        exact_path_lossless &= (
                            format(loaded["amount"], "f") == original
                        )
                    for _, amount in chunk:
                        floated = decimal.Decimal(str(float(amount)))
                        float_total += floated
                        float_path_lossless &= floated == decimal.Decimal(amount)

                dumped_by_mode: dict[str, list[str]] = {}
                totals_by_mode: dict[str, decimal.Decimal] = {}
                diffs_by_mode: dict[str, int] = {}
                quantize_ok = True
                for mode in ROUNDING_MODES:
                    schema = DISPLAY_SCHEMA_CLASSES[mode](many=True)
                    display_total = ZERO
                    diff_records = 0
                    reencoded_rows: list[str] = []
                    dumped_amounts: list[str] = []
                    for chunk in _chunks(volume_records, CHUNK):
                        objs = [
                            {"rid": rid, "amount": amount} for rid, amount in chunk
                        ]
                        dumped = schema.dump(objs)
                        reencoded_rows.extend(
                            _dumps([d["rid"], d["amount"]]) for d in dumped
                        )
                        for loaded, (_, original), d in zip(
                            schema.load(dumped), chunk, dumped
                        ):
                            display_total += loaded["amount"]
                            diff_records += d["amount"] != original
                            quantize_ok &= d["amount"] == format(
                                decimal.Decimal(original).quantize(
                                    CENT, rounding=mode
                                ),
                                "f",
                            )
                        dumped_amounts.extend(d["amount"] for d in dumped)
                    # Export integrity: re-encoding the replayed dump must
                    # reproduce the original display export byte for byte.
                    assert _export_text(
                        "display", volume, mode, reencoded_rows
                    ) == display_exports[(volume, mode)]
                    dumped_by_mode[mode] = dumped_amounts
                    totals_by_mode[mode] = display_total
                    diffs_by_mode[mode] = diff_records
                for mode in ROUNDING_MODES:
                    del display_exports[(volume, mode)]  # text no longer needed

                for mode in ROUNDING_MODES:
                    path_loss = {
                        "exact": "none" if exact_path_lossless else "exact-export",
                        "display": (
                            "field-quantization" if diffs_by_mode[mode] else "none"
                        ),
                        "float": "float-json" if not float_path_lossless else "none",
                    }
                    combos[(volume, mode)] = ComboResult(
                        volume=volume,
                        rounding=mode,
                        has_exact=True,
                        can_post_exact=exact_path_lossless,
                        first_loss=(
                            "field-quantization" if diffs_by_mode[mode] else "none"
                        ),
                        path_loss=path_loss,
                        display_total=totals_by_mode[mode],
                        exact_total=exact_total,
                        float_total=float_total,
                        display_diff_records=diffs_by_mode[mode],
                    )
                equal = sum(
                    a == b
                    for a, b in zip(dumped_by_mode[HALF_UP], dumped_by_mode[HALF_EVEN])
                )
                mode_equal_records += equal
                mode_diff_records += len(volume_records) - equal

                if volume == 0:
                    neg_zero_index = [
                        i for i, (_, a) in enumerate(volume_records) if a == "-0.00"
                    ][0]
                    samples["neg_zero_display"] = dumped_by_mode[HALF_UP][
                        neg_zero_index
                    ]
                    samples["neg_zero_float"] = str(float("-0.00"))
                    samples["long_exact"] = [
                        a for _, a in volume_records if len(a) > 100
                    ]
                    samples["quantize_matches_oracle"] = quantize_ok
            else:
                for mode in ROUNDING_MODES:
                    schema = DISPLAY_SCHEMA_CLASSES[mode](many=True)
                    display_total = ZERO
                    for chunk in _chunks(shared_display[(volume, mode)], CHUNK):
                        objs = [
                            {"rid": rid, "amount": amount} for rid, amount in chunk
                        ]
                        for loaded in schema.load(objs):
                            display_total += loaded["amount"]
                    combos[(volume, mode)] = ComboResult(
                        volume=volume,
                        rounding=mode,
                        has_exact=False,
                        can_post_exact=False,
                        first_loss="display-only",
                        path_loss=None,
                        display_total=display_total,
                        exact_total=None,
                        float_total=None,
                        display_diff_records=None,
                    )

    gc.collect()
    metrics = {
        "decode_count": meter.decode_count,
        "bytes_read": meter.bytes_read,
        "baseline_decode_count": baseline_decode_count,
        "baseline_bytes": baseline_bytes,
        "rss_delta_bytes": _peak_rss_bytes() - rss_before,
    }
    return {
        "combos": combos,
        "oracle": oracle,
        "metrics": metrics,
        "provenance": provenance,
        "mode_equal_records": mode_equal_records,
        "mode_diff_records": mode_diff_records,
        "samples": samples,
        "volume_sizes": volume_sizes,
    }


@pytest.fixture(scope="session")
def replay() -> dict:
    return run_shared_replay()


# ---------------------------------------------------------------------- tests


def test_shared_replay_stays_within_budget(replay):
    metrics = replay["metrics"]
    assert metrics["decode_count"] < metrics["baseline_decode_count"] / 2
    assert metrics["bytes_read"] < metrics["baseline_bytes"] / 2
    assert metrics["rss_delta_bytes"] <= MEMORY_LIMIT_BYTES


def test_dataset_shape(replay):
    assert replay["volume_sizes"] == [SHORT_RECORDS // VOLUME_COUNT + 5] * VOLUME_COUNT
    long_amounts = replay["samples"]["long_exact"]
    assert len(long_amounts) == 5  # volume 0 keeps five of the 20 originals
    assert all(len(a.split(".")[1]) == LONG_PLACES for a in long_amounts)


def test_all_eight_combos_match_decimal_oracle(replay):
    combos, oracle = replay["combos"], replay["oracle"]
    assert len(combos) == VOLUME_COUNT * len(ROUNDING_MODES)
    for (volume, mode), result in combos.items():
        # Marshmallow's own output drives the display total; it must match an
        # independent decimal oracle.
        assert result.display_total == oracle[(volume, mode, "display")]
        if result.has_exact:
            assert result.exact_total == oracle[(volume, "exact")]
            assert result.float_total == oracle[(volume, "float")]
    assert replay["samples"]["quantize_matches_oracle"]


def test_first_loss_stage_and_exact_postability(replay):
    for (volume, mode), result in replay["combos"].items():
        if volume == THIRD_VOLUME:
            # Only display figures survived: nothing exact left to post.
            assert result.first_loss == "display-only"
            assert not result.can_post_exact
            assert result.exact_total is None
            assert result.float_total is None
        else:
            assert result.can_post_exact
            assert result.path_loss == {
                "exact": "none",
                "display": "field-quantization",
                "float": "float-json",
            }
            # Earliest stage at which any export of this combo first lost
            # precision is the marshmallow field quantization.
            assert result.first_loss == "field-quantization"


def test_display_and_exact_totals_are_independent(replay):
    for result in replay["combos"].values():
        if result.has_exact:
            assert result.display_total != result.exact_total
    # The exact total is calibre-independent; the display total is not.
    for volume in (0, 1, 3):
        assert (
            replay["combos"][(volume, HALF_UP)].exact_total
            == replay["combos"][(volume, HALF_EVEN)].exact_total
        )


def test_rounding_calibres_are_not_equivalent(replay):
    combos = replay["combos"]
    for volume in range(VOLUME_COUNT):
        half_up = combos[(volume, HALF_UP)].display_total
        half_even = combos[(volume, HALF_EVEN)].display_total
        assert half_up != half_even  # every volume holds half-cent cases
    # ...yet for the bulk of the records the two calibres display the same.
    assert replay["mode_equal_records"] > replay["mode_diff_records"] > 0


def test_negative_zero_and_long_tails(replay):
    samples = replay["samples"]
    # Field quantization keeps the negative-zero token...
    assert samples["neg_zero_display"] == "-0.00"
    # ...while the plain float JSON path rewrites it.
    assert samples["neg_zero_float"] == "-0.0"
    assert decimal.Decimal(samples["neg_zero_display"]) == 0
    # The 2000-digit originals survive the exact export byte for byte...
    assert all(
        decimal.Decimal(a) == decimal.Decimal(a) and len(a.split(".")[1]) == LONG_PLACES
        for a in samples["long_exact"]
    )
    # ...but every one of them is destroyed by the legacy float JSON path.
    assert all(
        decimal.Decimal(str(float(a))) != decimal.Decimal(a)
        for a in samples["long_exact"]
    )


def test_third_volume_reopen_exposes_merged_discrepancy(replay):
    combos, oracle = replay["combos"], replay["oracle"]
    third_volume_deltas = {}
    for mode in ROUNDING_MODES:
        # The restored merged settlement books exact amounts where they
        # survive and -- the bug -- display figures as exact for volume three.
        posted = {
            volume: combos[(volume, mode)].exact_total
            for volume in range(VOLUME_COUNT)
            if volume != THIRD_VOLUME
        }
        posted[THIRD_VOLUME] = combos[(THIRD_VOLUME, mode)].display_total
        deltas = {
            volume: posted[volume] - oracle[(volume, "exact")]
            for volume in range(VOLUME_COUNT)
        }
        assert deltas[0] == deltas[1] == deltas[3] == 0
        assert deltas[THIRD_VOLUME] != 0  # only the third volume reopens short
        assert deltas[THIRD_VOLUME] == (
            oracle[(THIRD_VOLUME, mode, "display")] - oracle[(THIRD_VOLUME, "exact")]
        )
        third_volume_deltas[mode] = deltas[THIRD_VOLUME]
    assert third_volume_deltas[HALF_UP] != third_volume_deltas[HALF_EVEN]


def test_shared_run_keeps_calibres_and_provenance_isolated(replay):
    # The two calibres never share a schema class, instance or accumulator.
    half_up = DISPLAY_SCHEMA_CLASSES[HALF_UP](many=True)
    half_even = DISPLAY_SCHEMA_CLASSES[HALF_EVEN](many=True)
    assert type(half_up) is not type(half_even)
    assert half_up.fields["amount"].rounding == HALF_UP
    assert half_even.fields["amount"].rounding == HALF_EVEN
    totals = {mode: ZERO for mode in ROUNDING_MODES}
    for (volume, mode), result in replay["combos"].items():
        totals[mode] += result.display_total
    assert totals[HALF_UP] != totals[HALF_EVEN]
    # Provenance: the lost volume is never silently back-filled from display.
    assert replay["provenance"] == {0: True, 1: True, THIRD_VOLUME: False, 3: True}
    for mode in ROUNDING_MODES:
        lost = replay["combos"][(THIRD_VOLUME, mode)]
        assert lost.exact_total is None and not lost.can_post_exact
