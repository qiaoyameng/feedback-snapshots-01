"""从真实 XLSX 读回并独立复算校验（不依赖 Excel，也不信文件里的小计）。

覆盖：两页大纲折叠属性、各层合计按行序独立复算、无数据留空与抵零显 0、
同名科目各归登记键、调拨两侧保留与父级抵销、单边显账、审批批号配对、
原编号/明细链接可追溯、旧版新版差异、下游当期数读取。
"""

import os
import sys

from ledger_data import (
    CURRENT_PERIOD,
    DEPTS,
    PERIODS,
    STATUS_ELIMINATED,
    STATUS_PENDING,
    entries_for,
    sheet1_leaf,
)
from read_current_period import read_current_period
from xlsx_reader import load_workbook, split_ref

DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist")
SHEET1 = "收支汇总"
SHEET2 = "跨部门调拨"
VERSIONS = {"v1": "项目账_旧版.xlsx", "v2": "项目账_新版.xlsx"}
TOTAL_COL = 4 + len(PERIODS)

# 父级（跨部门）期望：已抵销额 / 待对账净额 / 待对账笔数。
EXPECT_PARENT = {
    "v1": {"P1": (60, -50, 2), "P2": (0, 0, 2)},
    "v2": {"P1": (140, 30, 1), "P2": (0, 0, 2)},
}

failures = []


def check(condition, message):
    tag = "PASS" if condition else "FAIL"
    print(f"  [{tag}] {message}")
    if not condition:
        failures.append(message)


def _children(rows, parent_index, parent_level):
    """parent 行之后、直到下一个 level <= parent_level 的行。"""
    result = []
    for row in rows:
        if row.index <= parent_index:
            continue
        if row.level <= parent_level:
            break
        result.append(row)
    return result


def _link_at(sheet, row_index):
    for link in sheet.hyperlinks:
        if link["ref"] and split_ref(link["ref"])[1] - 1 == row_index:
            return link["location"]
    return None


def _target_row(location):
    ref = location.split("!")[-1].replace("$", "")
    return split_ref(ref)[1] - 1


def verify_sheet1(version, sheet, entries):
    print(f"  -- {SHEET1} --")
    rows = [r for r in sheet.sorted_rows() if r.index > 0]
    leaf_rows = [r for r in rows if r.level == 2]
    project_rows = [r for r in rows if r.level == 1]
    dept_rows = [r for r in rows if r.level == 0]

    check(all(r.hidden for r in leaf_rows), "科目明细行默认折叠隐藏")
    check(
        all(r.collapsed and not r.hidden for r in project_rows),
        "项目行带折叠标记且默认可见",
    )
    check(all(not r.hidden for r in dept_rows), "部门行默认可见")

    # 叶子值与台账源一致：无分录期间留空，抵成零写 0。
    leaf_expect = sheet1_leaf(entries)
    file_leaf = {}
    for r in leaf_rows:
        key = (r.get(0), r.get(1), r.get(2))
        file_leaf[key] = {PERIODS[i]: r.get(4 + i) for i in range(len(PERIODS))}
    check(set(file_leaf) == set(leaf_expect), "科目叶子行集合与台账一致")
    for key, periods in leaf_expect.items():
        got = file_leaf.get(key, {})
        for period in PERIODS:
            expected = periods.get(period)
            actual = got.get(period)
            check(
                actual == expected,
                f"叶子 {key} {period}: 期望 {expected!r} 实读 {actual!r}",
            )

    # 甲/P1/6601：历史月份无数据留空，当期正负抵成零显示数值 0。
    row_6601 = next(
        r for r in leaf_rows if (r.get(0), r.get(1), r.get(2)) == ("甲", "P1", "6601")
    )
    check(
        all(row_6601.get(4 + i) is None for i in range(3)),
        "6601 历史无科目月份留空（无数据）",
    )
    check(
        row_6601.get(4 + 3) == 0,
        "6601 当期正负抵成零显示数值 0",
    )

    # 同名科目各归登记键。
    same_name = [r for r in leaf_rows if r.get(3) == "办公费"]
    check(
        len(same_name) == 2
        and {r.get(2) for r in same_name} == {"6601", "L6601"}
        and len({r.index for r in same_name}) == 2,
        "同名科目（办公费）按登记键 6601/L6601 各占一行，不并父级号",
    )

    # 各层合计按文件行序独立复算，与保存的缓存值对比。
    for project_row in project_rows:
        leaves = [r for r in _children(rows, project_row.index, 1) if r.level == 2]
        for col in list(range(4, TOTAL_COL)) + [TOTAL_COL]:
            recomputed = sum(r.get(col, 0) or 0 for r in leaves)
            check(
                project_row.get(col) == recomputed,
                f"项目小计 行{project_row.index + 1} 列{col}: "
                f"保存 {project_row.get(col)} 复算 {recomputed}",
            )
    for dept_row in dept_rows:
        projects = [r for r in _children(rows, dept_row.index, 0) if r.level == 1]
        for col in list(range(4, TOTAL_COL)) + [TOTAL_COL]:
            recomputed = sum(r.get(col, 0) or 0 for r in projects)
            check(
                dept_row.get(col) == recomputed,
                f"部门合计 行{dept_row.index + 1} 列{col}: "
                f"保存 {dept_row.get(col)} 复算 {recomputed}",
            )


def verify_sheet2(version, sheet, entries):
    print(f"  -- {SHEET2} --")
    rows = [r for r in sheet.sorted_rows() if r.index > 0]
    parent_rows = [r for r in rows if r.level == 0]
    subtotal_rows = [r for r in rows if r.level == 1]
    detail_rows = [r for r in rows if r.level == 2]

    check(all(r.hidden for r in detail_rows), "调拨明细行默认折叠隐藏")
    check(
        all(r.collapsed and not r.hidden for r in subtotal_rows),
        "部门行带折叠标记且默认可见",
    )

    # 明细与台账源一致（原编号、审批批号可追）。
    source = sorted(
        (e["entry_no"], e["period"], e["dept"], e["project"], e["amount"],
         e["batch"], e["transfer_id"])
        for e in entries
        if e["transfer_id"]
    )
    from_file = sorted(
        (r.get(2), r.get(3), r.get(1), r.get(0), r.get(5), r.get(6), r.get(7))
        for r in detail_rows
    )
    check(from_file == source, "调拨明细（原编号/期间/部门/金额/批号/配对组）与台账一致")

    # 状态独立复算：同配对组且同批、跨部门、合计为零 -> 已抵销，否则待对账。
    groups = {}
    for r in detail_rows:
        groups.setdefault((r.get(7), r.get(6)), []).append(r)
    expected_status = {}
    for key, members in groups.items():
        depts = {m.get(1) for m in members}
        total = sum(m.get(5) for m in members)
        status = (
            STATUS_ELIMINATED
            if len(members) >= 2 and len(depts) >= 2 and total == 0
            else STATUS_PENDING
        )
        for m in members:
            expected_status[m.index] = status
    check(
        all(r.get(8) == expected_status[r.index] for r in detail_rows),
        "各分录抵销/待对账状态复算一致",
    )

    # 部门小计：每个参与部门各保一侧，不在部门层抵销。
    for sub in subtotal_rows:
        details = [r for r in _children(rows, sub.index, 1) if r.level == 2]
        recomputed = sum(r.get(5) for r in details)
        check(
            sub.get(5) == recomputed,
            f"部门小计 行{sub.index + 1}: 保存 {sub.get(5)} 复算 {recomputed}",
        )

    # 跨部门父级：确认配平方抵销，单边显账进待对账。
    for parent in parent_rows:
        project = str(parent.get(0)).split()[0]
        details = [r for r in _children(rows, parent.index, 0) if r.level == 2]
        eliminated = -sum(
            r.get(5)
            for r in details
            if expected_status[r.index] == STATUS_ELIMINATED and r.get(5) < 0
        )
        pending_net = sum(
            r.get(5) for r in details if expected_status[r.index] == STATUS_PENDING
        )
        pending_count = sum(
            1 for r in details if expected_status[r.index] == STATUS_PENDING
        )
        check(
            (parent.get(10), parent.get(11), parent.get(12))
            == (eliminated, pending_net, pending_count),
            f"{project} 父级抵销/待对账复算一致",
        )
        expect = EXPECT_PARENT[version][project]
        check(
            (parent.get(10), parent.get(11), parent.get(12)) == expect,
            f"{project} 父级期望值 {expect}",
        )
        # 父级明细链接指向本项目首条明细。
        link = _link_at(sheet, parent.index)
        check(
            link is not None and _target_row(link) == min(r.index for r in details),
            f"{project} 父级明细链接指向首条明细行",
        )

    # 只展开甲：60 外流证据仍在甲侧明细。
    jia = [r for r in detail_rows if r.get(1) == "甲"]
    check(
        any(r.get(5) == -60 and r.get(7) == "T1" for r in jia),
        "仅看甲部门时 T1 的 -60 外流证据保留",
    )

    # 同额 45 属不同审批批号，不得互配，双双待对账。
    pair45 = [r for r in detail_rows if abs(r.get(5)) == 45]
    check(
        len(pair45) == 2
        and len({r.get(6) for r in pair45}) == 2
        and all(r.get(8) == STATUS_PENDING for r in pair45),
        "同额调拨分属不同审批批号，不抵销，均待对账",
    )

    # 成对分录的对手方明细链接可追原编号。
    for r in detail_rows:
        if r.get(8) != STATUS_ELIMINATED:
            continue
        link = _link_at(sheet, r.index)
        ok = False
        if link is not None:
            target = sheet.rows.get(_target_row(link))
            ok = (
                target is not None
                and target.get(7) == r.get(7)
                and target.get(1) != r.get(1)
            )
        check(ok, f"分录 {r.get(2)} 对手方链接可追（配对组 {r.get(7)}）")

    # 版本差异：跨月迟到对手。
    entry_nos = {r.get(2) for r in detail_rows}
    t5 = [r for r in detail_rows if r.get(7) == "T5"]
    if version == "v1":
        check("E1108" not in entry_nos, "旧版：迟到对手 E1108 尚未入账")
        check(
            all(r.get(8) == STATUS_PENDING for r in t5),
            "旧版：T5 单边在范围内，显账待对账",
        )
    else:
        check("E1108" in entry_nos, "新版：迟到对手 E1108 已入账")
        check(
            all(r.get(8) == STATUS_ELIMINATED for r in t5),
            "新版：T5 跨月签对完成，双侧已抵销",
        )


def verify(version):
    path = os.path.join(DIST, VERSIONS[version])
    print(f"校验 {path}")
    entries = entries_for(version)
    sheets = load_workbook(path)
    verify_sheet1(version, sheets[SHEET1], entries)
    verify_sheet2(version, sheets[SHEET2], entries)

    # 下游不启动 Excel 读当期数，与台账源一致。
    expected_current = {
        key: values[CURRENT_PERIOD]
        for key, values in sheet1_leaf(entries).items()
        if CURRENT_PERIOD in values
    }
    check(
        read_current_period(path) == expected_current,
        "下游从保存成品读入的当期数与台账一致",
    )


def main():
    for version in ("v1", "v2"):
        verify(version)
    if failures:
        print(f"\n共 {len(failures)} 项失败")
        sys.exit(1)
    print("\n全部校验通过")


if __name__ == "__main__":
    main()
