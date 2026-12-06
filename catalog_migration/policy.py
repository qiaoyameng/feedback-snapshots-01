"""Receiver semantics: how missing columns and explicit nulls update inventory.

Two receiving-library contracts are modelled from the migration brief:

* ``explicit_null_clears`` — a missing column means "no update" (stock kept); an
  explicit JSON ``null`` clears the previously published value; any other value
  is written (including ``0`` and ``false``).
* ``missing_column_preserves`` — missing columns keep stock and explicit nulls
  are also treated as no-clear by that receiver.

The comparison uses these actions to decide whether two query versions publish
the same effect on each parent record.
"""

from __future__ import annotations

from typing import Any

ACTION_SET = "set"
ACTION_CLEAR = "clear"
ACTION_PRESERVE = "preserve"

VALID_ACTIONS = {ACTION_SET, ACTION_CLEAR, ACTION_PRESERVE}


def member_state(present: bool, value: Any) -> str:
    """Classify a raw parent member as ``absent``, ``null`` or ``value:<type>``."""
    if not present:
        return "absent"
    if value is None:
        return "null"
    return f"value:{type_label(value)}"


def type_label(value: Any) -> str:
    """Stable JSON-oriented type label that keeps ``bool`` distinct from ``int``."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def action_for_state(state: str, profile: dict[str, str]) -> str:
    if state == "absent":
        action = profile.get("on_missing", ACTION_PRESERVE)
    elif state == "null":
        action = profile.get("on_explicit_null", ACTION_CLEAR)
    else:
        action = profile.get("on_value", ACTION_SET)
    if action not in VALID_ACTIONS:
        raise ValueError(f"invalid receiver action {action!r}")
    return action


def effective_action(
    present: bool,
    value: Any,
    profile: dict[str, str],
) -> dict[str, str | Any]:
    state = member_state(present, value)
    return {
        "state": state,
        "action": action_for_state(state, profile),
        "type": None if state in {"absent", "null"} else type_label(value),
    }
