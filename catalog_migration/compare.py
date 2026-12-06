"""Parent-aware comparison of old JMESPath and new JSONPath extraction.

The critical invariant: flat projections and JSONPath node lists lose parent
boundaries. Comparing node counts or zipping flat values back onto parent keys
can attribute an explicit-null clear to the wrong product. This module instead
replays every field *inside each parent record* (identified by the manifest's
comparison key on the same parent), records value/type/order/presence, and keeps
the naive positional reattachment as an explicit diagnostic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import jmespath

from catalog_migration.backends import (
    EngineOutput,
    run_jmespath,
    run_jsonpath,
    run_parsel_jsonpath,
)
from catalog_migration.policy import (
    action_for_state,
    effective_action,
    member_state,
    type_label,
)

if TYPE_CHECKING:
    from catalog_migration.model import ConfigSpec, FieldSpec

MISSING_NODE = object()

REASON_VALUE_DRIFT = "value_drift"
REASON_TYPE_DRIFT = "type_drift"
REASON_ORDER_DRIFT = "order_drift"
REASON_PARENT_MISMATCH = "parent_attribution_mismatch"
REASON_NULL_DRIFT = "null_semantics_drift"
REASON_FILTER_MEMBERSHIP = "filter_membership_drift"
REASON_REATTACH_HAZARD = "parent_reattach_hazard"
REASON_QUERY_ERROR = "query_error"
REASON_BACKEND_DIVERGENCE = "backend_divergence"


def strict_deep_equal(left: Any, right: Any) -> bool:
    """Type-strict deep equality: ``0`` != ``False`` and ``None`` is not missing."""
    if type_label(left) != type_label(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            strict_deep_equal(item_left, item_right)
            for item_left, item_right in zip(left, right, strict=True)
        )
    if isinstance(left, dict):
        if set(left) != set(right):
            return False
        return all(strict_deep_equal(left[key], right[key]) for key in left)
    return left == right


def parent_records(data: Any, collection_jmes: str) -> list[dict[str, Any]]:
    records = jmespath.search(collection_jmes, data)
    if not isinstance(records, list):
        raise ValueError(
            f"parent collection {collection_jmes!r} did not resolve to a list, "
            f"got {type_label(records)}"
        )
    parents: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("parent records must be JSON objects")
        parents.append(record)
    return parents


def _jsonpath_field_value(output: EngineOutput) -> tuple[Any, int]:
    """Normalize a parent-scoped JSONPath run to ``(field_value, match_count)``.

    A terminal member path yields zero nodes for a missing key and one node for
    a present member (including an explicit ``null`` whose value is ``None``).
    """
    if output.error is not None:
        return MISSING_NODE, 0
    count = output.node_count
    if count == 0:
        return MISSING_NODE, 0
    return output.values[0], count


def _old_scalar_action(raw_value: Any, profile: dict[str, str]) -> str:
    """Action the legacy Parsel/JMESPath scalar extraction would publish.

    ``Selector.jmespath`` turns a ``None`` search result into an empty
    SelectorList, so both explicit null and a missing key arrive as "no column"
    to the receiver and the missing-column policy applies.
    """
    if raw_value is None:
        return profile.get("on_missing", "preserve")
    return "set"


def naive_positional_reattach(
    parent_keys: list[Any], flat_values: list[Any]
) -> list[dict[str, Any]]:
    """Reproduce the unsafe ``zip(parent_keys, flat_projection)`` reassembly."""
    return [
        {"position": index, "parent_key": key, "attributed_value": value}
        for index, (key, value) in enumerate(
            zip(parent_keys, flat_values)  # noqa: B905 - deliberate positional truncation
        )
    ]


def diagnose_reattach(
    naive_pairs: list[dict[str, Any]],
    keyed_truth: dict[Any, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flag naive pairs whose attributed value contradicts keyed parent truth."""
    misroutes: list[dict[str, Any]] = []
    for pair in naive_pairs:
        key = pair["parent_key"]
        truth = keyed_truth.get(key)
        if truth is None:
            continue
        attributed = pair["attributed_value"]
        source_value = truth["source_value"]
        if truth["source_state"] == "absent":
            # A positional stream writes a real node onto a parent whose member is absent.
            if attributed is not None:
                misroutes.append(
                    {
                        "parent_key": key,
                        "naive_value": attributed,
                        "truth_state": truth["source_state"],
                        "truth_action": truth["action"],
                        "kind": "value_landed_on_missing_parent",
                    }
                )
        elif truth["source_state"] == "null":
            if attributed is not None:
                misroutes.append(
                    {
                        "parent_key": key,
                        "naive_value": attributed,
                        "truth_state": "null",
                        "truth_action": truth["action"],
                        "kind": "clear_masked_or_rerouted",
                    }
                )
        elif not strict_deep_equal(attributed, source_value):
            misroutes.append(
                {
                    "parent_key": key,
                    "naive_value": attributed,
                    "truth_value": source_value,
                    "truth_state": truth["source_state"],
                    "truth_action": truth["action"],
                    "kind": "value_crossed_parents",
                }
            )
    return misroutes


def report_has_misroutes(report: dict[str, Any]) -> bool:
    misroutes = report.get("misroutes") or {}
    if misroutes.get("old_jmespath"):
        return True
    return any(bool(items) for items in misroutes.get("new_jsonpath", {}).values())


def _compare_filter_field(
    config: ConfigSpec,
    field: FieldSpec,
    data: Any,
    backend_names: list[str],
    profile: dict[str, str],
) -> dict[str, Any]:
    old_output = run_jmespath(field.old_query, data)
    new_outputs = {
        name: run_jsonpath(name, field.new_query, data) for name in backend_names
    }
    parents = parent_records(data, config.parent.jmes_collection)
    key_of = lambda parent: parent.get(config.parent.key)  # noqa: E731
    valid_keys = {key_of(parent) for parent in parents}

    checks: dict[str, bool] = {}
    reasons: list[str] = []
    checks["values_match"] = (
        all(
            output.ok and strict_deep_equal(old_output.values, output.values)
            for output in new_outputs.values()
        )
        if new_outputs
        else True
    )
    checks["types_match"] = (
        all(
            type_label(old_output.values) == type_label(output.values)
            and all(
                type_label(left) == type_label(right)
                for left, right in zip(old_output.values, output.values, strict=False)
            )
            for output in new_outputs.values()
        )
        if new_outputs
        else True
    )
    checks["order_match"] = (
        all(
            strict_deep_equal(old_output.values, output.values)
            for output in new_outputs.values()
        )
        if new_outputs
        else True
    )
    old_members = {value for value in old_output.values if value in valid_keys}
    new_members = {
        value
        for output in new_outputs.values()
        for value in output.values
        if value in valid_keys
    }
    checks["parent_ownership_match"] = old_members == new_members
    checks["null_semantics_match"] = checks["parent_ownership_match"]

    flat_checks: dict[str, dict[str, bool]] = {}
    for backend_name, output in new_outputs.items():
        if output.error:
            flat_checks[backend_name] = {
                "values_match": False,
                "types_match": False,
                "order_match": False,
                "counts_match": False,
            }
            continue
        values_match = strict_deep_equal(old_output.values, output.values)
        types_match = type_label(old_output.values) == type_label(output.values) and (
            _sequence_types_match(old_output.values, output.values)
        )
        flat_checks[backend_name] = {
            "values_match": values_match,
            "types_match": types_match,
            "order_match": values_match,
            "counts_match": old_output.node_count == output.node_count,
        }

    if old_output.error:
        reasons.append(REASON_QUERY_ERROR)
    for output in new_outputs.values():
        if output.error:
            reasons.append(REASON_QUERY_ERROR)
        elif not strict_deep_equal(old_output.values, output.values):
            reasons.append(REASON_FILTER_MEMBERSHIP)
            if not checks["parent_ownership_match"]:
                reasons.append(REASON_PARENT_MISMATCH)
    if not checks["parent_ownership_match"]:
        reasons.append(REASON_FILTER_MEMBERSHIP)

    parsel_crosscheck = _parsel_crosscheck(field.new_query, data, new_outputs)
    if parsel_crosscheck["ran"] and not parsel_crosscheck["matches_direct_backend"]:
        reasons.append(REASON_BACKEND_DIVERGENCE)

    return {
        "field": field.name,
        "scope": field.scope,
        "old_query": field.old_query,
        "new_query": field.new_query,
        "old": _output_summary(old_output),
        "new_by_backend": {
            name: _output_summary(output) for name, output in new_outputs.items()
        },
        "parsel_crosscheck": parsel_crosscheck,
        "flat_checks": flat_checks,
        "checks": {
            "flat_values_match": all(
                cell["values_match"] for cell in flat_checks.values()
            )
            if flat_checks
            else True,
            "keyed_values_match": checks["parent_ownership_match"],
            "null_semantics_match": checks["null_semantics_match"],
            "reattach_safe": True,
            "parsel_fidelity": (
                not parsel_crosscheck["ran"]
                or parsel_crosscheck["matches_direct_backend"]
            ),
            "parsel_ran": parsel_crosscheck["ran"],
        },
        "reasons": sorted(set(reasons)),
        "equivalent": not reasons and all(output.ok for output in new_outputs.values()),
        "rows": [],
        "naive_reattach": [],
        "misroutes": [],
        "null_analysis": None,
    }


def _output_summary(output: EngineOutput) -> dict[str, Any]:
    return {
        "engine": output.engine,
        "backend": output.backend,
        "version": output.version,
        "transport": output.transport,
        "values": output.values,
        "node_count": output.node_count,
        "error": output.error,
    }


def _parsel_crosscheck(
    query: str, data: Any, direct_outputs: dict[str, EngineOutput]
) -> dict[str, Any]:
    parsel_output = run_parsel_jsonpath(query, data)
    direct_values = [output.values for output in direct_outputs.values() if output.ok]
    matches_direct = any(
        strict_deep_equal(parsel_output.values, values) for values in direct_values
    )
    return {
        "ran": parsel_output.error is None,
        "backend": parsel_output.backend,
        "version": parsel_output.version,
        "values": parsel_output.values,
        "node_count": parsel_output.node_count,
        "error": parsel_output.error,
        "matches_direct_backend": matches_direct,
    }


def compare_field(
    config: ConfigSpec,
    field: FieldSpec,
    data: Any,
    backend_names: list[str],
    receiver_profile: dict[str, str],
) -> dict[str, Any]:
    if field.scope == "document_filter":
        return _compare_filter_field(
            config, field, data, backend_names, receiver_profile
        )

    old_flat = run_jmespath(field.old_query, data)
    new_flat = {
        name: run_jsonpath(name, field.new_query, data) for name in backend_names
    }
    parsel_crosscheck = _parsel_crosscheck(field.new_query, data, new_flat)

    parents = parent_records(data, config.parent.jmes_collection)
    parent_keys = [parent.get(config.parent.key) for parent in parents]

    keyed_rows: list[dict[str, Any]] = []
    keyed_truth: dict[Any, dict[str, Any]] = {}
    keyed_value_match_by_backend: dict[str, bool] = dict.fromkeys(backend_names, True)
    keyed_type_match_by_backend: dict[str, bool] = dict.fromkeys(backend_names, True)
    null_analysis_rows: list[dict[str, Any]] = []
    null_semantics_match = True

    for parent in parents:
        key = parent.get(config.parent.key)
        present = field.name in parent
        source_value = parent.get(field.name)
        truth = effective_action(present, source_value, receiver_profile)
        keyed_truth[key] = {
            "source_present": present,
            "source_value": source_value,
            "source_state": truth["state"],
            "action": truth["action"],
        }

        old_raw = jmespath.search(field.parent_old_query, parent)
        old_rel_output = run_jmespath(field.parent_old_query, parent)
        old_action = _old_scalar_action(old_raw, receiver_profile)

        row: dict[str, Any] = {
            "parent_key": key,
            "source": {
                "present": present,
                "value": source_value,
                "type": type_label(source_value) if present else "absent",
                "state": truth["state"],
                "receiver_action": truth["action"],
            },
            "old_jmespath": {
                "relative_query": field.parent_old_query,
                "raw_value": old_raw,
                "type": type_label(old_raw)
                if old_raw is not None
                else "null-or-absent",
                "parsel_node_count": (
                    0
                    if old_rel_output.values == [] and old_raw is None
                    else old_rel_output.node_count
                ),
                "published_action": old_action,
            },
            "new_jsonpath": {},
        }

        row_null_matches = True
        for backend_name in backend_names:
            new_rel_output = run_jsonpath(backend_name, field.parent_new_query, parent)
            field_value, match_count = _jsonpath_field_value(new_rel_output)
            if match_count == 0:
                new_state = "absent"
                new_type = "absent"
                new_action = action_for_state("absent", receiver_profile)
            elif field_value is None:
                new_state = "null"
                new_type = "null"
                new_action = action_for_state("null", receiver_profile)
            else:
                new_state = member_state(True, field_value)
                new_type = type_label(field_value)
                new_action = action_for_state(new_state, receiver_profile)

            row["new_jsonpath"][backend_name] = {
                "relative_query": field.parent_new_query,
                "match_count": match_count,
                "field_value": None if field_value is MISSING_NODE else field_value,
                "type": new_type,
                "state": new_state,
                "published_action": new_action,
                "error": new_rel_output.error,
            }

            value_match = (
                field_value is not MISSING_NODE
                and strict_deep_equal(old_raw, field_value)
            ) or (field_value is MISSING_NODE and old_raw is None and not present)
            type_match = (
                field_value is not MISSING_NODE
                and type_label(old_raw) == type_label(field_value)
            ) or (field_value is MISSING_NODE and old_raw is None)
            keyed_value_match_by_backend[backend_name] = (
                keyed_value_match_by_backend[backend_name] and value_match
            )
            keyed_type_match_by_backend[backend_name] = (
                keyed_type_match_by_backend[backend_name] and type_match
            )

            if truth["state"] in {"absent", "null"} or field.null_sensitive:
                semantic_match = (
                    new_state == truth["state"]
                    and (old_raw is not None or truth["state"] in {"absent", "null"})
                    and old_action == truth["action"]
                )
                row_null_matches = row_null_matches and semantic_match
                null_analysis_rows.append(
                    {
                        "parent_key": key,
                        "source_state": truth["state"],
                        "truth_action": truth["action"],
                        "old_raw": old_raw,
                        "old_action": old_action,
                        "new_backend": backend_name,
                        "new_state": new_state,
                        "new_action": new_action,
                        "semantic_match": semantic_match,
                    }
                )

        keyed_rows.append(row)
        if null_analysis_rows:
            null_semantics_match = null_semantics_match and row_null_matches

    flat_checks: dict[str, dict[str, bool]] = {}
    reasons: list[str] = []
    for backend_name, new_output in new_flat.items():
        if new_output.error:
            reasons.append(REASON_QUERY_ERROR)
            flat_checks[backend_name] = {
                "values_match": False,
                "types_match": False,
                "order_match": False,
                "counts_match": False,
            }
            continue
        values_match = strict_deep_equal(old_flat.values, new_output.values)
        types_match = type_label(old_flat.values) == type_label(
            new_output.values
        ) and _sequence_types_match(old_flat.values, new_output.values)
        order_match = values_match  # ordered strict comparison already respects order
        counts_match = old_flat.node_count == new_output.node_count
        flat_checks[backend_name] = {
            "values_match": values_match,
            "types_match": types_match,
            "order_match": order_match,
            "counts_match": counts_match,
        }
        if not values_match:
            reasons.append(REASON_VALUE_DRIFT)
        if not types_match:
            reasons.append(REASON_TYPE_DRIFT)

    for backend_name, matched in keyed_value_match_by_backend.items():
        if not matched:
            reasons.append(REASON_PARENT_MISMATCH)
        if not keyed_type_match_by_backend[backend_name]:
            reasons.append(REASON_TYPE_DRIFT)

    if null_analysis_rows and not null_semantics_match:
        reasons.append(REASON_NULL_DRIFT)

    naive_old = naive_positional_reattach(parent_keys, old_flat.values)
    naive_new = {
        name: naive_positional_reattach(parent_keys, output.values)
        for name, output in new_flat.items()
        if output.ok
    }
    misroutes_old = diagnose_reattach(naive_old, keyed_truth)
    misroutes_new = {
        name: diagnose_reattach(pairs, keyed_truth) for name, pairs in naive_new.items()
    }
    reattach_hazard = bool(misroutes_old) or any(misroutes_new.values())
    if reattach_hazard:
        reasons.append(REASON_REATTACH_HAZARD)

    parsel_fidelity_ok = (
        not parsel_crosscheck["ran"] or parsel_crosscheck["matches_direct_backend"]
    )
    if parsel_crosscheck["ran"] and not parsel_crosscheck["matches_direct_backend"]:
        reasons.append(REASON_BACKEND_DIVERGENCE)

    reasons = sorted(set(reasons))
    all_flat_match = (
        all(checks["values_match"] for checks in flat_checks.values())
        if flat_checks
        else True
    )
    all_keyed_match = all(keyed_value_match_by_backend.values())
    equivalent = (
        not reasons
        and old_flat.error is None
        and all(output.ok for output in new_flat.values())
        and parsel_fidelity_ok
        and all_flat_match
        and all_keyed_match
    )

    return {
        "field": field.name,
        "scope": field.scope,
        "old_query": field.old_query,
        "new_query": field.new_query,
        "relative_old": field.parent_old_query,
        "relative_new": field.parent_new_query,
        "null_sensitive": field.null_sensitive,
        "old": _output_summary(old_flat),
        "new_by_backend": {
            name: _output_summary(output) for name, output in new_flat.items()
        },
        "parsel_crosscheck": parsel_crosscheck,
        "flat_checks": flat_checks,
        "keyed_value_match_by_backend": keyed_value_match_by_backend,
        "keyed_type_match_by_backend": keyed_type_match_by_backend,
        "null_semantics_match": null_semantics_match if null_analysis_rows else None,
        "checks": {
            "flat_values_match": all_flat_match,
            "keyed_values_match": all_keyed_match,
            "null_semantics_match": null_semantics_match
            if null_analysis_rows
            else True,
            "reattach_safe": not reattach_hazard,
            "parsel_fidelity": parsel_fidelity_ok,
            "parsel_ran": parsel_crosscheck["ran"],
        },
        "reasons": reasons,
        "equivalent": equivalent,
        "rows": keyed_rows,
        "naive_reattach": {"old_jmespath": naive_old, "new_jsonpath": naive_new},
        "misroutes": {"old_jmespath": misroutes_old, "new_jsonpath": misroutes_new},
        "null_analysis": null_analysis_rows or None,
    }


def _sequence_types_match(left: Any, right: Any) -> bool:
    if not isinstance(left, list) or not isinstance(right, list):
        return type_label(left) == type_label(right)
    if len(left) != len(right):
        return False
    for left_item, right_item in zip(left, right, strict=True):
        if type_label(left_item) != type_label(right_item):
            return False
        if isinstance(left_item, list) and not _sequence_types_match(
            left_item, right_item
        ):
            return False
    return True
