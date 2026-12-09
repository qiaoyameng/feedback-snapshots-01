"""项目账台账数据与配平规则（单一事实来源）。

版本说明：
- v1 旧版：跨月调拨 T5 的对方（乙侧 80）迟到未入账，30 内部贷方无对手。
- v2 新版：迟到的乙侧 80 完成签对入账，T5 成对抵销。
"""

PERIODS = ["2026-09", "2026-10", "2026-11", "2026-12"]
CURRENT_PERIOD = PERIODS[-1]

SUBJECTS = {
    "6001": "主营业务收入",
    "6601": "办公费",      # 已迁移登记键
    "L6601": "办公费",     # 未迁移旧键，同名不同键
    "6602": "差旅费",
    "7999": "内部调拨",
}

PROJECTS = {"P1": "项目一", "P2": "项目二"}
DEPTS = ["甲", "乙"]

STATUS_ELIMINATED = "已抵销"
STATUS_PENDING = "待对账"


def _e(period, dept, project, subject, amount, batch, entry_no, transfer_id=None):
    return {
        "period": period,
        "dept": dept,
        "project": project,
        "subject_key": subject,
        "amount": amount,
        "batch": batch,
        "entry_no": entry_no,
        "transfer_id": transfer_id,
    }


def entries_for(version):
    """version: 'v1' 旧版 / 'v2' 新版。"""
    entries = [
        _e("2026-09", "甲", "P1", "6602", -50, "AP00", "E0901"),
        _e("2026-11", "甲", "P2", "6001", 200, "AP00", "E1101"),
        # T5：甲侧 80 在 2026-11 已出，乙侧跨月迟到（v2 才入账签对）。
        _e("2026-11", "甲", "P1", "7999", -80, "AP05", "E1107", "T5"),
        # T1：60 从甲转给乙，同批 AP01 成对。
        _e("2026-12", "甲", "P1", "7999", -60, "AP01", "E1201", "T1"),
        _e("2026-12", "乙", "P1", "7999", 60, "AP01", "E1202", "T1"),
        _e("2026-12", "甲", "P1", "6602", -20, "AP00", "E1203"),
        # T2：乙一笔 30 内部贷方，找不到对应借方。
        _e("2026-12", "乙", "P1", "7999", 30, "AP02", "E1204", "T2"),
        # T3/T4：同额 45 但审批批号不同，不得互配。
        _e("2026-12", "甲", "P2", "7999", -45, "AP03", "E1205", "T3"),
        _e("2026-12", "乙", "P2", "7999", 45, "AP04", "E1206", "T4"),
        # 办公费（已迁移键）当期正负抵成零。
        _e("2026-12", "甲", "P1", "6601", 100, "AP00", "E1209"),
        _e("2026-12", "甲", "P1", "6601", -100, "AP00", "E1210"),
        # 同名旧键科目，归各自登记键。
        _e("2026-12", "甲", "P1", "L6601", -15, "AP00", "E1211"),
        _e("2026-12", "乙", "P1", "6001", 500, "AP00", "E1212"),
    ]
    if version == "v2":
        # 跨月迟到的对手后来完成签对。
        entries.append(_e("2026-11", "乙", "P1", "7999", 80, "AP05", "E1108", "T5"))
    return entries


def confirmed_groups(entries):
    """确认配平：同配对组且同审批批号、跨部门、双侧合计为零。"""
    groups = {}
    for e in entries:
        if e["transfer_id"]:
            groups.setdefault((e["transfer_id"], e["batch"]), []).append(e)
    confirmed = set()
    for key, members in groups.items():
        depts = {m["dept"] for m in members}
        total = sum(m["amount"] for m in members)
        if len(members) >= 2 and len(depts) >= 2 and total == 0:
            confirmed.add(key)
    return confirmed


def entry_status(entry, confirmed):
    if not entry["transfer_id"]:
        return ""
    key = (entry["transfer_id"], entry["batch"])
    return STATUS_ELIMINATED if key in confirmed else STATUS_PENDING


def counterpart_dept(entry, entries):
    """同配对组内对方部门；无对手（单边）时为空。"""
    if not entry["transfer_id"]:
        return ""
    for other in entries:
        if (
            other is not entry
            and other["transfer_id"] == entry["transfer_id"]
            and other["batch"] == entry["batch"]
            and other["dept"] != entry["dept"]
        ):
            return other["dept"]
    return ""


def direction(amount):
    return "贷方" if amount > 0 else "借方"


def sheet1_leaf(entries):
    """收支页叶子：(部门, 项目, 科目键) -> {期间: 合计}。无分录期间不出现在字典里。"""
    leaf = {}
    for e in entries:
        key = (e["dept"], e["project"], e["subject_key"])
        bucket = leaf.setdefault(key, {})
        bucket[e["period"]] = bucket.get(e["period"], 0) + e["amount"]
    return leaf
