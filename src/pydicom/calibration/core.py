# Copyright 2008-2026 pydicom authors. See LICENSE file for details.
"""Core data model and algorithms for the calibration workflow."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from fractions import Fraction
from typing import Any, TYPE_CHECKING
from collections.abc import Iterable, Sequence

from pydicom.dataset import Dataset

if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path


class CalibrationError(Exception):
    """Raised for invalid calibration input."""


# ---------------------------------------------------------------------------
# Parsing of raw DS text
# ---------------------------------------------------------------------------

# A DS coefficient may carry non-significant leading/trailing spaces, an
# optional sign, a mantissa and an optional exponent.  Empty text is an
# explicitly empty coefficient, which is distinct from a valid zero.
_EMPTY_TOKENS = {"", "null", "none"}


def _parse_ds_text(text: str | None) -> Decimal | None:
    """Return the exact decimal value for a raw DS string.

    ``None`` or a blank string represents an explicit empty coefficient and
    returns ``None``.  Valid zeros (``"0"``, ``"0.00"``, ``"-0.0"``) return a
    :class:`Decimal` zero, never ``None``.
    """
    if text is None:
        return None

    stripped = text.strip()
    if stripped == "" or stripped.lower() in _EMPTY_TOKENS:
        return None

    try:
        value = Decimal(stripped)
    except (InvalidOperation, ValueError) as exc:
        raise CalibrationError(
            f"Invalid decimal string {text!r} for a calibration coefficient"
        ) from exc

    if not value.is_finite():
        raise CalibrationError(
            f"Non-finite decimal string {text!r} is not a valid calibration coefficient"
        )

    return value


def _is_zero(value: Decimal | None) -> bool:
    """Return ``True`` for a valid zero coefficient (including ``-0``)."""
    return value is not None and value.is_zero()


# ---------------------------------------------------------------------------
# Approved pairwise intervals
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovedInterval:
    """A calibration-bench approved interval for a pair of coefficients.

    The interval approves a pair ``(a, b)`` when ``a_min <= a <= a_max`` and
    ``b_min <= b <= b_max``.  Only combinations listed in the bench's table may
    be used; the bounds are inclusive.

    Parameters
    ----------
    a_min, a_max : Decimal or str or int or float
        Lower and upper inclusive bound for the first coefficient.
    b_min, b_max : Decimal or str or int or float
        Lower and upper inclusive bound for the second coefficient.
    """

    a_min: Decimal
    a_max: Decimal
    b_min: Decimal
    b_max: Decimal

    def __post_init__(self) -> None:
        for name in ("a_min", "a_max", "b_min", "b_max"):
            value = getattr(self, name)
            object.__setattr__(self, name, _as_decimal(value, name))
        if self.a_min > self.a_max or self.b_min > self.b_max:
            raise CalibrationError("Approved interval minimum exceeds maximum")

    def contains(self, a: Decimal, b: Decimal) -> bool:
        """Return ``True`` if the pair lies within this interval (inclusive)."""
        return self.a_min <= a <= self.a_max and self.b_min <= b <= self.b_max

    def contains_first(self, value: Decimal) -> bool:
        """Return ``True`` if `value` lies in the first coefficient's range."""
        return self.a_min <= value <= self.a_max

    def contains_second(self, value: Decimal) -> bool:
        """Return ``True`` if `value` lies in the second coefficient's range."""
        return self.b_min <= value <= self.b_max


def _as_decimal(value: Any, name: str = "value") -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise CalibrationError(f"{name} cannot be a bool")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CalibrationError(f"{name} is not a valid decimal: {value!r}") from exc
    if not result.is_finite():
        raise CalibrationError(f"{name} must be finite, got {value!r}")
    return result


# ---------------------------------------------------------------------------
# Coefficient evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoefficientResult:
    """The per-coefficient outcome of a calibration evaluation.

    Parameters
    ----------
    index : int
        Zero-based position in the original multi-valued element.
    text : str or None
        The original DS text (``None`` for an explicit empty entry).
    value : Decimal or None
        The parsed value, ``None`` when explicitly empty.
    tolerance : Decimal
        The absolute allowed error for this coefficient.
    accepted : bool
        Whether the coefficient is present, finite and within tolerance.
    reason : str or None
        A human readable explanation when `accepted` is ``False``.
    """

    index: int
    text: str | None
    value: Decimal | None
    tolerance: Decimal
    accepted: bool
    reason: str | None

    @property
    def numeric(self) -> bool:
        """Return ``True`` when a decimal value could be parsed."""
        return self.value is not None


@dataclass(frozen=True)
class EvaluationResult:
    """The result of evaluating a multi-valued **DS** element.

    Attributes
    ----------
    coefficients : list[CoefficientResult]
        Per-coefficient outcomes, preserving the original order.
    status : str
        One of ``"ok"``, ``"rejected"`` or ``"ambiguous"``.
    approved_index : int or None
        Index into ``intervals`` of the approved interval that accepted the
        item, or ``None``.
    approved_pair : tuple[Decimal, Decimal] or None
        The accepted pair, or ``None``.
    reason : str or None
        Why the item was rejected or considered ambiguous.
    intervals : tuple[ApprovedInterval, ...]
        The intervals that were supplied for evaluation.
    """

    coefficients: list[CoefficientResult]
    status: str
    approved_index: int | None
    approved_pair: tuple[Decimal, Decimal] | None
    reason: str | None
    intervals: tuple[ApprovedInterval, ...]

    @property
    def ok(self) -> bool:
        """Return ``True`` when every coefficient and the pair are approved."""
        return self.status == "ok"


def evaluate(
    values: Sequence[str | None] | str | None,
    tolerances: Sequence[Any] | Any,
    intervals: Sequence[ApprovedInterval],
) -> EvaluationResult:
    """Evaluate a multi-valued **DS** item against tolerances and intervals.

    Each coefficient must parse, must not be explicitly empty and must lie
    within its own allowed absolute error (measured from the closest value in
    the approved interval table).  The accepted pair must also lie within one
    of the table's approved intervals.  When both coefficients are individually
    acceptable but no single approved interval contains the pair, the item is
    reported as ``"ambiguous"`` with the original values and reason.

    Parameters
    ----------
    values : sequence of str or str, optional
        Raw DS text in the original order.  ``None`` or blank entries are
        explicit empty coefficients.
    tolerances : sequence of Decimal or Decimal
        Per-coefficient allowed absolute error, in the same order (a single
        value is used for every coefficient).
    intervals : sequence of ApprovedInterval
        Pairs approved by the calibration bench, in the table's order.

    Returns
    -------
    EvaluationResult
    """
    texts = _split_texts(values)
    tol = _split_tolerances(tolerances, len(texts))
    approved = tuple(intervals)
    if not approved:
        raise CalibrationError("At least one approved interval is required")

    coefficients: list[CoefficientResult] = []

    for index, (text, tolerance) in enumerate(zip(texts, tol)):
        value = _parse_ds_text(text)
        accepted = True
        reason: str | None = None
        if value is None:
            accepted = False
            reason = "explicit empty coefficient"
        else:
            # Each coefficient position is judged against its own position in
            # the approved pair: the first coefficient uses the interval's
            # first bounds, the second coefficient its second bounds.
            if index == 0:
                errors = [_closest_error(value, approved, 0)]
            elif index == 1:
                errors = [_closest_error(value, approved, 1)]
            else:
                errors = [
                    _closest_error(value, approved, 0),
                    _closest_error(value, approved, 1),
                ]
            if all(error[0] > tolerance for error in errors):
                accepted = False
                reason = (
                    "no approved value lies within the allowed error "
                    f"({tolerance}) of the original value"
                )

        coefficients.append(
            CoefficientResult(
                index=index,
                text=None if text is None else text,
                value=value,
                tolerance=tolerance,
                accepted=accepted,
                reason=reason,
            )
        )

    rejected = [c for c in coefficients if not c.accepted]
    if rejected:
        details = "; ".join(
            f"coefficient {c.index + 1} = {c.text!r}: {c.reason}" for c in rejected
        )
        return EvaluationResult(
            coefficients=coefficients,
            status="rejected",
            approved_index=None,
            approved_pair=None,
            reason=details,
            intervals=approved,
        )

    # Pair the first two numeric coefficients; this is the pair the bench's
    # table is keyed by.  A single-coefficient item has no pair constraint.
    numeric = [c for c in coefficients if c.numeric]
    if len(numeric) == 1:
        return EvaluationResult(
            coefficients=coefficients,
            status="ok",
            approved_index=None,
            approved_pair=None,
            reason=None,
            intervals=approved,
        )

    if len(numeric) < 2:
        return EvaluationResult(
            coefficients=coefficients,
            status="rejected",
            approved_index=None,
            approved_pair=None,
            reason="no numeric coefficient is available",
            intervals=approved,
        )

    first_value = numeric[0].value
    second_value = numeric[1].value
    assert first_value is not None and second_value is not None
    tol_a = numeric[0].tolerance
    tol_b = numeric[1].tolerance

    # The same approved interval must be able to accommodate both values,
    # allowing each to be adjusted within its own tolerance and stay inside
    # the interval's bounds.
    for interval_index, interval in enumerate(approved):
        first_error = _closest_error(first_value, [interval], 0)[0]
        second_error = _closest_error(second_value, [interval], 1)[0]
        if first_error <= tol_a and second_error <= tol_b:
            pair = (
                _snap(first_value, interval.a_min, interval.a_max),
                _snap(second_value, interval.b_min, interval.b_max),
            )
            return EvaluationResult(
                coefficients=coefficients,
                status="ok",
                approved_index=interval_index,
                approved_pair=pair,
                reason=None,
                intervals=approved,
            )

    return EvaluationResult(
        coefficients=coefficients,
        status="ambiguous",
        approved_index=None,
        approved_pair=None,
        reason=(
            "both coefficients are within their individual allowed errors but "
            "no approved interval can accommodate the pair; original values "
            f"are ({first_value}, {second_value})"
        ),
        intervals=approved,
    )


def _snap(value: Decimal, low: Decimal, high: Decimal) -> Decimal:
    """Return `value`, clamped into ``[low, high]`` if necessary."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def _closest_error(
    value: Decimal, intervals: Sequence[ApprovedInterval], slot: int
) -> tuple[Decimal, Decimal, ApprovedInterval]:
    """Return (distance, closest approved value, interval) for `slot`."""
    best: tuple[Decimal, Decimal, ApprovedInterval] | None = None
    for interval in intervals:
        low = interval.a_min if slot == 0 else interval.b_min
        high = interval.a_max if slot == 0 else interval.b_max
        if low <= value <= high:
            candidate = (Decimal(0), value, interval)
        else:
            boundary = low if value < low else high
            candidate = (abs(value - boundary), boundary, interval)
        if best is None or candidate[0] < best[0]:
            best = candidate
    assert best is not None
    return best


def _split_texts(values: Sequence[str | None] | str | None) -> list[str | None]:
    if values is None:
        return [None]
    if isinstance(values, str):
        return values.split("\\")
    return list(values)


def _split_tolerances(tolerances: Sequence[Any] | Any, count: int) -> list[Decimal]:
    if isinstance(tolerances, Sequence) and not isinstance(tolerances, str | bytes):
        if len(tolerances) != count:
            raise CalibrationError(
                f"Expected {count} tolerances, got {len(tolerances)}"
            )
        return [_as_decimal(t, "tolerance") for t in tolerances]
    return [_as_decimal(tolerances, "tolerance") for _ in range(count)]


# ---------------------------------------------------------------------------
# Archive helpers
# ---------------------------------------------------------------------------


def archive_dataset(
    dataset: Dataset, ds_tags: Iterable[int | str | tuple[int, int]] | None = None
) -> dict[str, Any]:
    """Return a DICOM JSON archive of `dataset` with DS text preserved.

    Parameters
    ----------
    dataset : Dataset
        Source dataset (a device bench DICOM header).
    ds_tags : iterable, optional
        Restrict the archive to these tags.  The default archives every
        element in `dataset`.

    Returns
    -------
    dict
        The DICOM JSON model.  **DS** elements carry the standard numeric
        ``"Value"`` and a ``"OriginalValue"`` list with the exact decimal text.
    """
    if ds_tags is not None:
        dataset = dataset.copy()
        for elem in list(dataset):
            if elem.tag not in {_tag(t) for t in ds_tags}:
                del dataset[elem.tag]

    return dataset.to_json_dict()


def archive_dicom(
    source: str | Path | bytes | Dataset,
    destination: str | Path | None = None,
    ds_tags: Iterable[int | str | tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Archive a DICOM file's header as JSON and optionally write it to disk.

    Parameters
    ----------
    source : path-like, bytes or Dataset
        DICOM file to read, or an in-memory dataset.
    destination : path-like, optional
        If given, the JSON model is written there with :func:`json.dump`.
    ds_tags : iterable, optional
        Restrict the archive to these tags.

    Returns
    -------
    dict
        The archived DICOM JSON model.
    """
    from pydicom import dcmread

    if isinstance(source, Dataset):
        dataset = source
    else:
        dataset = dcmread(source)

    archive = archive_dataset(dataset, ds_tags)
    if destination is not None:
        with open(destination, "w", encoding="utf-8") as f:
            json.dump(archive, f, ensure_ascii=False)
    return archive


def load_archive(
    source: str | Path | bytes | dict[str, Any],
    ds_tags: Iterable[int | str] | None = None,
) -> Dataset:
    """Read back a JSON archive produced by :func:`archive_dicom`.

    The archive may have been through an ordinary :func:`json.loads` /
    :func:`json.dumps` round trip; the original DS text is restored.

    Parameters
    ----------
    source : path-like, bytes or dict
        JSON archive to read.
    ds_tags : iterable, optional
        Restrict the resulting dataset to these tags.

    Returns
    -------
    Dataset
    """
    if isinstance(source, dict):
        model = source
    elif isinstance(source, bytes | bytearray):
        model = json.loads(source)
    else:
        with open(source, encoding="utf-8") as f:
            model = json.load(f)

    dataset = Dataset.from_json(model)
    if ds_tags is not None:
        wanted = {_tag(t) for t in ds_tags}
        for elem in list(dataset):
            if elem.tag not in wanted:
                del dataset[elem.tag]
    return dataset


def _tag(tag: int | str | tuple[int, int]) -> Any:
    from pydicom.tag import Tag

    return Tag(tag)


# ---------------------------------------------------------------------------
# Delivery to two legacy terminals
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TerminalProfile:
    """A legacy terminal's approved interval table and writable precision.

    Parameters
    ----------
    name : str
        A label for the terminal (used in result reporting).
    intervals : sequence of ApprovedInterval
        Pairs approved by this terminal, in the terminal's table order.
    max_characters : int, optional
        Maximum characters in one DS text value (the DICOM limit is 16, but a
        legacy terminal may accept fewer).
    max_decimals : int or None, optional
        Maximum number of digits after the decimal point, or ``None`` for no
        fixed limit.
    """

    name: str
    intervals: tuple[ApprovedInterval, ...]
    max_characters: int = 16
    max_decimals: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "intervals", tuple(self.intervals))
        if not self.intervals:
            raise CalibrationError(f"Terminal {self.name!r} has no approved intervals")
        if self.max_characters <= 0:
            raise CalibrationError("max_characters must be positive")

    def quantize(self, value: Decimal) -> Decimal:
        """Round `value` to the terminal's writable decimal precision."""
        if self.max_decimals is None:
            return value
        return value.quantize(
            Decimal(1).scaleb(-self.max_decimals), rounding=ROUND_HALF_EVEN
        )

    def format(self, value: Decimal) -> str:
        """Return a DS string for `value` that this terminal can write."""
        text = self._fixed_point(value)
        if text is None:
            return self._scientific(value)
        if len(text) <= self.max_characters:
            return text
        return self._scientific(value)

    def _fixed_point(self, value: Decimal) -> str | None:
        """Format without an exponent, honouring `max_decimals`.

        Returns ``None`` when the value needs more decimal places than the
        terminal supports.
        """
        if self.max_decimals is not None:
            quantized = value.quantize(
                Decimal(1).scaleb(-self.max_decimals), rounding=ROUND_HALF_EVEN
            )
            if quantized != value:
                return None
            text = format(quantized, "f")
        else:
            text = format(value, "f")

        if "." in text:
            text = text.rstrip("0").rstrip(".")
        if text in ("", "-", "-0"):
            text = "0"
        return text

    def _scientific(self, value: Decimal) -> str:
        """Format using scientific notation within the character limit."""
        candidates = [format(value.normalize(), "e"), format(value, "e")]
        for candidate in candidates:
            mantissa, exp = candidate.split("e")
            if "." in mantissa:
                mantissa = mantissa.rstrip("0").rstrip(".")
            text = f"{mantissa}e{int(exp)}"
            if len(text) <= self.max_characters:
                return text
        raise CalibrationError(
            f"Terminal {self.name!r} cannot express {value} within "
            f"{self.max_characters} characters"
        )


@dataclass(frozen=True)
class DeliveryResult:
    """The delivery outcome for a single terminal.

    Attributes
    ----------
    terminal : str
        Terminal name.
    values : tuple[Decimal, Decimal] or None
        The two decimal values the terminal actually reads from the native
        file, or ``None`` when delivery is withheld.
    texts : tuple[str, str] or None
        The two DS strings written for the terminal.
    filename : str or None
        Path of the native DICOM file, when written.
    approved_index : int or None
        Index of the terminal's approved interval that accepted the pair.
    status : str
        ``"delivered"`` or ``"held"``.
    reason : str or None
        Why delivery was withheld.
    """

    terminal: str
    values: tuple[Decimal, Decimal] | None
    texts: tuple[str, str] | None
    filename: str | None
    approved_index: int | None
    status: str
    reason: str | None

    @property
    def value(self) -> Decimal | None:
        """The first delivered value (``None`` when withheld)."""
        return None if self.values is None else self.values[0]

    @property
    def text(self) -> str | None:
        """The first delivered DS string (``None`` when withheld)."""
        return None if self.texts is None else self.texts[0]

    @property
    def delivered(self) -> bool:
        """Return ``True`` when the terminal file was produced."""
        return self.status == "delivered"


@dataclass(frozen=True)
class GroupDeliveryResult:
    """The joint delivery outcome for both terminals.

    Attributes
    ----------
    group_id : str
        Identifier of the calibration group.
    pair : tuple[Decimal, Decimal]
        The source pair requested for the group.
    common_pair : tuple[Decimal, Decimal] or None
        The single decimal pair both terminal files decode to.
    terminals : list[DeliveryResult]
        Per-terminal outcomes.
    status : str
        ``"delivered"``, ``"held"`` (both files withheld pending review), or
        ``"partial"``.
    reason : str or None
    """

    group_id: str
    pair: tuple[Decimal, Decimal]
    common_pair: tuple[Decimal, Decimal] | None
    terminals: list[DeliveryResult]
    status: str
    reason: str | None

    @property
    def delivered(self) -> bool:
        return self.status == "delivered"


def _writable_texts(
    value: Decimal, profile: TerminalProfile, tolerance: Decimal
) -> list[str]:
    """Return DS texts `profile` can write which read back within tolerance."""
    texts: list[str] = []
    for candidate in _reading_candidates(value, profile, tolerance):
        try:
            text = profile.format(candidate)
        except CalibrationError:
            continue
        if len(text) > profile.max_characters:
            continue
        read_back = _parse_ds_text(text)
        if read_back is None or read_back != candidate:
            continue
        if abs(read_back - value) > tolerance:
            continue
        texts.append(text)
    return texts


def _reading_candidates(
    value: Decimal, profile: TerminalProfile, tolerance: Decimal
) -> list[Decimal]:
    """Values within `tolerance` of `value` at the terminal's precision."""
    low = value - tolerance
    high = value + tolerance
    decimals = profile.max_decimals

    if decimals is not None:
        scale = Decimal(1).scaleb(-decimals)
        low = (low / scale).to_integral_value(rounding="ROUND_CEILING") * scale
        count = int((high - low) / scale)
        if count <= 2000:
            return [low + scale * i for i in range(count + 1)]
        return [low + (high - low) * Fraction(i, 1000) for i in range(1001)]

    # No fixed decimal limit: try short round values first, then a fine grid.
    candidates = [value]
    for exponent in range(-6, 7):
        step = Decimal(1).scaleb(exponent)
        low = ((value - tolerance) / step).to_integral_value(
            rounding="ROUND_CEILING"
        ) * step
        high = ((value + tolerance) / step).to_integral_value(
            rounding="ROUND_FLOOR"
        ) * step
        count = int((high - low) / step)
        if 0 <= count <= 20:
            candidates.extend(low + step * i for i in range(count + 1))
    return [c for c in candidates if c == value or abs(c - value) <= tolerance]


def solve_common_pair(
    a: Decimal,
    b: Decimal,
    first: TerminalProfile,
    second: TerminalProfile,
    tolerance_a: Decimal,
    tolerance_b: Decimal,
) -> tuple[tuple[Decimal, Decimal] | None, str | None]:
    """Find one decimal pair both terminals can write and read identically.

    The pair must lie in an approved interval for *each* terminal and be
    writable by both at their own precision, so that both native files decode
    to exactly the same decimal pair.  When a common pair exists, returns it
    together with ``None``; otherwise returns ``(None, reason)``.

    Parameters
    ----------
    a, b : Decimal
        The source coefficient values.
    first, second : TerminalProfile
        The two terminals' approved tables and precisions.
    tolerance_a, tolerance_b : Decimal
        Allowed absolute error for the two coefficients.

    Returns
    -------
    (pair or None, reason or None)
    """
    a = _as_decimal(a)
    b = _as_decimal(b)
    tolerance_a = _as_decimal(tolerance_a)
    tolerance_b = _as_decimal(tolerance_b)

    for interval_a in first.intervals:
        for interval_b in second.intervals:
            low_a = max(interval_a.a_min, interval_b.a_min)
            high_a = min(interval_a.a_max, interval_b.a_max)
            low_b = max(interval_a.b_min, interval_b.b_min)
            high_b = min(interval_a.b_max, interval_b.b_max)
            if low_a > high_a or low_b > high_b:
                continue

            for value_a in _candidate_values(
                low_a, high_a, a, tolerance_a, first, second
            ):
                texts_a_first = _writable_texts(value_a, first, Decimal(0))
                texts_a_second = _writable_texts(value_a, second, Decimal(0))
                if not texts_a_first or not texts_a_second:
                    continue

                for value_b in _candidate_values(
                    low_b, high_b, b, tolerance_b, first, second
                ):
                    if not _writable_texts(value_b, first, Decimal(0)):
                        continue
                    if not _writable_texts(value_b, second, Decimal(0)):
                        continue
                    # Both terminal files decode to exactly this pair
                    return (value_a, value_b), None

    return None, (
        "no decimal pair lies in an interval approved by both terminals and "
        "can be written and read back identically by both"
    )


def _candidate_values(
    low: Decimal,
    high: Decimal,
    origin: Decimal,
    tolerance: Decimal,
    first: TerminalProfile,
    second: TerminalProfile,
) -> list[Decimal]:
    """Candidate values in ``[low, high]`` within `tolerance` of `origin`."""
    low = max(low, origin - tolerance)
    high = min(high, origin + tolerance)
    if low > high:
        return []

    candidates: list[Decimal] = [origin if low <= origin <= high else low]
    for endpoint in (low, high):
        whole = endpoint.to_integral_value(rounding=ROUND_HALF_EVEN)
        candidates.extend(
            value
            for value in (whole - 1, whole, whole + 1)
            if low <= value <= high
        )

    for profile in (first, second):
        if profile.max_decimals is None:
            continue
        scale = Decimal(1).scaleb(-profile.max_decimals)
        low_aligned = (low / scale).to_integral_value(rounding="ROUND_CEILING") * scale
        high_aligned = (high / scale).to_integral_value(rounding="ROUND_FLOOR") * scale
        count = int((high_aligned - low_aligned) / scale)
        if count <= 2000:
            candidates.extend(low_aligned + scale * i for i in range(count + 1))

    ordered = sorted(
        (v for v in candidates if low <= v <= high),
        key=lambda v: (abs(v - origin), abs(v - (low + high) / 2)),
    )
    unique: list[Decimal] = []
    for value in ordered:
        if value not in unique:
            unique.append(value)
    return unique


def deliver_group(
    group: CalibrationGroup,
    first: TerminalProfile,
    second: TerminalProfile,
    output_dir: str | Path | None = None,
    dcm_template: Dataset | None = None,
) -> GroupDeliveryResult:
    """Deliver one calibration group to both legacy terminals.

    The group's pair must lie within a pair of approved intervals, one from
    each terminal's table.  Both native files are written only when a single
    decimal pair can be written by both terminals and read back identically
    by both.  If each terminal could write the group separately but no common
    approved pair exists, both files are withheld (``status="held"``).

    Other groups are independent and are delivered normally by calling this
    function per group.
    """
    a, b = group.pair
    common, reason = solve_common_pair(
        a, b, first, second, group.tolerance_a, group.tolerance_b
    )
    if common is None:
        return GroupDeliveryResult(
            group_id=group.group_id,
            pair=group.pair,
            common_pair=None,
            terminals=[
                DeliveryResult(
                    terminal=p.name,
                    values=None,
                    texts=None,
                    filename=None,
                    approved_index=None,
                    status="held",
                    reason=reason,
                )
                for p in (first, second)
            ],
            status="held",
            reason=reason,
        )

    value_a, value_b = common
    results: list[DeliveryResult] = []
    for profile in (first, second):
        index = _approving_index(profile, value_a, value_b)
        text_a = profile.format(value_a)
        text_b = profile.format(value_b)
        filename: str | None = None
        if output_dir is not None:
            filename = _join(output_dir, f"{group.group_id}-{profile.name}.dcm")
            dataset = _build_dataset(group, dcm_template, text_a, text_b)
            dataset.save_as(filename)
            from pydicom import dcmread

            read_back = dcmread(filename, force=True)
            texts = [str(v) for v in read_back[0x00191002].value]
            read_values = tuple(_parse_ds_text(t) for t in texts)
        else:
            texts = [text_a, text_b]
            read_values = tuple(_parse_ds_text(t) for t in texts)
            if read_values != common:
                raise CalibrationError(
                    f"Terminal {profile.name!r} cannot write {common} "
                    "at its declared precision"
                )

        if read_values != common:
            return GroupDeliveryResult(
                group_id=group.group_id,
                pair=group.pair,
                common_pair=None,
                terminals=[
                    DeliveryResult(
                        terminal=p.name,
                        values=None,
                        texts=None,
                        filename=None,
                        approved_index=None,
                        status="held",
                        reason="terminal read-back does not match the common pair",
                    )
                    for p in (first, second)
                ],
                status="held",
                reason=(
                    f"terminal {profile.name!r} read back {read_values}, "
                    f"expected {common}"
                ),
            )

        results.append(
            DeliveryResult(
                terminal=profile.name,
                values=read_values,
                texts=(texts[0], texts[1]),
                filename=filename,
                approved_index=index,
                status="delivered",
                reason=None,
            )
        )

    return GroupDeliveryResult(
        group_id=group.group_id,
        pair=group.pair,
        common_pair=common,
        terminals=results,
        status="delivered",
        reason=None,
    )


def deliver_groups(
    groups: Sequence[CalibrationGroup],
    first: TerminalProfile,
    second: TerminalProfile,
    output_dir: str | Path | None = None,
    dcm_template: Dataset | None = None,
) -> list[GroupDeliveryResult]:
    """Deliver each calibration group independently.

    A group that cannot be written identically by both terminals is held
    without affecting the delivery of the other groups.
    """
    return [
        deliver_group(group, first, second, output_dir, dcm_template)
        for group in groups
    ]


def _approving_index(
    profile: TerminalProfile, value_a: Decimal, value_b: Decimal
) -> int | None:
    for index, interval in enumerate(profile.intervals):
        if interval.contains(value_a, value_b):
            return index
    return None


def _join(directory: str | Path, name: str) -> str:
    from pathlib import Path

    return str(Path(directory) / name)


@dataclass(frozen=True)
class CalibrationGroup:
    """A calibration group and the tolerances that apply to its pair.

    Parameters
    ----------
    group_id : str
        Identifier used in the archive record.
    pair : tuple of Decimal or str
        The two source coefficient values.
    tolerance_a, tolerance_b : Decimal or str
        Allowed absolute error for each coefficient.
    """

    group_id: str
    pair: tuple[Decimal, Decimal]
    tolerance_a: Decimal
    tolerance_b: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "pair", tuple(_as_decimal(v, "pair") for v in self.pair)
        )
        object.__setattr__(
            self, "tolerance_a", _as_decimal(self.tolerance_a, "tolerance_a")
        )
        object.__setattr__(
            self, "tolerance_b", _as_decimal(self.tolerance_b, "tolerance_b")
        )


def _build_dataset(
    group: CalibrationGroup,
    template: Dataset | None,
    text_a: str,
    text_b: str,
) -> Dataset:
    """Build the native dataset for one terminal file."""
    from pydicom.dataset import FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    dataset = template.copy() if template is not None else Dataset()
    if getattr(dataset, "SOPClassUID", None) is None:
        dataset.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    dataset.SOPInstanceUID = generate_uid()
    dataset.SeriesDescription = f"CALIBRATION {group.group_id}"
    dataset.add_new(0x00191001, "LO", group.group_id)
    dataset.add_new(0x00191002, "DS", [text_a, text_b])

    if getattr(dataset, "file_meta", None) is None:
        dataset.file_meta = FileMetaDataset()

    dataset.file_meta.MediaStorageSOPClassUID = dataset.SOPClassUID
    dataset.file_meta.MediaStorageSOPInstanceUID = dataset.SOPInstanceUID
    dataset.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    dataset.preamble = b"\x00" * 128

    return dataset
