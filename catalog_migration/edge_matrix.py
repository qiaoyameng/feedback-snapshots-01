"""Edge-value validation matrix for the required response sample.

Runs the captured response that contains ``0``, ``false``, an explicit null, a
missing key and duplicated array values through the old JMESPath projection and
each available JSONPath backend, recording the exact observed semantics.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from catalog_migration.backends import run_jmespath, run_jsonpath
from catalog_migration.compare import strict_deep_equal
from catalog_migration.policy import type_label

if TYPE_CHECKING:
    from pathlib import Path

EDGE_RECORD = "records/edge_cases.json"


EDGE_PROBES: tuple[dict[str, str], ...] = (
    {
        "case": "zero",
        "description": "真实 0 值必须作为值保留，不得被当作缺列或空",
        "old_query": "items[*].count",
        "new_query": "$.items[*].count",
        "expect_old": [0, 1, 2, 3, 4],
        "expect_new": [0, 1, 2, 3, 4],
    },
    {
        "case": "false",
        "description": "真实 false 必须保留且类型为 bool，不得与 0 混淆",
        "old_query": "items[*].flag",
        "new_query": "$.items[*].flag",
        "expect_old": [True, False, True, True, False],
        "expect_new": [True, False, True, True, False],
    },
    {
        "case": "explicit_null",
        "description": "显式 null：JMESPath 扁平投影丢弃 null 结果；JSONPath 保留一个 null 节点",
        "old_query": "items[*].cleared_column",
        "new_query": "$.items[*].cleared_column",
        "expect_old": [],
        "expect_new": [None],
    },
    {
        "case": "missing_key",
        "description": "缺键：两种查询都不产生节点/结果，与显式 null 不同",
        "old_query": "items[*].absent_column",
        "new_query": "$.items[*].absent_column",
        "expect_old": [],
        "expect_new": [],
    },
    {
        "case": "duplicate_array_values",
        "description": "数组内重复值（sale 多次）必须保留次数与顺序",
        "old_query": "items[*].tags",
        "new_query": "$.items[*].tags",
        "expect_old": None,
        "expect_new": None,
    },
)


def run_edge_matrix(records_root: Path, backend_names: list[str]) -> dict[str, Any]:
    record_path = records_root / EDGE_RECORD
    data = json.loads(record_path.read_text(encoding="utf-8"))
    items = data["items"]

    cases: list[dict[str, Any]] = []
    for probe in EDGE_PROBES:
        old_output = run_jmespath(probe["old_query"], data)
        new_outputs = {
            backend: run_jsonpath(backend, probe["new_query"], data)
            for backend in backend_names
        }
        case_result: dict[str, Any] = {
            "case": probe["case"],
            "description": probe["description"],
            "old_query": probe["old_query"],
            "new_query": probe["new_query"],
            "old": {
                "values": old_output.values,
                "node_count": old_output.node_count,
                "types": [type_label(value) for value in old_output.values],
                "error": old_output.error,
                "version": old_output.version,
            },
            "new_by_backend": {},
            "assertions": {},
        }
        for backend, output in new_outputs.items():
            case_result["new_by_backend"][backend] = {
                "values": output.values,
                "node_count": output.node_count,
                "types": [type_label(value) for value in output.values],
                "error": output.error,
                "version": output.version,
            }
            if probe["expect_new"] is not None:
                case_result["assertions"][f"{backend}_matches_expected"] = (
                    strict_deep_equal(output.values, probe["expect_new"])
                )
        if probe["expect_old"] is not None:
            case_result["assertions"]["old_matches_expected"] = strict_deep_equal(
                old_output.values, probe["expect_old"]
            )
        if probe["case"] == "duplicate_array_values":
            duplicate_item = next(item for item in items if item["item_id"] == "E-05")
            case_result["duplicate_check"] = {
                "item_id": "E-05",
                "tags": duplicate_item["tags"],
                "sale_count": duplicate_item["tags"].count("sale"),
                "order_preserved": duplicate_item["tags"]
                == ["sale", "sale", "new", "sale"],
            }
            for backend, output in new_outputs.items():
                case_result["assertions"][f"{backend}_duplicates_preserved"] = (
                    strict_deep_equal(old_output.values, output.values)
                    and output.values[4] == ["sale", "sale", "new", "sale"]
                )
        if probe["case"] == "explicit_null":
            case_result["semantic_note"] = (
                "old JMESPath projection collapses explicit null to no result; "
                "new JSONPath emits one null node that the explicit-null-clears "
                "receiver can act on"
            )
        cases.append(case_result)

    return {
        "record": EDGE_RECORD,
        "record_path": str(record_path),
        "item_count": len(items),
        "backend_names": backend_names,
        "cases": cases,
    }
