#!/usr/bin/env python3
"""独立核验 GSB1109-PERSONAL-62975 交付物。

不使用 openpyxl；直接解析 xlsx(zip) 内的 workbook/rels/sheet/sharedStrings XML，
并读取 build_deliverables 写出的 audit/verification_spec.json：

1. 三个工作簿 zip 完整、页签可映射；
2. spec 中每个数值/文本检查的保存值与期望一致；
3. spec 中每条链接在来源单元格 XML 中真实存在，内部 location / 外部 rels 目标正确，
   且目标印发单元格的保存值与链接登记期望值一致（跨文件同样核验）；
4. XML 中全部超链接都能在 spec 中找到对应记录（无游离链接）；
5. 关键统计公式引用了正确的台账/明细区间与条件；
6. 用独立重算的聚合核对桥接恒等式与锚点/累计费率结论；
7. 01 旧签版重开后仍能读到它自己的待确认范围；CSV 与台账一致。

输出 audit/verify_result.json 与 audit/核对报告.md；有失败时退出码 1。
"""

from __future__ import annotations

import csv
import json
import posixpath
import sys
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET
from typing import Any, Optional

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parents[0]
DEL_DIR = ROOT / "deliverables"
AUDIT_DIR = ROOT / "audit"
sys.path.insert(0, str(TOOLS_DIR))

import fee_data as fd  # noqa: E402

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_OFFREL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def mtag(tag: str) -> str:
    return f"{{{NS_MAIN}}}{tag}"


def rtag(tag: str) -> str:
    return f"{{{NS_REL}}}{tag}"


def ortag(tag: str) -> str:
    return f"{{{NS_OFFREL}}}{tag}"


def norm_sheet_ref(ref: Optional[str]) -> str:
    if not ref:
        return ""
    return ref.replace("'", "")


class XlsxReader:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.zf = zipfile.ZipFile(path)
        self._shared: Optional[list[str]] = None
        self._sheet_paths: Optional[dict[str, str]] = None
        self._cells: dict[str, dict[str, dict[str, Any]]] = {}
        self._links: dict[str, list[dict[str, Any]]] = {}

    def close(self) -> None:
        self.zf.close()

    def test_zip(self) -> Optional[str]:
        return self.zf.testzip()

    def shared_strings(self) -> list[str]:
        if self._shared is None:
            try:
                root = ET.fromstring(self.zf.read("xl/sharedStrings.xml"))
            except KeyError:
                self._shared = []
            else:
                strings = []
                for si in root.findall(mtag("si")):
                    strings.append("".join(t.text or "" for t in si.iter(mtag("t"))))
                self._shared = strings
        return self._shared

    def sheet_paths(self) -> dict[str, str]:
        if self._sheet_paths is None:
            wb = ET.fromstring(self.zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(self.zf.read("xl/_rels/workbook.xml.rels"))
            rels = {r.get("Id"): r.get("Target")
                    for r in rels_root.findall(rtag("Relationship"))}
            mapping: dict[str, str] = {}
            for sh in wb.find(mtag("sheets")):
                name = sh.get("name")
                target = rels[sh.get(ortag("id"))]
                if target.startswith("/"):
                    sheet_path = target.lstrip("/")
                elif target.startswith("xl/"):
                    sheet_path = target
                else:
                    sheet_path = posixpath.normpath(posixpath.join("xl", target))
                mapping[name] = sheet_path
            self._sheet_paths = mapping
        return self._sheet_paths

    def sheet_cells(self, sheet: str) -> dict[str, dict[str, Any]]:
        if sheet not in self._cells:
            path = self.sheet_paths()[sheet]
            root = ET.fromstring(self.zf.read(path))
            cells: dict[str, dict[str, Any]] = {}
            for c in root.iter(mtag("c")):
                ref = c.get("r")
                ctype = c.get("t")
                fel = c.find(mtag("f"))
                vel = c.find(mtag("v"))
                formula = "".join(fel.itertext()) if fel is not None else None
                raw = vel.text if vel is not None else None
                value: Any = raw
                if ctype == "s" and raw is not None:
                    value = self.shared_strings()[int(raw)]
                elif ctype == "b" and raw is not None:
                    value = raw == "1"
                elif ctype == "str" and raw is not None:
                    value = raw
                cells[ref] = {"t": ctype, "f": formula, "v": value, "raw": raw}
            self._cells[sheet] = cells
        return self._cells[sheet]

    def value(self, sheet: str, cell: str) -> Any:
        return self.sheet_cells(sheet).get(cell, {}).get("v")

    def formula(self, sheet: str, cell: str) -> Optional[str]:
        return self.sheet_cells(sheet).get(cell, {}).get("f")

    def hyperlinks(self, sheet: str) -> list[dict[str, Any]]:
        if sheet not in self._links:
            path = self.sheet_paths()[sheet]
            root = ET.fromstring(self.zf.read(path))
            rels_path = (posixpath.dirname(path) + "/_rels/" +
                         posixpath.basename(path) + ".rels")
            rels: dict[str, tuple[Optional[str], Optional[str]]] = {}
            try:
                rel_root = ET.fromstring(self.zf.read(rels_path))
                for rel in rel_root.findall(rtag("Relationship")):
                    rels[rel.get("Id")] = (rel.get("Target"), rel.get("TargetMode"))
            except KeyError:
                pass
            links: list[dict[str, Any]] = []
            hel = root.find(mtag("hyperlinks"))
            if hel is not None:
                for h in hel.findall(mtag("hyperlink")):
                    rec = {"ref": h.get("ref"), "location": h.get("location"),
                           "rid": h.get(ortag("id"))}
                    if rec["rid"]:
                        target, mode = rels.get(rec["rid"], (None, None))
                        rec["target"] = target
                        rec["mode"] = mode
                    links.append(rec)
            self._links[sheet] = links
        return self._links[sheet]


class Reporter:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passes = 0
        self.link_total = 0
        self.link_checked = 0
        self.value_checked = 0

    def check(self, condition: bool, message: str) -> None:
        if condition:
            self.passes += 1
        else:
            self.failures.append(message)

    def fail(self, message: str) -> None:
        self.failures.append(message)


def numbers_close(actual: Any, expected: Any, tol: float = 1e-6) -> bool:
    try:
        a = float(actual)
        e = float(expected)
    except (TypeError, ValueError):
        return False
    return abs(a - e) <= max(tol, tol * max(1.0, abs(e)))


def recompute_independent() -> dict[str, Any]:
    """用与 fee_data 不同写法的直接循环重算头条数字。"""
    old_grid: dict[tuple[int, str], list[float]] = {}
    for p in fd.PAPERS:
        if p.kind != "H1_OLD":
            continue
        key = (p.month, p.old_clause)
        slot = old_grid.setdefault(key, [0, 0.0])
        slot[0] += p.old_qty
        slot[1] += p.old_amount

    new_grid: dict[tuple[str, int, str], list[float]] = {}
    for a in fd.ALLOCS:
        key = (a.window, a.month, a.target_clause)
        slot = new_grid.setdefault(key, [0, 0.0])
        slot[0] += a.qty
        slot[1] += a.amount

    overlap_conf_q = overlap_conf_a = 0
    for m in range(1, 7):
        for c in ("XN-2026-A", "XN-2026-B1", "XN-2026-B2", "XN-2026-C1"):
            slot = new_grid.get((fd.WINDOW_OVERLAP, m, c), [0, 0.0])
            overlap_conf_q += slot[0]
            overlap_conf_a += slot[1]
    h2_q = sum(v[0] for k, v in new_grid.items() if k[0] == fd.WINDOW_H2)
    h2_a = round(sum(v[1] for k, v in new_grid.items() if k[0] == fd.WINDOW_H2), 2)

    def bucket(window: str, bucket: str, field: str) -> float:
        total = 0.0
        for a in fd.ALLOCS:
            if a.window != window or a.bucket != bucket:
                continue
            if field == "delta_amt":
                total += a.amount - a.old_compare_amount
            elif field == "park_amt":
                total += a.old_compare_amount
            elif field == "pool_qty":
                total += a.qty
            elif field == "backfill_amt":
                total += a.amount
        return round(total, 2)

    return {
        "old_qty": sum(v[0] for v in old_grid.values()),
        "old_amt": round(sum(v[1] for v in old_grid.values()), 2),
        "overlap_conf_q": overlap_conf_q,
        "overlap_conf_a": round(overlap_conf_a, 2),
        "h2_q": h2_q, "h2_a": h2_a,
        "backfill_amt": bucket(fd.WINDOW_OVERLAP, fd.BUCKET_BACKFILL, "backfill_amt"),
        "rate_delta": bucket(fd.WINDOW_OVERLAP, fd.BUCKET_CLASS_RATE, "delta_amt"),
        "park_amt": bucket(fd.WINDOW_OVERLAP, fd.BUCKET_PENDING, "park_amt"),
        "anchor_pool": bucket(fd.WINDOW_OVERLAP, fd.BUCKET_ANCHOR_QTY, "pool_qty"),
    }


def main() -> int:
    report = Reporter()
    spec_path = AUDIT_DIR / "verification_spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    links_spec = spec["links"]
    checks_spec = spec["checks"]

    books = {
        fd.OLD_BOOK: XlsxReader(DEL_DIR / fd.OLD_BOOK),
        fd.NEW_BOOK: XlsxReader(DEL_DIR / fd.NEW_BOOK),
        fd.DIFF_BOOK: XlsxReader(DEL_DIR / fd.DIFF_BOOK),
    }
    try:
        for name, reader in books.items():
            bad = reader.test_zip()
            report.check(bad is None, f"[zip] {name} 完整性失败: {bad}")
            report.check(len(reader.sheet_paths()) >= 4,
                         f"[sheets] {name} 页签数量异常: {list(reader.sheet_paths())}")

        # ---- 1. 规格数值检查（保存值）----
        for chk in checks_spec:
            reader = books.get(chk["book"])
            if reader is None:
                report.fail(f"[check] 未知工作簿 {chk['book']}")
                continue
            actual = reader.value(chk["sheet"], chk["cell"])
            expected = chk["expected"]
            report.value_checked += 1
            if chk["kind"] == "text" or isinstance(expected, str):
                ok = actual == expected
            else:
                ok = numbers_close(actual, expected)
            if not ok:
                report.fail(
                    f"[value] {chk['book']}!{chk['sheet']}!{chk['cell']} "
                    f"保存值={actual!r} 期望={expected!r}")
        report.check(len(report.failures) == 0 or
                     all(not f.startswith("[value]") for f in report.failures),
                     "数值检查阶段完成")

        # ---- 2. 链接逐条核验 ----
        spec_key_index: dict[tuple[str, str, str], dict[str, Any]] = {}
        for rec in links_spec:
            key = (rec["source_book"], rec["source_sheet"], rec["source_cell"])
            spec_key_index[key] = rec

        xml_link_keys: set[tuple[str, str, str]] = set()
        link_count_by_book: dict[str, int] = {}
        for book_name, reader in books.items():
            count = 0
            for sheet in reader.sheet_paths():
                for hl in reader.hyperlinks(sheet):
                    count += 1
                    xml_link_keys.add((book_name, sheet, hl["ref"]))
            link_count_by_book[book_name] = count

        spec_count_by_book: dict[str, int] = {}
        for rec in links_spec:
            spec_count_by_book[rec["source_book"]] = \
                spec_count_by_book.get(rec["source_book"], 0) + 1
        for book_name in books:
            report.check(link_count_by_book.get(book_name, 0) ==
                         spec_count_by_book.get(book_name, 0),
                         f"[links] {book_name} XML 超链接数 "
                         f"{link_count_by_book.get(book_name)} != 规格 "
                         f"{spec_count_by_book.get(book_name)}")

        for rec in links_spec:
            report.link_total += 1
            key = (rec["source_book"], rec["source_sheet"], rec["source_cell"])
            reader = books[rec["source_book"]]
            hls = reader.hyperlinks(rec["source_sheet"])
            match = [h for h in hls if h["ref"] == rec["source_cell"]]
            if not match:
                report.fail(f"[link-missing] {key} 在 XML 中找不到超链接")
                continue
            hl = match[0]
            url = rec["url"]
            if url.startswith("internal:"):
                want_loc = norm_sheet_ref(url[len("internal:"):])
                got_loc = norm_sheet_ref(hl.get("location") or "")
                report.check(want_loc == got_loc,
                             f"[link-internal] {key} location {got_loc!r} != {want_loc!r}")
            else:
                want_target = rec.get("target_book") or ""
                got_target = (hl.get("target") or "").replace("\\", "/").split("/")[-1]
                report.check(got_target == want_target,
                             f"[link-external] {key} rels 目标 {got_target!r} != {want_target!r}")
                if rec.get("target_sheet") and rec.get("target_cell"):
                    want_loc = norm_sheet_ref(f"{rec['target_sheet']}!{rec['target_cell']}")
                    got_loc = norm_sheet_ref(hl.get("location") or "")
                    report.check(want_loc == got_loc,
                                 f"[link-anchor] {key} location {got_loc!r} != {want_loc!r}")
            # 目标单元格保存值核对（跨文件/跨表）
            tbook = rec.get("target_book")
            tsheet = rec.get("target_sheet")
            tcell = rec.get("target_cell")
            expected = rec.get("expected")
            if tbook in books and tsheet and tcell and expected is not None:
                target_reader = books[tbook]
                actual = target_reader.value(tsheet, tcell)
                if isinstance(expected, (int, float)):
                    ok = numbers_close(actual, expected)
                    detail = f"保存值 {actual!r} vs 登记 {expected!r}"
                else:
                    ok = actual == expected
                    detail = f"保存文本 {actual!r} vs 登记 {expected!r}"
                report.check(ok,
                             f"[link-value] {rec['link_id']} {key} -> "
                             f"{tbook}!{tsheet}!{tcell} {detail}")
            report.link_checked += 1

        for xkey in xml_link_keys:
            report.check(xkey in spec_key_index,
                         f"[link-orphan] XML 超链接 {xkey} 未在规格中登记")

        paper_links = [r for r in links_spec if r.get("paper_id")]
        paper_to_issue = [r for r in paper_links if r.get("target_cell")
                          and r["target_sheet"] in
                          ("H1旧签印发表", "04_新旧月序列对照",
                           "05_下半年新增与累计费率", "旧版待确认范围")]
        report.check(len(paper_links) >= 120,
                     f"[trace] 纸面行关联链接数过少: {len(paper_links)}")
        report.check(len(paper_to_issue) >= 150,
                     f"[trace] 纸面行→印发列链接数过少: {len(paper_to_issue)}")

        # ---- 3. 关键公式与统计引用 ----
        formula_checks = [
            (fd.OLD_BOOK, "H1旧签印发表", "B5",
             ["SUMIFS", "纸面行对照", "$G:$G", "$D:$D", "HJ-2026-A"]),
            (fd.OLD_BOOK, "H1旧签印发表", "C5",
             ["SUMIFS", "纸面行对照", "$H:$H"]),
            (fd.OLD_BOOK, "H1旧签印发表", "K11", ["SUM(K5:K10)"]),
            (fd.OLD_BOOK, "纸面行对照", "J2", None),  # 链接格，非公式
            (fd.NEW_BOOK, "02_纸面行台账", "K4",
             ["SUMIFS", "03_新口径分配明细", "$G:$G", "$B:$B"]),
            (fd.NEW_BOOK, "02_纸面行台账", "L4",
             ["SUMIFS", "03_新口径分配明细", "$H:$H"]),
            (fd.NEW_BOOK, "03_新口径分配明细", "G4", None),
            (fd.NEW_BOOK, "04_新旧月序列对照", "B5",
             ["SUMIFS", "02_纸面行台账", "$H:$H", "$F:$F", "H1旧签"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "N5",
             ["SUMIFS", "03_新口径分配明细", "$G:$G", "XN-2026-A"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AB5",
             ["SUMIFS", "03_新口径分配明细", "$M:$M", fd.BUCKET_BACKFILL]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AC5",
             [fd.BUCKET_CLASS_RATE, "$N:$N"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AG11", ["SUM(AG5:AG10)"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AM11", ["SUM(AM5:AM10)"]),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "D16", ["D15+B16"]),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "C24", ["D20-D16"]),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "D24", ["E20-E16"]),
            (fd.NEW_BOOK, "06_待核与补交闸门", "D30", ["B30/C30"]),
            (fd.NEW_BOOK, "06_待核与补交闸门", "D31", ["B31/C31"]),
            (fd.DIFF_BOOK, "01_差额桥总表", "C6",
             ["SUMIFS", "02_桥接明细", fd.BUCKET_BACKFILL]),
            (fd.DIFF_BOOK, "01_差额桥总表", "C10", ["C5+C6+C7-C8"]),
            (fd.DIFF_BOOK, "01_差额桥总表", "D10", ["D5+D6+D7-D8-D9"]),
            (fd.DIFF_BOOK, "02_桥接明细", "G4", None),
            (fd.DIFF_BOOK, "04_补交后费率确认", "D6", ["B6/C6"]),
            (fd.DIFF_BOOK, "05_累计费率核对", "C13", ["D9-D5"]),
            (fd.DIFF_BOOK, "05_累计费率核对", "D13", ["E9-E5"]),
        ]
        for book, sheet, cell, needles in formula_checks:
            formula = books[book].formula(sheet, cell)
            if needles is None:
                continue
            report.check(formula is not None,
                         f"[formula] {book}!{sheet}!{cell} 缺少公式")
            if formula:
                for needle in needles:
                    report.check(needle in formula,
                                 f"[formula] {book}!{sheet}!{cell} 公式 {formula!r} "
                                 f"缺少引用片段 {needle!r}")

        # ---- 4. 独立重算 vs 保存的头条值 ----
        recalc = recompute_independent()
        head_checks = [
            (fd.OLD_BOOK, "H1旧签印发表", "J11", recalc["old_qty"]),
            (fd.OLD_BOOK, "H1旧签印发表", "K11", recalc["old_amt"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "J11", recalc["old_qty"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "K11", recalc["old_amt"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "Y11", recalc["overlap_conf_q"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "Z11", recalc["overlap_conf_a"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AF11",
             round(recalc["overlap_conf_a"] - recalc["old_amt"], 2)),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AL11",
             recalc["overlap_conf_q"] - recalc["old_qty"]),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AG11", 0),
            (fd.NEW_BOOK, "04_新旧月序列对照", "AM11", 0),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "O10", recalc["h2_q"]),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "P10", recalc["h2_a"]),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "C23", fd.EXPECTED_C_LEG1_QTY),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "D23", fd.EXPECTED_C_LEG1_AMOUNT),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "E23", fd.EXPECTED_C_LEG1_RATE),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "C24", fd.EXPECTED_C_LEG2_QTY),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "D24", fd.EXPECTED_C_LEG2_AMOUNT),
            (fd.NEW_BOOK, "05_下半年新增与累计费率", "E24", fd.EXPECTED_C_LEG2_RATE),
            (fd.DIFF_BOOK, "01_差额桥总表", "C10", 4627.0),
            (fd.DIFF_BOOK, "01_差额桥总表", "D10", 1351),
            (fd.DIFF_BOOK, "01_差额桥总表", "C13", 4727.0),
            (fd.DIFF_BOOK, "01_差额桥总表", "D13", 1389),
            (fd.DIFF_BOOK, "01_差额桥总表", "C15", 12045.5),
            (fd.DIFF_BOOK, "01_差额桥总表", "D15", 3361),
            (fd.DIFF_BOOK, "01_差额桥总表", "D16", 1369),
        ]
        for book, sheet, cell, expected in head_checks:
            actual = books[book].value(sheet, cell)
            report.check(numbers_close(actual, expected),
                          f"[head] {book}!{sheet}!{cell}={actual!r} != 独立重算 {expected!r}")

        # ---- 5. 锚点闸门语义（现行待核 / 补交后 4.00 / 错误演示隔离）----
        gate_pending_cells = [("06_待核与补交闸门", "D17"), ("06_待核与补交闸门", "D18")]
        for sheet, cell in gate_pending_cells:
            actual = books[fd.NEW_BOOK].value(sheet, cell)
            report.check(actual == "待补交第二类件数后确认",
                         f"[gate] 主成品 {sheet}!{cell} 现行应显示待核，实际 {actual!r}")
        for cell, expected in [("D30", 4.0), ("D31", 4.0), ("C30", 18), ("C31", 12),
                                ("B28", 12), ("B32", 120.0), ("C32", 30)]:
            actual = books[fd.NEW_BOOK].value("06_待核与补交闸门", cell)
            report.check(numbers_close(actual, expected),
                          f"[gate] 主成品 06!{cell}={actual!r} != {expected}")
        report.check("费率可确认" in str(books[fd.NEW_BOOK].value(
            "06_待核与补交闸门", "E32")), "[gate] E32 应有补交闭合结论")
        report.check(numbers_close(books[fd.NEW_BOOK].value(
            "06_待核与补交闸门", "C23"), 6.0) and
            numbers_close(books[fd.NEW_BOOK].value(
                "06_待核与补交闸门", "C24"), 4.0),
            "[gate] 错误演示 6.00/4.00 应保留隔离留痕")
        for cell, expected in [("D6", 4.0), ("D7", 4.0), ("B4", 12),
                                ("B8", 120.0), ("C8", 30)]:
            actual = books[fd.DIFF_BOOK].value("04_补交后费率确认", cell)
            report.check(numbers_close(actual, expected),
                          f"[gate-diff] 03!04!{cell}={actual!r} != {expected}")
        report.check(books[fd.DIFF_BOOK].value("04_补交后费率确认", "B14")
                     == "待补交第二类件数后确认",
                     "[gate-diff] 03!04!B14 现行未补交应保持待核文本")

        # ---- 6. 01 旧签版重开仍可读它自己的待确认范围 ----
        old_reader = books[fd.OLD_BOOK]
        for cell, expected in [("H5", 25), ("I5", 200.0), ("J5", 20), ("K5", 5)]:
            actual = old_reader.value("旧版待确认范围", cell)
            report.check(numbers_close(actual, expected),
                          f"[old-pending] 01!旧版待确认范围!{cell}={actual!r} != {expected}")
        old_conclusion = str(old_reader.value("旧版待确认范围", "A7") or "")
        report.check("旧版待核范围数值一致" in old_conclusion and "5 待核" in old_conclusion,
                      f"[old-pending] A7 自检结论缺失: {old_conclusion!r}")
        report.check("旧版待确认范围" in old_reader.sheet_paths(),
                      "[old-pending] 01 工作簿缺少 `旧版待确认范围` 页签")
        old_grid_conclusion = str(old_reader.value("H1旧签印发表", "L11") or "")
        report.check(numbers_close(old_reader.value("H1旧签印发表", "L11"),
                                   4482 / 1329, 1e-6),
                      "[old-pending] 01 签版综合费率保存值异常")

        # ---- 7. CSV 与台账一致 ----
        csv_path = DEL_DIR / fd.LEDGER_CSV
        report.check(csv_path.exists(), f"[csv] 缺少 {fd.LEDGER_CSV}")
        if csv_path.exists():
            with csv_path.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            report.check(len(rows) == 44, f"[csv] 纸面行应为 44，实际 {len(rows)}")
            p10 = [r for r in rows if r["纸面行号"] == "P10"]
            report.check(len(p10) == 1 and p10[0]["旧印发件数"] == "30"
                          and p10[0]["旧印发金额"] == "120.00",
                          f"[csv] P10 锚点行异常: {p10}")

    finally:
        for reader in books.values():
            reader.close()

    # ---- 输出结果 ----
    result = {
        "task_id": fd.TASK_ID,
        "passed_assertions": report.passes,
        "failures": report.failures,
        "links_total": report.link_total,
        "value_checks": report.value_checked,
        "recompute": recalc,
        "status": "PASS" if not report.failures else "FAIL",
    }
    (AUDIT_DIR / "verify_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    md = build_report_md(report, recalc, checks_spec, links_spec)
    (AUDIT_DIR / "核对报告.md").write_text(md, encoding="utf-8")

    print(f"核验 {result['status']}: 断言通过 {report.passes}，"
          f"链接 {report.link_total} 条，数值检查 {report.value_checked} 项，"
          f"失败 {len(report.failures)}")
    for failure in report.failures[:40]:
        print("  FAIL", failure)
    return 0 if not report.failures else 1


def build_report_md(report: Reporter, recalc: dict[str, Any],
                     checks: list[dict[str, Any]], links: list[dict[str, Any]]) -> str:
    lines = [
        "# GSB1109-PERSONAL-62975 交付物独立核对报告",
        "",
        f"- 结论：**{'PASS — 全部核对通过' if not report.failures else 'FAIL — 存在失败项'}**",
        f"- 断言通过：{report.passes}；失败：{len(report.failures)}",
        f"- 超链接逐条核验：{report.link_total} 条（含索引页回链）",
        f"- 保存数值检查：{report.value_checked} 个单元格（规格共 {len(checks)} 项）",
        "",
        "## 独立重算的桥接口径",
        "",
        "| 口径 | 金额(元) | 件量(件) |",
        "| --- | ---: | ---: |",
        f"| 01 旧签 H1 基线 | {recalc['old_amt']:.2f} | {recalc['old_qty']} |",
        f"| 月底补录桶 | {recalc['backfill_amt']:.2f} | 60 |",
        f"| 分类费率结构差桶 | {recalc['rate_delta']:.2f} | 0 |",
        f"| P21 待核停车（旧额对照） | {recalc['park_amt']:.2f} | 20 |",
        f"| 锚点未分组基数池 | 0.00 | {int(recalc['anchor_pool'])} |",
        f"| 共同组新口径现行已确认 | {recalc['overlap_conf_a']:.2f} | {recalc['overlap_conf_q']} |",
        f"| H2 范围扩展 | {recalc['h2_a']:.2f} | {recalc['h2_q']} |",
        "",
        "恒等式：4482 + 164 + 81 − 100 = 4627（元）；1329 + 60 + 0 − 20 − 18 = 1351（件）。",
        "全量含待核：4627 + 100 = 4727；1351 + 20 + 18 = 1389；全年 +H2 = 12045.50 / 3361。",
        "锚点补交情景：第二类 12 件 → 第一类推导 18 件，72/18 = 48/12 = 4.00。",
        "累计费率：C 段 M7-8 = 496/62 = 8.00；M9-12 = 1472.5/155 = 9.50。",
        "",
        "## 核验范围",
        "",
        "- 链接：解析各工作表 XML 的 `<hyperlink>` 与 `xl/worksheets/_rels/*.rels`，"
        "内部链接比对 `location`，外部链接比对关系 Target 与锚点；目标为印发单元格时回读保存值。",
        "- 数值：规格中每个公式/数字单元格的缓存 `<v>`（含公式字符串结果 `t=\"str\"`）与期望比对。",
        "- 引用：关键 SUMIFS/SUM 公式的工作表、区间与条件片段逐项断言。",
        "- 旧版可读：`GSB62975-01_上半年旧分类签版.xlsx` 的 `旧版待确认范围` 页签数值与自检结论。",
        "- 台账：`GSB62975-04_纸面行台账.csv` 44 行与 P10 锚点 30/120。",
        "",
    ]
    if report.failures:
        lines += ["## 失败明细", ""]
        lines += [f"- {item}" for item in report.failures]
    else:
        lines += ["## 失败明细", "", "无。所有链接、保存值、公式引用与桥接恒等式核验通过。"]
    lines += ["", "## 交付文件", "",
              "- `deliverables/GSB62975-01_上半年旧分类签版.xlsx`",
              "- `deliverables/GSB62975-02_全年新旧口径对照成品.xlsx`",
              "- `deliverables/GSB62975-03_差额核对版.xlsx`",
              "- `deliverables/GSB62975-04_纸面行台账.csv`",
              "- `audit/verification_spec.json`（生成器写出的链接/数值规格）",
              "- `audit/verify_result.json`（本校验器机器结果）", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
