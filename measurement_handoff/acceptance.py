"""Executable acceptance battery for the handoff regression requirements.

Used by ``python -m measurement_handoff.cli check`` and by the pytest module.
Each requirement becomes a :class:`CheckResult`; scale checks exercise the
real 100,000-row BSON volume flow with shard-count and order variations and
the 64 MiB traced-memory budget.
"""

from __future__ import annotations

import json
import random
import tempfile
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .audit import (
    compare_runs,
    load_collisions,
    load_ledger_index,
    naive_endpoint_groups,
    run_audit,
)
from .corpus import (
    DEFAULT_SEED,
    DEFAULT_TOTAL,
    curated_specs,
    generate_specs,
    write_corpus_dir,
)
from .model import STAGE_PLAIN_COERCE, CheckResult, LossKind

if TYPE_CHECKING:
    from collections.abc import Callable


def _check(name: str, fn: Callable[[], str]) -> CheckResult:
    try:
        detail = fn()
        return CheckResult(name=name, ok=True, detail=detail)
    except Exception as exc:  # battery reports every failure
        return CheckResult(
            name=name,
            ok=False,
            detail=f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}",
        )


def _find_group(collisions: dict[str, Any], path: str, key: str) -> dict[str, Any] | None:
    for group in collisions["groups"]:
        if group["path"] == path and group["endpoint_numeric_key"] == key:
            return group
    return None


def run_curated_checks(base: Path) -> list[CheckResult]:
    corpus_dir = base / "curated-corpus"
    out_dir = base / "curated-results"
    write_corpus_dir(curated_specs(), corpus_dir, volumes=2, seed=1)
    summary = run_audit(corpus_dir, out_dir, memory_budget_mib=None, trace_memory=False)
    index = load_ledger_index(out_dir)
    collisions = load_collisions(out_dir)

    def row(occurrence_id: str) -> dict[str, Any]:
        return index[occurrence_id]

    def check_row_count() -> str:
        assert summary.total_rows == len(curated_specs()) == 24, summary.total_rows
        assert len(index) == 24
        return f"{summary.total_rows} curated occurrences, one ledger row each"

    def check_boundary_collision() -> str:
        low = row("SPEC-BND-LOW")
        high = row("SPEC-BND-HIGH")
        for item in (low, high):
            plain = item["plain"]
            assert plain["first_loss_stage"] == STAGE_PLAIN_COERCE, plain["first_loss_stage"]
            assert plain["loss_kind"] == LossKind.PRECISION_AND_TYPE.value, plain["loss_kind"]
            assert plain["final_token"] == "100.0", plain["final_token"]
            assert plain["endpoint_numeric_key"] == "100"
        group = _find_group(collisions, "plain_json", "100")
        assert group is not None, "plain endpoint group for key 100 missing"
        assert "SPEC-BND-LOW" in group["occurrence_ids"]
        assert "SPEC-BND-HIGH" in group["occurrence_ids"]
        assert group["danger"] is True
        assert "precision_collision" in group["tags"]
        return (
            "边界 Decimal128 对在 plain 路径首失环节=plain_json_coerce，"
            "终点同值 100.0，危险组已标记"
        )

    def check_boundary_eligibility_flip() -> str:
        low = row("SPEC-BND-LOW")
        high = row("SPEC-BND-HIGH")
        assert low["original_decision"] == "accepted"
        assert high["original_decision"] == "rejected_out_of_range"
        assert low["plain"]["decision"] == "accepted"
        assert high["plain"]["decision"] == "accepted"
        assert high["plain"]["eligibility_changed"] is True
        assert low["plain"]["eligibility_changed"] is False
        group = _find_group(collisions, "plain_json", "100")
        assert group is not None
        assert "eligibility_flip" in group["tags"]
        return "上界外侧原件 SPEC-BND-HIGH 资格由拒收翻转为接纳；行数未变但区间判定已变"

    def check_canonical_boundary_preserved() -> str:
        low = row("SPEC-BND-LOW")
        high = row("SPEC-BND-HIGH")
        for item, expected in (
            (low, "99.99999999999999999999999999"),
            (high, "100.00000000000000000000000001"),
        ):
            canonical = item["canonical"]
            assert canonical["first_loss_stage"] is None, canonical["first_loss_stage"]
            assert canonical["loss_kind"] == "none"
            assert canonical["final_wire_kind"] == "bson_decimal128"
            assert canonical["final_decimal"] == expected
            assert canonical["decision"] == item["original_decision"]
            assert canonical["eligibility_changed"] is False
        group_plain = _find_group(collisions, "canonical_ejson", "100")
        assert (
            group_plain is None
            or "SPEC-BND-HIGH" not in group_plain["occurrence_ids"]
            or group_plain["danger"] is False
        )
        return "Canonical 路径两条边界件精确保留、判定与原件一致，未发生碰撞"

    def check_type_family_42() -> str:
        expected = {
            "SPEC-T42-I32": "bson_int32",
            "SPEC-T42-I64": "bson_int64",
            "SPEC-T42-DEC": "bson_decimal128",
            "SPEC-T42-DBL": "bson_double",
        }
        for occurrence_id, kind in expected.items():
            item = row(occurrence_id)
            assert item["original_kind"] == kind, (occurrence_id, item["original_kind"])
            assert item["canonical"]["final_wire_kind"] == kind
        plain_group = _find_group(collisions, "plain_json", "42")
        assert plain_group is not None and plain_group["danger"]
        assert set(expected) <= set(plain_group["occurrence_ids"])
        for occurrence_id in expected:
            assert row(occurrence_id)["plain"]["final_wire_kind"] == "bson_double"
        canonical_group = _find_group(collisions, "canonical_ejson", "42")
        assert canonical_group is not None
        assert canonical_group["danger"] is False
        assert "same_numeric_value_types_preserved" in canonical_group["tags"]
        return (
            "显示同为 42 的 int32/int64/Decimal128/double 在明细中类型可辨；"
            "plain 坍缩为 double 危险组，canonical 分组保留类型"
        )

    def check_big_int64_collision() -> str:
        first = row("SPEC-BIG-I64-A")
        second = row("SPEC-BIG-I64-B")
        assert first["plain"]["final_token"] == "9007199254740992.0"
        assert second["plain"]["final_token"] == "9007199254740992.0"
        assert second["plain"]["first_loss_stage"] == STAGE_PLAIN_COERCE
        assert second["plain"]["loss_kind"] == LossKind.PRECISION_AND_TYPE.value
        group = _find_group(collisions, "plain_json", "9007199254740992")
        assert group is not None and group["danger"]
        assert set(group["occurrence_ids"]) >= {"SPEC-BIG-I64-A", "SPEC-BIG-I64-B"}
        assert second["canonical"]["final_token"] == "9007199254740993"
        assert second["canonical"]["final_wire_kind"] == "bson_int64"
        return (
            "2^53+1 的 int64 在普通 JSON 路径首次丢失发生在归一化环节，"
            "终点与 2^53 碰巧相同；Canonical 精确保留"
        )

    def check_negative_zero() -> str:
        neg_dbl = row("SPEC-NEG0-DBL")
        pos_dbl = row("SPEC-POS0-DBL")
        neg_dec = row("SPEC-NEG0-DEC")
        assert neg_dbl["negative_zero"] is True
        assert neg_dbl["plain"]["final_token"] == "-0.0"
        assert neg_dbl["canonical"]["final_token"] == "-0.0"
        assert neg_dbl["canonical"]["final_wire_kind"] == "bson_double"
        assert pos_dbl["negative_zero"] is False
        assert pos_dbl["plain"]["final_token"] == "0.0"
        assert neg_dec["negative_zero"] is True
        assert neg_dec["canonical"]["final_wire_kind"] == "bson_decimal128"
        assert neg_dec["canonical"]["final_token"] == "-0"
        return "负零符号在两条路径均保留并单独标记，未与正零合并"

    def check_null_missing_receipts() -> str:
        null_row = row("SPEC-NULL")
        missing_row = row("SPEC-MISSING")
        assert null_row["original_kind"] == "bson_null"
        assert null_row["original_decision"] == "hold_explicit_null"
        assert null_row["plain"]["decision"] == "hold_explicit_null"
        assert missing_row["original_kind"] == "not_reported"
        assert missing_row["original_decision"] == "hold_not_reported"
        assert missing_row["canonical"]["decision"] == "hold_not_reported"
        for receipt_id in (
            "SPEC-RECEIPT-OK",
            "SPEC-RECEIPT-BND",
            "SPEC-RECEIPT-NONUM",
            "SPEC-RECEIPT-NEG0",
        ):
            receipt = row(receipt_id)
            assert receipt["original_kind"] == "display_receipt"
            assert receipt["evidence_verified"] is False
            assert receipt["receipt_text"]
            assert receipt["plain"]["decision"] == "hold_unverified_receipt"
            assert receipt["canonical"]["decision"] == "hold_unverified_receipt"
        assert row("SPEC-RECEIPT-NONUM")["receipt_claimed_token"] is None
        assert row("SPEC-RECEIPT-BND")["receipt_claimed_token"] == "99.99999999999999999999999999"
        return "显式 null / 未上报 / 仅显示回条三类证据状态与挂起判定准确区分，回条原文保留"

    def check_receipt_not_promoted() -> str:
        receipt = row("SPEC-RECEIPT-BND")
        assert receipt["plain"]["endpoint_numeric_key"].startswith("display_claim:")
        boundary_group = _find_group(collisions, "plain_json", "100")
        assert boundary_group is not None
        assert "SPEC-RECEIPT-BND" not in boundary_group["occurrence_ids"]
        receipt_groups = [
            group for group in collisions["groups"] if "SPEC-RECEIPT-BND" in group["occurrence_ids"]
        ]
        assert all(group["path"] in ("plain_json", "canonical_ejson") for group in receipt_groups)
        return (
            "同形显示值的历史回条保持独立证据命名空间，未被提升为 BSON 数值类型，也未混入边界碰撞组"
        )

    def check_stage_trace_complete() -> str:
        for occurrence_id, item in index.items():
            for path_id in ("plain", "canonical"):
                result = item[path_id]
                stages = result["stages"]
                assert len(stages) >= 5, (occurrence_id, path_id, len(stages))
                assert all("stage" in stage and "loss" in stage for stage in stages)
                assert "first_loss_stage" in result
                assert (
                    result["provable_low"] is not None or item["evidence_status"] != "numeric_bson"
                )
        return "24 条事件的两条路径均具备完整检查点链与可证区间字段"

    def check_naive_endpoint_regression_blind() -> str:
        naive = naive_endpoint_groups(index, "plain_json")
        naive_key_100 = [group for group in naive if group["endpoint_numeric_key"] == "100"]
        assert naive_key_100, "endpoint-only grouping should still see the equal endpoints"
        member_ids = naive_key_100[0]["occurrence_ids"]
        assert {"SPEC-BND-LOW", "SPEC-BND-HIGH"} <= set(member_ids)
        # The naive structure carries no type/loss/eligibility information:
        # it cannot distinguish the flipped eligibility.
        assert set(naive_key_100[0].keys()) == {"endpoint_numeric_key", "occurrence_ids"}
        dangerous = _find_group(collisions, "plain_json", "100")
        assert dangerous is not None
        assert dangerous["danger"] and "eligibility_flip" in dangerous["tags"]
        return "端点-only 回归只能看到同值；谱系感知回归额外定位首失环节与资格翻转"

    return [
        _check("curated.row_count_and_one_row_per_occurrence", check_row_count),
        _check("incident.boundary_pair_first_loss_stage", check_boundary_collision),
        _check("incident.boundary_eligibility_flip_detected", check_boundary_eligibility_flip),
        _check("incident.canonical_boundary_exact_preserved", check_canonical_boundary_preserved),
        _check("lineage.same_display_42_four_types_distinguished", check_type_family_42),
        _check("incident.int64_2p53_collision_detected", check_big_int64_collision),
        _check("edge.negative_zero_sign_preserved", check_negative_zero),
        _check("evidence.null_missing_receipt_distinguished", check_null_missing_receipts),
        _check("evidence.receipt_not_promoted_to_bson_type", check_receipt_not_promoted),
        _check("trace.every_item_has_stage_chain_and_range", check_stage_trace_complete),
        _check(
            "regression.finds_endpoint_equal_but_source_wrong",
            check_naive_endpoint_regression_blind,
        ),
    ]


def run_scale_checks(
    base: Path, total: int = DEFAULT_TOTAL, seed: int = DEFAULT_SEED
) -> list[CheckResult]:
    specs = generate_specs(total=total, seed=seed)

    def check_corpus_shape() -> str:
        assert len(specs) == total
        assert len({item.occurrence_id for item in specs}) == total
        return f"确定性语料 {total} 条、ID 唯一（seed={seed}），含 24 个固定 SPEC 事件"

    corpus_a = base / "scale-corpus-v8"
    out_a = base / "scale-out-a"
    corpus_b = base / "scale-corpus-v16"
    out_b = base / "scale-out-b"
    out_c = base / "scale-out-c-order"
    corpus_d = base / "scale-corpus-shuffled"
    out_d = base / "scale-out-d-shuffled-source"

    def check_audit_a_and_memory() -> str:
        write_corpus_dir(specs, corpus_a, volumes=8, seed=seed)
        summary = run_audit(corpus_a, out_a, memory_budget_mib=64)
        assert summary.total_rows == total
        assert summary.tracemalloc_peak_mib < 64, summary.tracemalloc_peak_mib
        return (
            f"100k 审计完成：{summary.total_rows} 行，指纹 {summary.ledger_digest[:12]}，"
            f"追踪峰值 {summary.tracemalloc_peak_mib:.2f} MiB < 64 MiB，"
            f"RSS {summary.rss_max_mib:.2f} MiB"
        )

    def check_shard_count_invariance() -> str:
        write_corpus_dir(specs, corpus_b, volumes=16, seed=seed)
        summary_b = run_audit(corpus_b, out_b, memory_budget_mib=None, trace_memory=False)
        comparison = compare_runs(out_a, out_b)
        assert comparison["identical"], json.dumps(comparison, indent=2)[:2000]
        assert summary_b.total_rows == total
        return "8 卷 vs 16 卷：ledger 指纹、逐条结果投影、碰撞组完全一致"

    def check_ingestion_order_invariance() -> str:
        names = [path.name for path in sorted((corpus_a / "volumes").glob("volume-*.bson"))]
        shuffled = names[:]
        random.Random(777).shuffle(shuffled)
        run_audit(
            corpus_a,
            out_c,
            volume_order=shuffled,
            memory_budget_mib=None,
            trace_memory=False,
        )
        comparison = compare_runs(out_a, out_c)
        assert comparison["identical"], json.dumps(comparison, indent=2)[:2000]
        return f"卷处理次序打乱 {shuffled}：结果完全一致"

    def check_source_record_order_invariance() -> str:
        write_corpus_dir(specs, corpus_d, volumes=8, shuffle_seed=4242, seed=seed)
        run_audit(corpus_d, out_d, memory_budget_mib=None, trace_memory=False)
        comparison = compare_runs(out_a, out_d)
        assert comparison["identical"], json.dumps(comparison, indent=2)[:2000]
        return "源记录顺序打乱后重新分卷再入库：结果完全一致"

    return [
        _check("scale.corpus_shape_100k_unique", check_corpus_shape),
        _check("scale.streaming_memory_under_64mib", check_audit_a_and_memory),
        _check("scale.shard_count_8_vs_16_identical", check_shard_count_invariance),
        _check("scale.volume_processing_order_identical", check_ingestion_order_invariance),
        _check("scale.source_reorder_reingest_identical", check_source_record_order_invariance),
    ]


def run_checks(
    workdir: str | Path | None = None, *, include_scale: bool = True
) -> list[CheckResult]:
    base = Path(workdir) if workdir is not None else Path(tempfile.mkdtemp(prefix="mh-acceptance-"))
    base.mkdir(parents=True, exist_ok=True)
    results = run_curated_checks(base)
    if include_scale:
        results.extend(run_scale_checks(base))
    return results


def all_passed(results: list[CheckResult]) -> bool:
    return all(result.ok for result in results)
