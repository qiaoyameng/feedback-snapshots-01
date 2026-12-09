#!/usr/bin/env python3
"""GSB1109-PERSONAL-62969 交付物独立校验脚本（仅标准库 + 可选 openpyxl）。

运行：
    .venv/bin/python verify_solution.py
    python3 verify_solution.py            # 若系统 Python 装有 openpyxl，会额外交叉读取

输出：
    deliverables/reports/verification_report.json
    deliverables/reports/verification_report.md
全部硬性检查通过时退出码为 0。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from gsb_signing.cli import reconcile  # noqa: E402
from gsb_signing.cachestore import read_cache  # noqa: E402
from gsb_signing.domain import evaluate_case, resolve_current_sign_versions  # noqa: E402
from gsb_signing.scenarios import (  # noqa: E402
    build_case_r1,
    build_case_r2_move,
    build_case_r2_scope,
    build_case_r3_pending,
    build_master,
)
from gsb_signing.xlsx_stream import read_sheet_grid, read_workbook_grids, sheet_names  # noqa: E402

DELIV = ROOT / "deliverables"
REPORTS = DELIV / "reports"

CHECK_RESULTS: list[dict] = []


def check(check_id: str, description: str, ok: bool, detail: str = "") -> bool:
    CHECK_RESULTS.append({"id": check_id, "description": description, "ok": bool(ok), "detail": detail})
    flag = "PASS" if ok else "FAIL"
    print(f"[{flag}] {check_id} {description}" + (f" — {detail}" if detail and not ok else ""))
    return bool(ok)


def summary_map(path: Path) -> dict[str, dict]:
    grid = read_sheet_grid(path, "月度汇总")
    result: dict[str, dict] = {}
    for row_index in range(4, 30):
        month = grid.get((row_index, 0))
        if not month or not isinstance(month, str) or len(month) != 7 or month[4] != "-":
            continue
        result[month] = {
            "status": grid.get((row_index, 1)),
            "den": grid.get((row_index, 2)),
            "num": grid.get((row_index, 3)),
            "rate_cached": grid.get((row_index, 4)),
            "frac": grid.get((row_index, 5)),
            "conflict": grid.get((row_index, 6)),
        }
    return result


def all_text(path: Path) -> str:
    grids = read_workbook_grids(path)
    chunks: list[str] = []
    for grid in grids.values():
        for value in grid.values():
            if value is not None:
                chunks.append(str(value))
    return "\n".join(chunks)


EXPECTED = {
    "R1": {
        "path": DELIV / "releases/R1-initial/GSB62969_case1_initial_R1.xlsx",
        "cache": DELIV / "releases/R1-initial/cache_R1-initial.json",
        "months": {
            "2026-01": ("可统计", 2, 1, "1/2", 0, 0.5),
            "2026-02": ("有资格未签约", 1, 0, "0/1", 0, 0.0),
            "2026-03": ("无可用资格", 0, 0, "—", 0, None),
        },
    },
    "R2-MOVE": {
        "path": DELIV / "releases/R2-move/GSB62969_case2_correction_move_R2A.xlsx",
        "cache": DELIV / "releases/R2-move/cache_R2-move.json",
        "months": {
            "2026-01": ("有资格未签约", 1, 0, "0/1", 0, 0.0),
            "2026-02": ("可统计", 1, 1, "1/1", 0, 1.0),
            "2026-03": ("无可用资格", 0, 0, "—", 0, None),
        },
    },
    "R2-SCOPE": {
        "path": DELIV / "releases/R2-scope/GSB62969_case3_correction_scope_R2B.xlsx",
        "cache": DELIV / "releases/R2-scope/cache_R2-scope.json",
        "months": {
            "2026-01": ("有资格未签约", 1, 0, "0/1", 0, 0.0),
            "2026-02": ("可统计", 1, 1, "1/1", 0, 1.0),
            "2026-03": ("无可用资格", 0, 0, "—", 0, None),
        },
    },
    "R3": {
        "path": DELIV / "releases/R3-pending/GSB62969_case4_withdraw_pending_R3.xlsx",
        "cache": DELIV / "releases/R3-pending/cache_R3-pending.json",
        "months": {
            "2026-01": ("有资格未签约", 1, 0, "0/1", 0, 0.0),
            "2026-02": ("待核", 1, 1, "待核", 1, "待核"),
            "2026-03": ("无可用资格", 0, 0, "—", 0, None),
        },
    },
    "MASTER": {
        "path": DELIV / "master/GSB62969_master_appendable.xlsx",
        "cache": DELIV / "master/cache_master_latest.json",
        "months": {
            "2026-01": ("有资格未签约", 1, 0, "0/1", 0, 0.0),
            "2026-02": ("可统计", 1, 1, "1/1", 0, 1.0),
            "2026-03": ("无可用资格", 0, 0, "—", 0, None),
            "2026-04": ("可统计", 2, 1, "1/2", 0, 0.5),
        },
    },
}

REQUIRED_SHEETS = ["封面与发行说明", "月度汇总", "有效参与行", "资格台账", "签约明细",
                   "版本与更正", "范围优先级", "签发台账", "对账", "争议与待核"]


def main() -> int:
    REPORTS.mkdir(parents=True, exist_ok=True)
    all_ok = True

    # 1) 产物存在性
    for key, spec in EXPECTED.items():
        all_ok &= check(f"ARTIFACT-{key}", f"{key} 工作簿与缓存存在",
                        spec["path"].exists() and spec["cache"].exists(),
                        f"{spec['path']}")
    extra_files = [
        DELIV / "cache/manifest.json",
        DELIV / "master/append_batch_2026-04.json",
        DELIV / "releases/R3-pending/previous/GSB62969_R2_move_snapshot.xlsx",
        DELIV / "releases/R3-pending/previous/cache_R2-move.json",
        DELIV / "bench/bench_result.json",
        ROOT / "SOLUTION.md",
    ]
    for path in extra_files:
        all_ok &= check(f"FILE-{path.name}", f"关键附属产物存在：{path.relative_to(ROOT)}", path.exists())

    # 2) 工作簿公式缓存值逐页核对任务书数字
    workbook_text: dict[str, str] = {}
    for key, spec in EXPECTED.items():
        if not spec["path"].exists():
            continue
        smap = summary_map(spec["path"])
        workbook_text[key] = all_text(spec["path"])
        for month, expected in spec["months"].items():
            actual = smap.get(month)
            if actual is None:
                all_ok &= check(f"NUM-{key}-{month}", f"{key} {month} 汇总行存在", False, "未读到月份行")
                continue
            exp_status, exp_den, exp_num, exp_frac, exp_conf, exp_rate = expected
            ok = (str(actual["status"]) == exp_status
                  and int(actual["den"]) == exp_den
                  and int(actual["num"]) == exp_num
                  and str(actual["frac"]) == exp_frac
                  and int(actual["conflict"]) == exp_conf)
            if exp_rate is not None and isinstance(exp_rate, float):
                ok = ok and abs(float(actual["rate_cached"]) - exp_rate) < 1e-9
            elif exp_rate == "待核":
                ok = ok and str(actual["rate_cached"]) == "待核"
            elif exp_rate is None:
                ok = ok and str(actual["rate_cached"]) == "—"
            all_ok &= check(f"NUM-{key}-{month}",
                            f"{key} {month} = {exp_frac}（状态 {exp_status}）", ok,
                            f"实际 status={actual['status']} den={actual['den']} num={actual['num']} "
                            f"frac={actual['frac']} rate={actual['rate_cached']} conf={actual['conflict']}")

        # 页签完整性
        names = sheet_names(spec["path"])
        missing = [name for name in REQUIRED_SHEETS if name not in names]
        if key == "R3" and "前版留存_R2M" not in names:
            missing.append("前版留存_R2M")
        all_ok &= check(f"SHEETS-{key}", f"{key} 页签齐全（含版本/对账/争议）", not missing, f"缺 {missing}")

    # 3) 工作簿缓存 vs 发行离线缓存 对账
    for key, spec in EXPECTED.items():
        if spec["path"].exists() and spec["cache"].exists():
            result = reconcile(spec["path"], spec["cache"])
            all_ok &= check(f"RECONCILE-{key}", f"{key} 工作簿公式缓存与离线缓存逐月一致", result["ok"])

    # 4) 内容关键词与审计链
    keyword_checks = [
        ("R1", ["SIGN-0001", "SIGN-0002", "QUAL-JAN-001", "QUAL-JAN-002", "QUAL-FEB-001",
                "PAPER-SUM-R1", "PAPER-SIGN-0001", "1/2", "0/1", "无可用资格", "跨部门", "范围优先级"]),
        ("R2-MOVE", ["CORR-MOVE-001", "GZ-2026-001", "APPR-EXIT-FEB-001", "TC-2026-002",
                     "IDEM-CORR-GZ-2026-001", "幂等忽略", "复制副本", "PAPER-SUM-R1",
                     "原件留存可查", "PAPER-SIGN-0001", "PAPER-SUM-R2M", "SIGN-0001",
                     "SIGN-VOID-001", "ZF-2026-004", "已作废", "PAPER-SIGN-VOID-001"]),
        ("R2-SCOPE", ["CORR-SCOPE-002", "GZ-2026-002", "RANGE-V2", "CORR-SCOPE-002-DRAFT",
                      "草稿", "不进入正式页", "PAPER-SUM-R2S", "IDEM-CORR-GZ-2026-002"]),
        ("R3", ["WD-SHIFT-003", "CF-R3-001", "QUAL-R3-SHIFT", "SIGN-R3-EAST", "SIGN-R3-WEST",
                "待核", "前版留存", "PRIO-EXCL-EAST", "PAPER-NOTICE-R3", "两个区域"]),
        ("MASTER", ["APPEND-2026-04", "QUAL-APR-001", "QUAL-APR-002", "SIGN-APR-001",
                    "SIGN-APR-002", "PAPER-SUM-MASTER-APR"]),
    ]
    for key, keywords in keyword_checks:
        text = workbook_text.get(key, "")
        missing = [word for word in keywords if word not in text]
        all_ok &= check(f"CONTENT-{key}", f"{key} 包含稳定ID/版本链/纸件/更正关键证据", not missing,
                        f"缺失关键词：{missing}")

    # R2-SCOPE 的关键机制：签约仍是 v1（原始一月），而资格范围修订把名额计入二月
    scope_bundle = build_case_r2_scope()
    scope_eval = evaluate_case(scope_bundle.case_id, scope_bundle.release_id, scope_bundle.months,
                               scope_bundle.quals, scope_bundle.signs, scope_bundle.conflicts)
    q_current = {q.qual_id: q for q in scope_bundle.quals if q.status != "draft"}
    q_j1_versions = sorted(q.version for q in scope_bundle.quals if q.qual_id == "QUAL-JAN-001")
    sign_0001_versions = sorted(s.version for s in scope_bundle.signs if s.sign_id == "SIGN-0001")
    feb_slot = next(slot for slot in scope_eval.slots if slot.month == "2026-02" and slot.qual_id == "QUAL-JAN-001")
    scope_mechanism_ok = (q_j1_versions == [1, 2, 3] and q_current["QUAL-JAN-001"].version == 3
                          and q_current["QUAL-JAN-001"].range_revision == "RANGE-V2"
                          and sign_0001_versions == [1]
                          and feb_slot.counts_numerator and feb_slot.winner_sign_id == "SIGN-0001")
    all_ok &= check("MECH-SCOPE-B", "范围更正 B：签约不迁版（仍 v1/原始一月），资格 RANGE-V2 决定计入二月",
                    scope_mechanism_ok,
                    f"qual versions={q_j1_versions}, sign versions={sign_0001_versions}, "
                    f"feb winner={feb_slot.winner_sign_id}")

    # 5) 引擎不变量：初版跨部门去重、迁移、冲突、幂等
    r1_bundle = build_case_r1()
    r1_eval = evaluate_case(r1_bundle.case_id, r1_bundle.release_id, r1_bundle.months,
                            r1_bundle.quals, r1_bundle.signs)
    jan_slot = next(s for s in r1_eval.slots if s.month == "2026-01" and s.qual_id == "QUAL-JAN-001")
    r1_dedup_ok = (len(jan_slot.claims) == 2
                   and {c["region"] for c in jan_slot.claims} == {"华东区域", "华西区域"}
                   and jan_slot.winner_sign_id == "SIGN-0001"
                   and jan_slot.counts_numerator is True
                   and any(e["stable_id"] == "SIGN-0002" and e["kind"] == "deduped_cross_dept_claim"
                           for e in r1_eval.excluded_rows))
    all_ok &= check("ENGINE-CROSSDEPT", "同一资格跨部门双签按优先级只占一个名额（R1 一月仍 1/2）", r1_dedup_ok,
                    f"claims={[(c['sign_id'], c['region'], c['priority_rank']) for c in jan_slot.claims]} winner={jan_slot.winner_sign_id}")

    void_bundle = build_case_r2_move()
    void_eval = evaluate_case(void_bundle.case_id, void_bundle.release_id, void_bundle.months,
                              void_bundle.quals, void_bundle.signs, void_bundle.conflicts)
    void_versions = sorted((s.version, s.status) for s in void_bundle.signs if s.sign_id == "SIGN-VOID-001")
    void_slot = next(s for s in void_eval.slots if s.qual_id == "QUAL-JAN-002" and s.month == "2026-01")
    void_claim = next(c for c in void_slot.claims if c["sign_id"] == "SIGN-VOID-001")
    void_ok = (void_versions == [(1, "signed"), (2, "voided")]
               and void_claim["status"] == "voided"
               and void_slot.counts_numerator is False
               and void_eval.month_map()["2026-01"].rate_text == "0/1"
               and any(p.paper_id == "PAPER-SIGN-VOID-001" for p in void_bundle.papers)
               and any(c.event_id == "VOID-JAN-002-001" for c in void_bundle.corrections))
    all_ok &= check("ENGINE-VOID-TRACE", "作废签约保留 v1 原记录与纸件，当前 v2 已作废不占分子", void_ok,
                    f"versions={void_versions}, claim_status={void_claim['status']}")

    r2_bundle = build_case_r2_move()
    r2_eval = evaluate_case(r2_bundle.case_id, r2_bundle.release_id, r2_bundle.months,
                            r2_bundle.quals, r2_bundle.signs)
    feb_j1_slots = [s for s in r2_eval.slots if s.month == "2026-02" and s.qual_id == "QUAL-JAN-001"]
    r2_idem_ok = (len(feb_j1_slots) == 1
                  and feb_j1_slots[0].qual_version == 2
                  and feb_j1_slots[0].winner_sign_id == "SIGN-0001"
                  and r2_eval.month_map()["2026-01"].denominator == 1
                  and r2_eval.month_map()["2026-02"].numerator == 1)
    # 模拟更正重发/复制：追加一条与当前 v2 完全同身份同版本的官方行，投影不得新增
    current_sign_v2 = next(
        s for s in r2_bundle.signs
        if s.sign_id == "SIGN-0001" and s.version == 2 and s.row_kind == "official"
    )
    duplicated_signs = list(r2_bundle.signs) + [current_sign_v2]
    r2_eval_dup = evaluate_case(r2_bundle.case_id, r2_bundle.release_id, r2_bundle.months,
                               r2_bundle.quals, duplicated_signs)
    dup_ok = (len([s for s in r2_eval_dup.slots if s.month == "2026-02" and s.qual_id == "QUAL-JAN-001"]) == 1
              and r2_eval_dup.month_map()["2026-02"].numerator == 1
              and r2_eval_dup.fingerprint == r2_eval.fingerprint)
    all_ok &= check("ENGINE-IDEMPOTENT", "更正重发/重复行不增件、不改变指纹与月率", r2_idem_ok and dup_ok,
                    f"slots={len(feb_j1_slots)}, fingerprint stable={r2_eval_dup.fingerprint == r2_eval.fingerprint}")

    r3_bundle = build_case_r3_pending(previous_stats={"months": r2_eval.to_cache_dict()["months"]})
    r3_eval = evaluate_case(r3_bundle.case_id, r3_bundle.release_id, r3_bundle.months,
                            r3_bundle.quals, r3_bundle.signs, r3_bundle.conflicts)
    r3_ok = (r3_eval.release_status == "pending_review"
             and r3_eval.month_map()["2026-02"].status == "pending_review"
             and len(r3_eval.conflicts) == 1
             and r3_eval.conflicts[0]["regions"] == ["华东区域", "华西区域"])
    all_ok &= check("ENGINE-R3-CONFLICT", "收班撤回致双区域同名额 → 待核且争议可追溯", r3_ok,
                    f"status={r3_eval.release_status}, conflicts={len(r3_eval.conflicts)}")

    master_bundle = build_master()
    master_eval_a = evaluate_case(master_bundle.case_id, master_bundle.release_id,
                                  master_bundle.months, master_bundle.quals, master_bundle.signs)
    master_eval_b = evaluate_case(master_bundle.case_id, master_bundle.release_id,
                                  master_bundle.months, master_bundle.quals, master_bundle.signs)
    all_ok &= check("ENGINE-FINGERPRINT", "同一数据两次评估指纹稳定",
                     isinstance(master_eval_a.fingerprint, str) and len(master_eval_a.fingerprint) == 64
                     and master_eval_a.fingerprint == master_eval_b.fingerprint)

    # 6) 离线缓存 manifest 与各发行缓存
    manifest = read_cache(DELIV / "cache/manifest.json") if (DELIV / "cache/manifest.json").exists() else None
    manifest_entries = manifest["releases"] if manifest else []
    manifest_ok = len(manifest_entries) >= 5 and all(
        (DELIV / entry["workbook"]).exists() and (DELIV / entry["cache"]).exists()
        for entry in manifest_entries)
    all_ok &= check("CACHE-MANIFEST", "manifest 索引 5 个发行且路径均存在（相对 deliverables/）", manifest_ok,
                    f"entries={len(manifest_entries)}")
    for key, spec in EXPECTED.items():
        cache = read_cache(spec["cache"])
        cache_ok = cache["release_id"] and len(cache["months"]) == len(spec["months"])
        for month, expected in spec["months"].items():
            item = next((m for m in cache["months"] if m["month"] == month), None)
            if item is None or item["denominator"] != expected[1] or item["numerator"] != expected[2] or item["rate_text"] != expected[3]:
                cache_ok = False
        all_ok &= check(f"CACHE-{key}", f"{key} 离线缓存按月数值与任务书一致", cache_ok)
    r3_cache = read_cache(EXPECTED["R3"]["cache"])
    prev_ok = r3_cache.get("previous_release", {}).get("release_id") == "REL-2026-R2-MOVE" and \
        (DELIV / "releases/R3-pending/previous/cache_R2-move.json").exists()
    all_ok &= check("CACHE-R3-PREVIOUS", "R3 缓存声明并附带前版 R2-MOVE", prev_ok)

    # 7) 十万资格基准约束
    bench_path = DELIV / "bench/bench_result.json"
    if bench_path.exists():
        bench = json.loads(bench_path.read_text(encoding="utf-8"))
        corr = bench["correction"]
        bench_checks = {
            "BENCH-ROWS": bench["rows_requested"] == 100_000 and corr["qualification_rows"] == 100_000,
            "BENCH-TOUCH": corr["touched_fraction"] < 0.25 and corr["touch_within_limit"],
            "BENCH-MEM": corr["extra_peak_rss_mib"] <= 160.0 and corr["memory_within_limit"],
            "BENCH-OTHER-MONTHS": corr["other_months_stats_unchanged"],
            "BENCH-AFFECTED": corr["affected_months_changed"],
            "BENCH-PASSED": bench["passed"] and corr["passed"],
        }
        for check_id, ok in bench_checks.items():
            detail = json.dumps({k: corr.get(k) for k in
                                 ("touched_fraction", "touched_detail_rows", "total_detail_rows",
                                  "extra_peak_rss_mib", "correction_peak_rss_mib",
                                  "other_months_stats_unchanged", "affected_months_changed")},
                                ensure_ascii=False) if check_id in ("BENCH-TOUCH", "BENCH-MEM") else ""
            all_ok &= check(check_id, f"十万档基准约束 {check_id}", ok, detail)
        corrected = Path(corr["corrected_workbook"])
        if corrected.exists():
            bench_grid = read_sheet_grid(corrected, "月度汇总")
            bench_map = {}
            for row_index in range(1, 13):  # 基准簿表头在 0-based=0，数据在 1..12
                month = bench_grid.get((row_index, 0))
                if month:
                    bench_map[str(month)] = {
                        "den": int(bench_grid.get((row_index, 1)) or 0),
                        "num": int(bench_grid.get((row_index, 2)) or 0),
                    }
            after = corr["after_summary"]
            grid_ok = all(bench_map.get(m, {}).get("den") == after[m]["denominator"]
                          and bench_map.get(m, {}).get("num") == after[m]["numerator"]
                          for m in after)
            all_ok &= check("BENCH-WORKBOOK", "更正后十万档工作簿汇总缓存与基准计量一致", grid_ok,
                            f"parsed={bench_map.get('2026-01')} vs after={after.get('2026-01')}")
    else:
        all_ok &= check("BENCH-RESULT", "十万资格基准结果存在", False, "未运行基准（运行 build_solution.py 不带 --skip-bench）")

    # 8) openpyxl 第三方读取器交叉验证（环境具备时）
    try:
        import openpyxl  # type: ignore

        oq_ok = True
        details = []
        for key, spec in EXPECTED.items():
            wb = openpyxl.load_workbook(spec["path"], data_only=True)
            ws = wb["月度汇总"]
            for row in range(5, 5 + len(spec["months"])):
                month = ws.cell(row, 1).value
                if month not in spec["months"]:
                    continue
                expected = spec["months"][month]
                if str(ws.cell(row, 2).value) != expected[0] or int(ws.cell(row, 3).value) != expected[1]:
                    oq_ok = False
                    details.append(f"{key}/{month}")
        all_ok &= check("OPENPYXL", f"openpyxl {openpyxl.__version__} data_only 交叉读取全部一致", oq_ok,
                        f"不一致：{details}")
    except ImportError:
        print("[SKIP] OPENPYXL 环境无 openpyxl，已用标准库 XML 读取完成等价校验")

    # 9) 解决方案文档
    solution_doc = ROOT / "SOLUTION.md"
    if solution_doc.exists():
        doc_text = solution_doc.read_text(encoding="utf-8")
        doc_terms = ["1/2", "0/1", "1/1", "待核", "160", "四分之一", "稳定身份", "离线缓存", "追加"]
        missing_terms = [term for term in doc_terms if term not in doc_text]
        all_ok &= check("DOC-SOLUTION", "SOLUTION.md 覆盖任务书全部关键约束", not missing_terms,
                        f"缺关键词 {missing_terms}")

    report = {
        "task": "GSB1109-PERSONAL-62969",
        "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_checks": len(CHECK_RESULTS),
        "passed_checks": sum(1 for item in CHECK_RESULTS if item["ok"]),
        "all_passed": all_ok,
        "checks": CHECK_RESULTS,
    }
    (REPORTS / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# GSB1109-PERSONAL-62969 校验报告",
        "",
        f"- 校验时间：{report['verified_at']}",
        f"- 检查项：{report['passed_checks']}/{report['total_checks']} 通过",
        f"- 总体结论：{'全部通过 ✅' if all_ok else '存在失败 ❌'}",
        "",
        "| 检查ID | 说明 | 结果 | 细节 |",
        "| --- | --- | --- | --- |",
    ]
    for item in CHECK_RESULTS:
        detail = (item["detail"] or "").replace("|", "\\|").replace("\n", " ")[:180]
        lines.append(f"| {item['id']} | {item['description']} | {'PASS' if item['ok'] else 'FAIL'} | {detail} |")
    (REPORTS / "verification_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\n=== {report['passed_checks']}/{report['total_checks']} checks passed; "
          f"report: {REPORTS / 'verification_report.md'} ===")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
