"""Pure audit logic: scope enforcement, parent-charset impact analysis and
the proof that re-interpreting old bytes under a new declaration changes
meaning."""

from __future__ import annotations

import warnings
from typing import Any

from pydicom import config
from pydicom.charset import decode_bytes

from . import spec
from .dicom_store import CodePointScopeError, assert_in_registered_scope


def scope_guard_demonstration() -> dict[str, Any]:
    """Show the old bench accepts the in-range rename and rejects out-of-range text."""
    accepted: list[str] = []
    for text in ("导光校准", "导光定标", "曜衡校准", "同衡校准", "拾波校准"):
        assert_in_registered_scope(text)
        accepted.append(text)

    rejected: dict[str, str] | None = None
    try:
        assert_in_registered_scope(spec.OUT_OF_SCOPE_TEXT)
    except CodePointScopeError as exc:
        rejected = {"text": spec.OUT_OF_SCOPE_TEXT, "error": str(exc)}

    return {
        "registered_scope": spec.LEGACY_SCOPE_LABEL,
        "codec": spec.LEGACY_SCOPE_CODEC,
        "accepted_aliases": accepted,
        "rejected_out_of_scope": rejected,
        "guard_enforces_range": rejected is not None,
    }


def _row(rows: list[dict[str, Any]], occ_id: str) -> dict[str, Any]:
    for row in rows:
        if row["occ_id"] == occ_id:
            return row
    raise KeyError(occ_id)


def parent_migration_analysis(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Decide which field must be re-sent after the parent SCS update.

    GEN1 parent declaration is ISO_IR 6 + ISO 2022 IR 58 (GB2312 code
    extension); GEN2 parent is ISO_IR 192 (UTF-8).  Item X has no own
    Specific Character Set so its interpretation follows the parent; item Y
    carries its own ISO_IR 192 and is immune to the parent change.
    """
    x_gen1 = _row(rows, "OCC-06-PKG-X-GEN1-DEPENDENT")
    y_gen1 = _row(rows, "OCC-07-PKG-Y-GEN1-OWNCHARSET")
    x_gen2 = _row(rows, "OCC-08-PKG-X-GEN2-RESENT")
    y_gen2 = _row(rows, "OCC-09-PKG-Y-GEN2-UNCHANGED")

    x_interpretation_changed = (
        x_gen1["effective_python_encodings"] != x_gen2["effective_python_encodings"]
    )
    y_interpretation_changed = (
        y_gen1["effective_python_encodings"] != y_gen2["effective_python_encodings"]
    )
    x_bytes_changed = x_gen1["raw_field_hex"] != x_gen2["raw_field_hex"]
    y_bytes_identical = y_gen1["raw_field_hex"] == y_gen2["raw_field_hex"]

    resend = []
    for gen1, gen2, depends, label in (
        (x_gen1, x_gen2, True, "X (parent-dependent item)"),
        (y_gen1, y_gen2, False, "Y (item with own SpecificCharacterSet)"),
    ):
        changed = (
            gen1["effective_python_encodings"] != gen2["effective_python_encodings"]
        )
        # Governance rule from the task: only the place whose *interpretation*
        # actually changes and which depends on the parent is asked to resend.
        if depends and changed:
            resend.append(
                {
                    "occ_id_gen1": gen1["occ_id"],
                    "occ_id_gen2": gen2["occ_id"],
                    "label": label,
                    "reason": "effective character set changed with parent declaration",
                    "gen1_raw_hex": gen1["raw_field_hex"],
                    "gen2_raw_hex": gen2["raw_field_hex"],
                }
            )

    return {
        "parent_scs_gen1": spec.SCS_LEGACY_GB2312,
        "parent_scs_gen2": spec.SCS_UTF8,
        "items": [
            {
                "item": "X",
                "registration_id": x_gen1["registration_id"],
                "has_own_scs": False,
                "depends_on_parent": True,
                "effective_encodings_gen1": x_gen1["effective_python_encodings"],
                "effective_encodings_gen2": x_gen2["effective_python_encodings"],
                "interpretation_changed": x_interpretation_changed,
                "raw_bytes_generation_1": x_gen1["raw_field_hex"],
                "raw_bytes_generation_2": x_gen2["raw_field_hex"],
                "raw_bytes_differ_across_generations": x_bytes_changed,
                "required_resend": x_interpretation_changed,
            },
            {
                "item": "Y",
                "registration_id": y_gen1["registration_id"],
                "has_own_scs": True,
                "own_scs": spec.SCS_UTF8,
                "depends_on_parent": False,
                "effective_encodings_gen1": y_gen1["effective_python_encodings"],
                "effective_encodings_gen2": y_gen2["effective_python_encodings"],
                "interpretation_changed": y_interpretation_changed,
                "raw_bytes_generation_1": y_gen1["raw_field_hex"],
                "raw_bytes_generation_2": y_gen2["raw_field_hex"],
                "raw_bytes_identical_across_generations": y_bytes_identical,
                "required_resend": False,
            },
        ],
        "resend_required": [item["occ_id_gen2"] for item in resend],
        "resend_decisions": resend,
        "rule": (
            "Only the parent-dependent field whose effective interpretation "
            "changes is re-sent; the self-declared field keeps its true original "
            "bytes and needs no re-send."
        ),
    }


def prove_old_bytes_misread_under_new_parent(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Force the GEN1 dependent X bytes through the GEN2 parent UTF-8 setting.

    A strict decode must fail (or produce replacement/mojibake in WARN mode),
    proving that the parent declaration update really changed interpretation
    and that re-sending X was necessary.
    """
    x_gen1 = _row(rows, "OCC-06-PKG-X-GEN1-DEPENDENT")
    old_bytes = bytes.fromhex(x_gen1["raw_field_hex"].replace(" ", ""))

    previous_mode = config.settings.reading_validation_mode
    config.settings.reading_validation_mode = config.RAISE
    strict_error: str | None = None
    try:
        decode_bytes(old_bytes, ["UTF8"], set())
    except Exception as exc:  # noqa: BLE001 - any decode failure is the proof
        strict_error = f"{type(exc).__name__}: {exc}"
    finally:
        config.settings.reading_validation_mode = previous_mode

    # Lenient rendering under the new declaration, for human comparison.
    config.settings.reading_validation_mode = config.IGNORE
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            lenient = decode_bytes(old_bytes, ["UTF8"], set())
    finally:
        config.settings.reading_validation_mode = previous_mode

    # The same bytes decode correctly under their original governing declaration.
    original = decode_bytes(
        old_bytes,
        x_gen1["effective_python_encodings"],
        set(),
    )

    return {
        "old_x_raw_hex": x_gen1["raw_field_hex"],
        "decoded_under_gen1_declaration": original,
        "strict_decode_under_gen2_utf8_raises": strict_error,
        "lenient_utf8_rendering": lenient,
        "interpretation_change_proven": strict_error is not None
        and original == "同衡校准"
        and lenient != "同衡校准",
    }
