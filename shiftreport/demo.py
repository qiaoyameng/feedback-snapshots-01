"""一键重建场景库、演绎完整时间线、出件并跑全部校验。

运行：``python run_demo.py``（或 ``python -m shiftreport demo``）。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from . import scenario_data as sd
from .artifacts import build_manifest, export_all
from .scenario import (
    apply_ab_correction,
    apply_dst_correction,
    load_confirmed_view,
    signoff_c3_later_offset,
)
from .seed import build_base_database
from .storage import (
    DEFAULT_DB_PATH,
    OUTPUT_DIR,
    connect_db,
    fetch_report_lines,
)
from .verify import CheckBook, run_verification


def _four(rows: list[dict[str, Any]]) -> list[tuple]:
    return [(r["station_code"], r["shift_no"], r["event_no"], int(r["qty"])) for r in rows]


def _clean_generated(output_dir: Path, db_path: Path) -> None:
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    for sub in ("reports", "pending"):
        target = output_dir / sub
        if target.exists():
            shutil.rmtree(target)
    for name in ("audit_log.csv", "manifest.json", "verification.json", "confirmed_view.json"):
        target = output_dir / name
        if target.exists():
            target.unlink()


def print_summary(payload: dict[str, Any], ab_result: dict, crc_result: dict,
                  sig_result: dict) -> None:
    print("=" * 72)
    print("班报出件复算演示（aiosqlite + SQLite）")
    print("=" * 72)
    print("第一幕 A/B（原班表 周一22:00→周二06:00，+08:00）")
    print(f"  旧报 R-AB-OLD 四列: A/A-YE20261207/A1=3, A/A-YE20261207/A2=4, "
          f"B/B-YE20261207/B1=5（CSV 原件未改动）")
    print(f"  CR-A 后 A 新版: {ab_result['four_columns']}")
    print(f"  CR-A 审计工位范围: 仅 A；B1=5 与 B 合计保持不动")
    print("-" * 72)
    print("第二幕 DST 回拨（2026-11-01，墙钟 01:30 两次）")
    print(f"  UTC 排序: C1 -04:00 -> 05:30Z；CR-C 新截止 05:45Z；"
          f"C2 -05:00 -> 06:30Z")
    print(f"  CR-C 中间版 C: {crc_result['four_columns']}（C1 留早班，C2 保后班）")
    print(f"  C3 补签 -05:00 后最终 C: {sig_result['four_columns']}")
    print(f"  后班合计={sig_result['totals'].get(sd.C_LATE_SHIFT_NO)}（C2+C3 两件），"
          f"早班合计={sig_result['totals'].get(sd.C_EARLY_SHIFT_NO)}（C1 一件）；D1 不动")
    print("-" * 72)
    live = payload.get("live_concurrency", {})
    for check in live.get("checks", []):
        mark = "PASS" if check["ok"] else "FAIL"
        print(f"  [{mark}] {check['name']}: {check.get('note') or check.get('actual')}")
    print("-" * 72)
    print(f"校验合计: {payload['passed']}/{payload['check_count']} 通过，"
          f"失败 {payload['failed']}")
    for check in payload["checks"]:
        if not check["ok"]:
            print(f"  [FAIL] {check['name']}: expected={check['expected']} actual={check['actual']}")
    print("=" * 72)
    print(f"数据库: {DEFAULT_DB_PATH}")
    print(f"出件目录: {OUTPUT_DIR}")
    print(f"结论: {'全部口径校验通过，出件可复算' if payload['ok'] else '存在失败项，请检查'}")
    print("=" * 72)


async def run_demo(
    db_path: str | Path = DEFAULT_DB_PATH,
    output_dir: str | Path = OUTPUT_DIR,
    *,
    verbose: bool = True,
) -> dict[str, Any]:
    db_path = Path(db_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    _clean_generated(output_dir, db_path)

    if verbose:
        print("[1/7] 重建 aiosqlite 数据库并播种确定性场景（含旧四列 CSV 导入）...")
    await build_base_database(db_path, reset=True)

    # 读者连接：在所有更正/补签之前打开并持有一个读事务，模拟“还在翻旧日报”。
    reader = await connect_db(db_path)
    writer = await connect_db(db_path)
    try:
        await reader.execute("BEGIN")
        reader_ab_before = _four(await fetch_report_lines(reader, sd.AB_OLD_REPORT_ID))
        reader_dst_before = _four(await fetch_report_lines(reader, sd.DST_OLD_REPORT_ID))

        if verbose:
            print("[2/7] 应用 CR-A：A 夜班结束 06:00→05:30，仅重算 A ...")
        ab_result = await apply_ab_correction(writer)
        await writer.commit()

        if verbose:
            print("[3/7] 应用 CR-C：C 早班截止提前到 05:45Z（两个 01:30 UTC 之间）...")
        crc_result = await apply_dst_correction(writer)
        await writer.commit()

        live = CheckBook()
        c3_mid = await (
            await reader.execute("SELECT status FROM events WHERE event_id='C3'")
        ).fetchone()
        reader_dst_mid = _four(await fetch_report_lines(reader, sd.DST_OLD_REPORT_ID))
        live.expect("reader.held_snapshot_c3_pending_before_signoff",
                     c3_mid["status"], "PENDING",
                     "旧报读者的读事务快照中 C3 仍缺偏移待核")
        live.expect("reader.old_dst_report_unchanged_after_correction",
                     reader_dst_mid, reader_dst_before,
                     "CR-C 后读者重开/续读旧 DST 报，明细不变")

        if verbose:
            print("[4/7] C3 补签：明确为后一个偏移 -05:00，归入 C 后班 ...")
        sig_result = await signoff_c3_later_offset(writer)
        await writer.commit()

        c3_after = await (
            await reader.execute("SELECT status FROM events WHERE event_id='C3'")
        ).fetchone()
        reader_dst_after = _four(await fetch_report_lines(reader, sd.DST_OLD_REPORT_ID))
        reader_ab_after = _four(await fetch_report_lines(reader, sd.AB_OLD_REPORT_ID))
        live.expect("reader.held_snapshot_still_shows_pending_after_signoff",
                     c3_after["status"], "PENDING",
                     "补签提交后，尚未结束读事务的旧报读者仍停留在旧快照")
        live.expect("reader.old_dst_report_immutable_through_signoff",
                     reader_dst_after, reader_dst_before,
                     "已发 DST 旧报始终保有 C1/C2/D1 原明细")
        live.expect("reader.old_ab_report_immutable_through_correction",
                     reader_ab_after, sd.LEGACY_EXPECTED_ROWS,
                     "已发 A/B 旧报始终保有 A1=3/A2=4/B1=5")

        await reader.rollback()
    finally:
        await reader.close()
        await writer.close()

    if verbose:
        print("[5/7] 两个独立连接分别读取确认结果，比对一致性 ...")
    view1 = await load_confirmed_view(db_path)
    view2 = await load_confirmed_view(db_path)
    live.expect("two_independent_confirmed_reads_equal",
                 json.dumps(view2, ensure_ascii=False, sort_keys=True),
                 json.dumps(view1, ensure_ascii=False, sort_keys=True),
                 "两次独立读取的确认结果逐字段一致")

    if verbose:
        print("[6/7] 导出四列冻结 CSV、新版日报、追溯、待核清单与审计流水 ...")
    written = await export_all(db_path, output_dir, view=view1)

    checkpoint = await connect_db(db_path)
    await checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    await checkpoint.close()

    if verbose:
        print("[7/7] 运行独立校验电池并写 verification.json / manifest.json ...")
    verification = await run_verification(db_path, output_dir)
    verification["live_concurrency"] = live.to_payload()
    verification["ok"] = bool(verification["ok"] and live.ok)
    (output_dir / "verification.json").write_text(
        json.dumps(verification, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    manifest_path = build_manifest(db_path, written, verification, output_dir)

    if verbose:
        print_summary(verification, ab_result, crc_result, sig_result)
        print(f"manifest: {manifest_path}")
    return verification
