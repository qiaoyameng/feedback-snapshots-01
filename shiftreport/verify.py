"""可独立复跑的校验：把题面每条硬性口径变成可执行断言。

``run_verification`` 只依赖已落库的 aiosqlite 数据库与 ``data/`` 下的
旧四列 CSV，可被 CLI、演示脚本和单元测试重复调用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Optional

from . import scenario_data as sd
from .domain import Window, assign_window, utc_sorted
from .scenario import load_confirmed_view
from .storage import (
    LEGACY_CSV_PATH,
    LEGACY_HEADER,
    audit_station_delta,
    connect_db,
    fetch_report_lines,
)
from .reports import read_csv_rows


@dataclass
class Check:
    name: str
    ok: bool
    expected: Any = None
    actual: Any = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CheckBook:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def expect(self, name: str, actual: Any, expected: Any, note: str = "") -> bool:
        ok = actual == expected
        self.checks.append(Check(name, ok, expected, actual, note))
        return ok

    def require(self, name: str, condition: bool, actual: Any = None,
                expected: Any = True, note: str = "") -> bool:
        self.checks.append(Check(name, bool(condition), expected, actual, note))
        return bool(condition)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def to_payload(self) -> dict[str, Any]:
        return {"ok": self.ok, "check_count": len(self.checks),
                "passed": sum(1 for c in self.checks if c.ok),
                "failed": sum(1 for c in self.checks if not c.ok),
                "checks": [c.to_dict() for c in self.checks]}


def _four(rows: list[dict[str, Any]]) -> list[tuple]:
    return [(r["station_code"], r["shift_no"], r["event_no"], int(r["qty"])) for r in rows]


async def run_verification(
    db_path: str | Path, output_dir: str | Path | None = None
) -> dict[str, Any]:
    book = CheckBook()
    db_path = Path(db_path)
    db = await connect_db(db_path)

    try:
        # 1) 先前留下的四列 CSV：表头、记录数、内容不变 --------------------
        header, raw_rows = read_csv_rows(LEGACY_CSV_PATH)
        csv_rows = [(r[0], r[1], r[2], int(r[3])) for r in raw_rows if r]
        book.expect("legacy_csv.header", header, LEGACY_HEADER,
                    "旧四列 CSV 列名必须恰为 工位,原班号,原事件号,件数")
        book.expect("legacy_csv.rows", csv_rows, sd.LEGACY_EXPECTED_ROWS,
                    "A1=3/A2=4/B1=5 及原班号原样可读")

        meta_sha = await (
            await db.execute("SELECT value FROM meta WHERE key='legacy_csv_sha256'")
        ).fetchone()
        import hashlib
        file_sha = hashlib.sha256(LEGACY_CSV_PATH.read_bytes()).hexdigest()
        book.expect("legacy_csv.sha_matches_db_meta", meta_sha["value"] if meta_sha else None,
                    file_sha)

        # 2) 已发旧报 R-AB-OLD 与 CSV 逐行一致 ---------------------------
        ab_old = await fetch_report_lines(db, sd.AB_OLD_REPORT_ID)
        book.expect("ab_old.matches_legacy_csv", _four(ab_old), sd.LEGACY_EXPECTED_ROWS)
        ab_old_meta = await (
            await db.execute("SELECT kind, source, frozen FROM report_versions WHERE report_id=?",
                             (sd.AB_OLD_REPORT_ID,))
        ).fetchone()
        book.expect("ab_old.kind_frozen",
                    (ab_old_meta["kind"], int(ab_old_meta["frozen"])),
                    ("ISSUED_OLD", 1))

        # 3) 不可变触发器：改/删已发明细必须被拒 --------------------------
        for label, sql, params in (
            ("update", "UPDATE report_lines SET qty=999 WHERE report_id=?",
             (sd.AB_OLD_REPORT_ID,)),
            ("delete", "DELETE FROM report_lines WHERE report_id=?",
             (sd.AB_OLD_REPORT_ID,)),
        ):
            blocked = False
            error = ""
            try:
                await db.execute("BEGIN")
                await db.execute(sql, params)
                await db.commit()
            except Exception as exc:  # aiosqlite 透传 sqlite3 异常
                blocked = True
                error = f"{type(exc).__name__}: {exc}"
                try:
                    await db.rollback()
                except Exception:
                    pass
            book.require(f"immutable.report_lines.{label}_blocked", blocked,
                         actual=error, expected="RAISE(ABORT)")
        ab_old_again = await fetch_report_lines(db, sd.AB_OLD_REPORT_ID)
        book.expect("immutable.ab_old_unchanged_after_attack", _four(ab_old_again),
                    sd.LEGACY_EXPECTED_ROWS)

        # 2b) 数据库内以原中文列名暴露的四列直读视图 ------------------------
        view_rows = await db.execute_fetchall(
            'SELECT "工位", "原班号", "原事件号", "件数" FROM v_legacy_shift_report'
        )
        book.expect("legacy_csv.sql_view_four_columns",
                    [tuple(row) for row in view_rows], sd.LEGACY_EXPECTED_ROWS,
                    "可用 SELECT 工位,原班号,原事件号,件数 直接重读旧报")
        dst_view_rows = await db.execute_fetchall(
            'SELECT "工位", "原班号", "原事件号", "件数" FROM v_dst_old_shift_report'
        )
        book.expect("dst_old.sql_view_four_columns",
                    [tuple(row) for row in dst_view_rows], [
                        ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
                        ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
                        ("D", sd.D_SHIFT_NO, "D1", 1),
                    ])

        # 4) 原口径可复算旧报（A+B）--------------------------------------
        from .scenario import recompute_station_report_lines
        calc_a_orig = await recompute_station_report_lines(db, sd.CAL_AB_ORIG, "A")
        calc_b_orig = await recompute_station_report_lines(db, sd.CAL_AB_ORIG, "B")
        repro_ab = _four(calc_a_orig) + _four(calc_b_orig)
        book.expect("recompute.ab_orig_matches_issued_old", repro_ab,
                    sd.LEGACY_EXPECTED_ROWS,
                    "用事件时间+原班窗重算必须复现已发旧报")

        # 5) CR-A 更正后的 A 新版：只保 A1，A2 移到下一班 -------------------
        cr_a = await (
            await db.execute("SELECT * FROM corrections WHERE correction_id=?",
                             (sd.CR_A_ID,))
        ).fetchone()
        book.require("cra.correction_present", cr_a is not None,
                     actual=dict(cr_a) if cr_a else None)
        book.expect("cra.new_end_epoch", int(cr_a["new_end_epoch"]) if cr_a else None,
                    sd.A_NIGHT_END_CR_EPOCH)
        a_new = await fetch_report_lines(db, sd.AB_NEW_A_REPORT_ID)
        book.expect(
            "cra.a_new_lines", _four(a_new),
            [
                ("A", sd.A_NIGHT_SHIFT_NO, "A1", 3),
                ("A", sd.A_DAY_SHIFT_NO, "A2", 4),
            ],
            "00:15 的 A1 留在原班号夜班；05:45 的 A2 移到 05:30 接岗的下一班",
        )
        a1_line = next(r for r in a_new if r["event_no"] == "A1")
        a2_line = next(r for r in a_new if r["event_no"] == "A2")
        book.expect("cra.a1_window", a1_line["window_id"], sd.W_A_NIGHT_CR1)
        book.expect("cra.a2_window", a2_line["window_id"], sd.W_A_DAY_CR1)

        # 6) 恰好 05:30 的来件归后班（半开区间边界探针）------------------
        night_cr = Window(sd.W_A_NIGHT_CR1, "A", sd.A_NIGHT_SHIFT_NO, "",
                           sd.A_NIGHT_START_EPOCH, sd.A_NIGHT_END_CR_EPOCH)
        day_cr = Window(sd.W_A_DAY_CR1, "A", sd.A_DAY_SHIFT_NO, "",
                        sd.A_NIGHT_END_CR_EPOCH, sd.A_DAY_END_EPOCH)
        boundary_owner = assign_window(sd.A_NIGHT_END_CR_EPOCH, [night_cr, day_cr])
        before_owner = assign_window(sd.A_NIGHT_END_CR_EPOCH - 1, [night_cr, day_cr])
        book.expect("boundary.exact_0530_goes_later_shift",
                    boundary_owner.window_id if boundary_owner else None,
                    sd.W_A_DAY_CR1, "截止时刻本身属于后班")
        book.expect("boundary.one_second_before_stays_night",
                    before_owner.window_id if before_owner else None,
                    sd.W_A_NIGHT_CR1)

        # 7) B 记录与合计不动，且 CR-A run 只有 A 的审计 -------------------
        b_in_old = [r for r in ab_old if r["station_code"] == "B"]
        book.expect("b.legacy_row_unchanged", _four(b_in_old),
                    [("B", sd.B_SHIFT_NO, "B1", 5)])
        delta_a = await audit_station_delta(db, sd.RUN_CR_A)
        book.expect("cra.audit_scope_only_A", delta_a, {"A": 3},
                    "一次单工位更正不得给 B 新增读写/重算记录")

        # 8) DST：两个 01:30 按 UTC 排序且不合并 --------------------------
        ordered = utc_sorted([
            _event_like("C2", sd.C2_EPOCH), _event_like("C1", sd.C1_EPOCH),
        ])
        book.expect("dst.utc_order", [e.event_id for e in ordered], ["C1", "C2"],
                    "同墙钟 01:30 必须按各自偏移换算的 UTC 排序")
        book.require("dst.cutoff_between_two_0130",
                     sd.C1_EPOCH < sd.C_EARLY_END_CR_EPOCH < sd.C2_EPOCH,
                     actual=[sd.C1_EPOCH, sd.C_EARLY_END_CR_EPOCH, sd.C2_EPOCH])
        book.expect("dst.instants_distinct", sd.C2_EPOCH - sd.C1_EPOCH, 3600,
                    "两次 01:30 实际相差一小时，不得按墙钟合并")

        # 9) DST 旧报冻结内容（C1 早 / C2 后 / D1 对照，无 C3）-------------
        dst_old = await fetch_report_lines(db, sd.DST_OLD_REPORT_ID)
        book.expect("dst_old.lines", _four(dst_old), [
            ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
            ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
            ("D", sd.D_SHIFT_NO, "D1", 1),
        ])
        book.require("dst_old.excludes_pending_c3",
                     all(r["event_no"] != "C3" for r in dst_old))

        # 10) CR-C 作用域仅 C，D 班表与记录不动 ----------------------------
        cr_c = await (
            await db.execute("SELECT * FROM corrections WHERE correction_id=?",
                             (sd.CR_C_ID,))
        ).fetchone()
        book.require("crc.correction_present", cr_c is not None)
        delta_c = await audit_station_delta(db, sd.RUN_CR_C)
        book.expect("crc.audit_scope_only_C", delta_c, {"C": 3})
        d_window = await (
            await db.execute("SELECT end_epoch, correction_id FROM shift_windows WHERE window_id=?",
                             (sd.W_D_NIGHT,))
        ).fetchone()
        book.expect("d.window_unchanged",
                    (int(d_window["end_epoch"]), d_window["correction_id"]),
                    (sd.D_END_EPOCH, None))
        d_corr = await (
            await db.execute("SELECT COUNT(*) AS n FROM corrections WHERE station_code='D'")
        ).fetchone()
        book.expect("d.no_correction", int(d_corr["n"]), 0)

        # 11) 更正后、补签前的中间版：C1 留早班，C2 保后班 ----------------
        dst_rev = await fetch_report_lines(db, sd.DST_C_REVISED_REPORT_ID)
        book.expect("dst_revised.lines_before_signoff", _four(dst_rev), [
            ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
            ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
        ])
        c1_rev = next(r for r in dst_rev if r["event_no"] == "C1")
        c2_rev = next(r for r in dst_rev if r["event_no"] == "C2")
        book.expect("dst_revised.c1_retained_early", c1_rev["window_id"], sd.W_C_EARLY_CR1,
                   "新截止 05:45Z 晚于 C1 的 05:30Z，早一件在范围内保留")
        book.expect("dst_revised.c2_stays_late", c2_rev["window_id"], sd.W_C_LATE_ORIG,
                   "带后一个偏移的 C2（06:30Z）保在后班")

        # 12) C3 补签为后偏移，后班多该件 ----------------------------------
        signoff = await (
            await db.execute("SELECT * FROM signoffs WHERE signoff_id=?",
                             (sd.SIG_C3_ID,))
        ).fetchone()
        book.require("signoff.present", signoff is not None)
        book.expect("signoff.declared_offset",
                    int(signoff["declared_offset_minutes"]) if signoff else None,
                    sd.C3_DECLARED_OFFSET)
        book.expect("signoff.declared_utc_equals_c2",
                    int(signoff["declared_utc_epoch"]) if signoff else None,
                    sd.C2_EPOCH)
        c3_event = await (
            await db.execute("SELECT status, offset_minutes, utc_epoch FROM events WHERE event_id='C3'")
        ).fetchone()
        book.expect("c3.event_confirmed_late_offset",
                    (c3_event["status"], int(c3_event["offset_minutes"]),
                     int(c3_event["utc_epoch"])),
                    ("CONFIRMED", -300, sd.C2_EPOCH))
        history = await db.execute_fetchall(
            "SELECT stage, offset_minutes, status FROM event_history WHERE event_id='C3' ORDER BY history_id"
        )
        history_tuples = [(r["stage"], r["offset_minutes"], r["status"]) for r in history]
        book.expect("c3.history_preserves_missing_then_signoff", history_tuples,
                    [("SEED", None, "PENDING"), ("SIGNOFF", -300, "CONFIRMED")],
                    "缺偏移原貌与补签结论都要能追到")
        queue = await (
            await db.execute("SELECT status, resolved_signoff_id FROM review_queue WHERE event_id='C3'")
        ).fetchone()
        book.expect("c3.review_resolved",
                    (queue["status"], queue["resolved_signoff_id"]),
                    ("RESOLVED", sd.SIG_C3_ID))

        # 13) 最终确认版：早班 C1=1，后班 C2+C3=2，三件独立成行 -------------
        dst_final = await fetch_report_lines(db, sd.DST_C_FINAL_REPORT_ID)
        book.expect("dst_final.lines", _four(dst_final), [
            ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
            ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
            ("C", sd.C_LATE_SHIFT_NO, "C3", 1),
        ], "补签原缺偏移件明确为后一个偏移后，后班多 C3，其余班照旧")
        late_qty = sum(int(r["qty"]) for r in dst_final if r["shift_no"] == sd.C_LATE_SHIFT_NO)
        early_qty = sum(int(r["qty"]) for r in dst_final if r["shift_no"] == sd.C_EARLY_SHIFT_NO)
        book.expect("dst_final.totals", {"early": early_qty, "late": late_qty},
                    {"early": 1, "late": 2})
        book.require("dst_final.distinct_event_rows",
                     len({r["event_id"] for r in dst_final}) == 3,
                     actual=[r["event_id"] for r in dst_final])

        # 14) 审计只追加触发器 ----------------------------------------------
        audit_blocked = False
        try:
            await db.execute("BEGIN")
            await db.execute("DELETE FROM audit_log WHERE audit_id=(SELECT MIN(audit_id) FROM audit_log)")
            await db.commit()
        except Exception as exc:
            audit_blocked = "ABORT" in str(exc) or "frozen" in str(exc) or "append-only" in str(exc)
            try:
                await db.rollback()
            except Exception:
                pass
        book.require("audit.append_only_trigger", audit_blocked)

    finally:
        await db.close()

    # 15) 两次独立连接读取确认结果，必须逐字段一致 --------------------------
    view1 = await load_confirmed_view(db_path)
    view2 = await load_confirmed_view(db_path)
    book.expect("reads.two_independent_views_equal",
                json.dumps(view2, ensure_ascii=False, sort_keys=True),
                json.dumps(view1, ensure_ascii=False, sort_keys=True))
    book.expect("reads.ab_new_daily",
                [tuple(r) for r in view1["ab"]["new_daily_four_columns"]],
                sorted([
                    ("A", sd.A_NIGHT_SHIFT_NO, "A1", 3),
                    ("A", sd.A_DAY_SHIFT_NO, "A2", 4),
                    ("B", sd.B_SHIFT_NO, "B1", 5),
                ], key=lambda x: (x[0], x[1], x[2])))
    book.expect("reads.dst_new_daily",
                [tuple(r) for r in view1["dst"]["new_daily_four_columns"]],
                sorted([
                    ("C", sd.C_EARLY_SHIFT_NO, "C1", 1),
                    ("C", sd.C_LATE_SHIFT_NO, "C2", 1),
                    ("C", sd.C_LATE_SHIFT_NO, "C3", 1),
                    ("D", sd.D_SHIFT_NO, "D1", 1),
                ], key=lambda x: (x[0], x[1], x[2])))
    book.expect("reads.pending_open_empty_after_signoff", view1["pending_open"], [])
    book.expect("reads.pending_history_c3",
                 [(p["event_id"], p["status"], p["resolved_signoff_id"])
                  for p in view1["pending_history"]],
                 [("C3", "RESOLVED", sd.SIG_C3_ID)])

    # 16) 已导出的 CSV 出件可直接重读且内容正确 -----------------------------
    if output_dir is not None and Path(output_dir).exists():
        out = Path(output_dir)
        expected_csv_checks = [
            (out / "reports" / "20261208_旧日报_四列冻结.csv",
             LEGACY_HEADER, sd.LEGACY_EXPECTED_ROWS),
            (out / "reports" / "20261101_旧日报_DST_四列冻结.csv",
             LEGACY_HEADER, [
                 ("C", sd.C_EARLY_SHIFT_NO, "C1", "1"),
                 ("C", sd.C_LATE_SHIFT_NO, "C2", "1"),
                 ("D", sd.D_SHIFT_NO, "D1", "1"),
             ]),
        ]
        for path, expected_header, expected_rows in expected_csv_checks:
            if not path.exists():
                book.require(f"artifact.exists:{path.name}", False, actual="missing")
                continue
            header, rows = read_csv_rows(path)
            str_rows = [(r[0], r[1], r[2], r[3]) for r in rows if r]
            expected_str = [(str(a), str(b), str(c), str(d)) for a, b, c, d in expected_rows]
            book.expect(f"artifact.csv:{path.name}", (header, str_rows),
                         (expected_header, expected_str))

    payload = book.to_payload()
    payload["db_path"] = str(db_path)
    return payload


def _event_like(event_id: str, epoch: int):
    from .domain import Event
    return Event(event_id=event_id, station_code="C", event_no=event_id, qty=1,
                 wall_time="", offset_minutes=-300, utc_epoch=epoch)
