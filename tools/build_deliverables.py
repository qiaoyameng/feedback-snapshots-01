#!/usr/bin/env python3
"""构建 GSB1109-PERSONAL-62975 全部 XlsxWriter 交付物与核验规格。

运行：.venv/bin/python tools/build_deliverables.py
产物：deliverables/GSB62975-01..04.* ；audit/verification_spec.json
"""

from __future__ import annotations

import csv
import shutil
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parents[0]
sys.path.insert(0, str(TOOLS_DIR))

import fee_data as fd  # noqa: E402
from build_common import OUT_DIR, Spec  # noqa: E402
from build_old import build_old_book  # noqa: E402
from build_main import build_main_book  # noqa: E402
from build_diff import build_diff_book  # noqa: E402


def assert_consistency() -> None:
    old_qty = sum(p.old_qty for p in fd.PAPERS if p.kind == "H1_OLD")
    old_amt = round(sum(p.old_amount for p in fd.PAPERS if p.kind == "H1_OLD"), 2)
    assert (old_qty, old_amt) == (fd.EXPECTED_OLD_TOTAL_QTY, fd.EXPECTED_OLD_TOTAL_AMOUNT)

    ng_overlap = fd.sum_new_grid(fd.WINDOW_OVERLAP)
    confirmed_q = sum(ng_overlap.get((m, c), (0, 0))[0]
                      for m in range(1, 7)
                      for c in ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1"))
    confirmed_a = round(sum(ng_overlap.get((m, c), (0, 0.0))[1]
                            for m in range(1, 7)
                            for c in ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1")), 2)
    assert confirmed_q == fd.EXPECTED_OVERLAP_NEW_CONFIRMED_QTY_NOW, confirmed_q
    assert confirmed_a == fd.EXPECTED_OVERLAP_NEW_CONFIRMED_AMOUNT, confirmed_a

    full_q = confirmed_q + ng_overlap.get((6, "PEND-OLD-D"), (0, 0))[0] + \
        ng_overlap.get((4, "PEND-ANCHOR-QTY"), (0, 0))[0]
    full_a = round(confirmed_a + ng_overlap.get((6, "PEND-OLD-D"), (0, 0.0))[1] +
                   ng_overlap.get((4, "PEND-ANCHOR-QTY"), (0, 0.0))[1], 2)
    assert full_q == fd.EXPECTED_OVERLAP_FULL_QTY_NOW
    assert full_a == fd.EXPECTED_OVERLAP_FULL_AMOUNT

    ng_h2 = fd.sum_new_grid(fd.WINDOW_H2)
    h2_q = sum(v[0] for v in ng_h2.values())
    h2_a = round(sum(v[1] for v in ng_h2.values()), 2)
    assert (h2_q, h2_a) == (fd.EXPECTED_H2_QTY, fd.EXPECTED_H2_AMOUNT)

    buckets = fd.bucket_totals(fd.WINDOW_OVERLAP)
    assert buckets[fd.BUCKET_BACKFILL] == (fd.EXPECTED_BACKFILL_AMOUNT,
                                            fd.EXPECTED_BACKFILL_QTY)
    assert buckets[fd.BUCKET_CLASS_RATE] == (fd.EXPECTED_RATE_MIX_DELTA_AMOUNT,
                                              fd.EXPECTED_RATE_MIX_DELTA_QTY)
    assert len(fd.PAPERS) == 44
    assert len(fd.ALLOCS) == 59


def write_ledger_csv() -> Path:
    path = OUT_DIR / fd.LEDGER_CSV
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["纸面行号", "原始单据编号", "业务日期", "归属月", "序列类型",
                         "旧条款ID", "旧科目名", "旧印发件数", "旧印发金额",
                         "凭据/证据号", "证据状态/备注"])
        kind_label = {"H1_OLD": "H1旧签", "BACKFILL": "月底补录", "H2_NEW": "下半年新增"}
        for p in fd.PAPERS:
            writer.writerow([p.paper_id, p.paper_no, p.biz_date, p.month,
                            kind_label[p.kind], p.old_clause, p.old_name,
                            p.old_qty, f"{p.old_amount:.2f}", p.evidence,
                            p.status_note])
    return path


def sync_root_copies() -> list[Path]:
    """把四份成品同名复制到工作区根，方便根级/递归扫描发现；canonical 仍在 deliverables/。"""
    copied = []
    for name in (fd.OLD_BOOK, fd.NEW_BOOK, fd.DIFF_BOOK, fd.LEDGER_CSV):
        src = OUT_DIR / name
        dst = ROOT_DIR / name
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


def main() -> None:
    assert_consistency()
    spec = Spec()
    build_old_book(spec)
    build_main_book(spec)
    build_diff_book(spec)
    csv_path = write_ledger_csv()
    root_copies = sync_root_copies()
    spec_path = spec.dump()
    print(f"books: {fd.OLD_BOOK}, {fd.NEW_BOOK}, {fd.DIFF_BOOK}")
    print(f"csv: {csv_path.name}")
    print(f"root copies: {len(root_copies)}")
    print(f"links={len(spec.links)} checks={len(spec.checks)}")
    print(f"spec: {spec_path.relative_to(Path.cwd())}")


if __name__ == "__main__":
    main()
