"""Per-config migration gate.

The decision is atomic at configuration granularity: if any field shows a parent
matching, null-semantics or ordering deviation on the new version (or the two
JSONPath backends cannot be shown to agree), the whole configuration keeps the
old JMESPath queries. Verified configurations are independent and may migrate.
"""

from __future__ import annotations

from typing import Any

from catalog_migration.backends import (
    PYTHON_JSONPATH_BACKEND,
    RFC9535_BACKEND,
    is_common_subset_equivalent,
)
from catalog_migration.compare import (
    REASON_BACKEND_DIVERGENCE,
    REASON_FILTER_MEMBERSHIP,
    REASON_NULL_DRIFT,
    REASON_ORDER_DRIFT,
    REASON_PARENT_MISMATCH,
    REASON_QUERY_ERROR,
    REASON_REATTACH_HAZARD,
    REASON_TYPE_DRIFT,
    REASON_VALUE_DRIFT,
    strict_deep_equal,
)

DECISION_MIGRATE = "migrate_new_jsonpath"
DECISION_RETAIN = "retain_old_jmespath"

BLOCKING_REASONS = {
    REASON_VALUE_DRIFT,
    REASON_TYPE_DRIFT,
    REASON_ORDER_DRIFT,
    REASON_PARENT_MISMATCH,
    REASON_NULL_DRIFT,
    REASON_FILTER_MEMBERSHIP,
    REASON_REATTACH_HAZARD,
    REASON_QUERY_ERROR,
    REASON_BACKEND_DIVERGENCE,
}

BACKEND_LABELS = {
    RFC9535_BACKEND: "jsonpath-rfc9535",
    PYTHON_JSONPATH_BACKEND: "python-jsonpath (strict RFC 9535)",
}


def evaluate_backend_matrix(
    field_report: dict[str, Any], ran_backends: list[str]
) -> dict[str, Any]:
    """Summarize per-backend equivalence and cross-backend agreement for a field."""
    new_by_backend = field_report.get("new_by_backend", {})
    matrix: dict[str, Any] = {}
    ran = [name for name in ran_backends if name in new_by_backend]

    reference_values: list[Any] | None = None
    for backend_name in ran:
        summary = new_by_backend[backend_name]
        flat_checks = field_report.get("flat_checks", {}).get(backend_name, {})
        matrix[backend_name] = {
            "ran": True,
            "version": summary.get("version"),
            "values_match_old": flat_checks.get("values_match"),
            "types_match_old": flat_checks.get("types_match"),
            "order_match_old": flat_checks.get("order_match"),
            "counts_match_old": flat_checks.get("counts_match"),
            "error": summary.get("error"),
        }
        values = summary.get("values")
        if reference_values is None:
            reference_values = values
        else:
            matrix[backend_name]["agrees_with_first_backend"] = strict_deep_equal(
                reference_values, values
            )

    for canonical_name in (RFC9535_BACKEND, PYTHON_JSONPATH_BACKEND):
        if canonical_name in matrix:
            continue
        query = field_report["new_query"]
        common_subset = is_common_subset_equivalent(query)
        matrix[canonical_name] = {
            "ran": False,
            "available": False,
            "common_subset_static_equivalence": common_subset,
            "assessment": (
                "not executed in this replay runner; query uses only the RFC 9535 "
                "core subset (dot members + [*] wildcards), whose value/order/null "
                "behavior is identical in both Parsel JSONPath backends"
                if common_subset
                else "not executed and query uses non-core syntax; cross-backend "
                "equivalence must be proven with both backends before migration"
            ),
        }

    return matrix


def decide_config(
    config_id: str,
    field_reports: list[dict[str, Any]],
    ran_backends: list[str],
    available_backend_names: list[str],
) -> dict[str, Any]:
    """Return the atomic decision for one configuration and its evidence."""
    blocking: list[dict[str, str]] = []
    field_decisions: list[dict[str, Any]] = []

    for report in field_reports:
        matrix = evaluate_backend_matrix(report, ran_backends)
        field_blockers = sorted(set(report.get("reasons", [])) & BLOCKING_REASONS)

        # Cross-backend gate: every backend that IS installed must agree with the
        # old version; missing backends are covered by the common-subset audit.
        cross_backend_ok = True
        for cell in matrix.values():
            if cell.get("ran") and cell.get("error"):
                field_blockers.append(REASON_QUERY_ERROR)
                cross_backend_ok = False
            if (
                cell.get("ran")
                and "agrees_with_first_backend" in cell
                and not cell["agrees_with_first_backend"]
            ):
                field_blockers.append(REASON_BACKEND_DIVERGENCE)
                cross_backend_ok = False

        if not cross_backend_ok:
            field_blockers.append(REASON_BACKEND_DIVERGENCE)

        field_decisions.append(
            {
                "field": report["field"],
                "equivalent_on_ran_backends": bool(report.get("equivalent")),
                "reasons": sorted(set(field_blockers)),
                "backend_matrix": matrix,
            }
        )
        blocking.extend(
            {
                "field": report["field"],
                "reason": reason,
                "detail": _reason_detail(reason, report),
            }
            for reason in sorted(set(field_blockers))
        )

    # If neither JSONPath backend ran at all, the new version is unverified.
    if not ran_backends:
        blocking.append(
            {
                "field": "*",
                "reason": REASON_QUERY_ERROR,
                "detail": "no JSONPath backend available in the replay runner",
            }
        )

    decision = DECISION_MIGRATE if not blocking else DECISION_RETAIN
    return {
        "config_id": config_id,
        "decision": decision,
        "query_version_in_production": "jmespath"
        if decision == DECISION_RETAIN
        else "jsonpath",
        "blocking_reasons": blocking,
        "field_decisions": field_decisions,
        "ran_backends": ran_backends,
        "available_backends": available_backend_names,
        "policy": (
            "atomic retain: one deviating field keeps the whole config on the old "
            "JMESPath queries; other verified configs remain eligible to migrate"
        ),
    }


def _reason_detail(reason: str, report: dict[str, Any]) -> str:
    details = {
        REASON_VALUE_DRIFT: "flat/keyed values differ between JMESPath and JSONPath",
        REASON_TYPE_DRIFT: "value types differ (e.g. 0 vs false, int vs float)",
        REASON_ORDER_DRIFT: "ordered sequence order differs",
        REASON_PARENT_MISMATCH: "parent-key attribution or membership differs",
        REASON_NULL_DRIFT: "explicit null vs missing-key semantics differ",
        REASON_FILTER_MEMBERSHIP: "filter-selected member set differs",
        REASON_REATTACH_HAZARD: "positional flat-projection reattachment misroutes values",
        REASON_QUERY_ERROR: "a query failed to compile or evaluate",
        REASON_BACKEND_DIVERGENCE: "JSONPath backends produce different results",
    }
    return details.get(reason, reason)
