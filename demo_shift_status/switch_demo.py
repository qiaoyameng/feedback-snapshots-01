# -*- coding: utf-8 -*-
"""
班组状态码口径切换：真实库验证 + 迁移兼容方案演示。

场景设定
- 旧版 v1 口径: n=未复盘, r=已复盘, s=已停
- 新版 v2 口径(2026-12-01 起启用): n=无异常, r=已复盘;  s 已明确停用
- 历史来件按报送时已确认的版本认码; 规则启用后收到的无版次 n 一律待核
"""
import json
import os
import shutil
import sqlite3
import datetime as dt

from peewee import (
    Model, SqliteDatabase, CharField, DateField, DateTimeField,
    IntegerField, BooleanField, TextField, fn,
)

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "shift_status.db")
TRAP_PATH = os.path.join(HERE, "shift_status_recode_trap.db")
for p in (DB_PATH, TRAP_PATH):
    if os.path.exists(p):
        os.remove(p)

db = SqliteDatabase(DB_PATH)

SWITCH_DATE = dt.date(2026, 12, 1)          # 新口径启用日
V1_CODES = {"n": "未复盘", "r": "已复盘", "s": "已停"}
V2_CODES = {"n": "无异常", "r": "已复盘"}    # v2 中 s 已停用
RETIRED_IN_V2 = {"s"}


def banner(title):
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


# ---------------------------------------------------------------------------
# 第一部分: 旧接口的 choices 到底拦不拦写入 —— 三个原生入口逐条验证
# ---------------------------------------------------------------------------
class LegacyStatus(Model):
    team = CharField()
    work_date = DateField()
    status = CharField(choices=[("n", "未复盘"), ("r", "已复盘"), ("s", "已停")])

    class Meta:
        database = db
        table_name = "legacy_status"


db.create_tables([LegacyStatus])

banner("第一部分: 旧接口 Peewee choices 对三种写入入口的实际约束")
print("模型元数据里的 choices:", LegacyStatus._meta.fields["status"].choices)
ddl = db.execute_sql(
    "SELECT sql FROM sqlite_master WHERE name='legacy_status'").fetchone()[0]
print("实际建表 DDL:\n ", ddl)
print("-> DDL 中没有任何 CHECK, choices 只是 Python 侧元数据\n")

probe_date = dt.date(2026, 11, 20)

# 入口 1: 单行 create()
try:
    LegacyStatus.create(team="甲班", work_date=probe_date, status="GARBAGE")
    print("[单行 create]   写入 'GARBAGE'  -> 接受 (choices 未拦截)")
except Exception as exc:
    print("[单行 create]   写入 'GARBAGE'  -> 拒绝:", exc)

# 入口 2: bulk_create()
try:
    LegacyStatus.bulk_create([
        LegacyStatus(team="乙班", work_date=probe_date, status="RETIRED"),
        LegacyStatus(team="乙班", work_date=probe_date, status="n"),
    ])
    print("[bulk_create]   写入 'RETIRED'  -> 接受 (choices 未拦截)")
except Exception as exc:
    print("[bulk_create]   写入 'RETIRED'  -> 拒绝:", exc)

# 入口 3: 原生 SQL
try:
    db.execute_sql(
        "INSERT INTO legacy_status (team, work_date, status) VALUES (?, ?, ?)",
        ("丙班", str(probe_date), "???"))
    print("[原生 SQL]      写入 '???'      -> 接受 (choices 未拦截)")
except Exception as exc:
    print("[原生 SQL]      写入 '???'      -> 拒绝:", exc)

rows = [(r.team, r.status) for r in LegacyStatus.select().order_by(LegacyStatus.id)]
print("\nlegacy_status 实际落库:", rows)
print("结论: choices 对单行、bulk_create、原生 SQL 三个入口均无任何约束,")
print("      口径判定必须放在应用层准入函数 + 报表口径键上, 不能依赖 choices。")


# ---------------------------------------------------------------------------
# 第二部分: 迁移兼容方案 —— 准入层 + 证据表 + 按 (期间, 版本, 码) 的月报
# ---------------------------------------------------------------------------
class Intake(Model):
    """来件登记表: 原码原样保留, 只追加版本与准入结论, 不改写历史码。"""
    team = CharField()
    work_date = DateField()
    code = CharField()                       # 报送原码, 永不改写
    version = CharField(null=True)           # 报送时确认的版本 v1/v2/NULL
    received_at = DateTimeField(default=dt.datetime.now)
    decision = CharField(default="pending")  # accepted / pending / rejected
    period = CharField()                     # 归属期 YYYY-MM, 按 work_date
    note = TextField(default="")

    class Meta:
        database = db
        table_name = "intake"


class RejectLog(Model):
    """拒收证据: 拒收行不进有效月报, 但证据必须留痕。"""
    payload = TextField()                    # 原始来件 JSON
    reason = TextField()
    received_at = DateTimeField(default=dt.datetime.now)

    class Meta:
        database = db
        table_name = "reject_log"


class MonthlyReport(Model):
    """月报: 以 (period, version, code) 为键 —— 两个同名 n 互不覆盖。"""
    period = CharField()
    version = CharField()
    code = CharField()
    meaning = CharField()
    cnt = IntegerField()
    sealed = BooleanField(default=False)

    class Meta:
        database = db
        table_name = "monthly_report"
        indexes = ((("period", "version", "code"), True),)


db.create_tables([Intake, RejectLog, MonthlyReport])


def period_of(work_date):
    return work_date.strftime("%Y-%m")


def admit(team, work_date, code, version, received_at, note=""):
    """准入规则(切换方案核心):

    - 报送时已确认版本的, 按该版本口径认码(历史来件不受切换影响);
    - 启用后收到的无版次来件 -> 待核, 不凭当前 choices 自动定类;
    - 新版中已明确停用的码 -> 拒收, 留证据, 不进有效月报;
    - 归属期永远按 work_date, 迟报件回到它应属的那一期。
    """
    row = Intake(team=team, work_date=work_date, code=code, version=version,
                 received_at=received_at, period=period_of(work_date), note=note)
    meanings = V1_CODES if version == "v1" else V2_CODES if version == "v2" else None

    if version is None and received_at.date() >= SWITCH_DATE:
        row.decision = "pending"             # 无版次: 待核
        row.note = (note + " 规则启用后收到无版次来件, 待核").strip()
    elif version == "v2" and code in RETIRED_IN_V2:
        row.decision = "rejected"            # 新版明确已停的码: 拒收
        row.note = (note + " 新版口径已停用该码").strip()
    elif meanings is not None and code in meanings:
        row.decision = "accepted"
    else:
        row.decision = "rejected"
        row.note = (note + " 该版本口径下无此码").strip()

    with db.atomic():                        # 登记与证据在同一事务
        row.save()
        if row.decision == "rejected":
            RejectLog.create(
                payload=json.dumps(
                    {"team": team, "work_date": str(work_date),
                     "code": code, "version": version}, ensure_ascii=False),
                reason=row.note, received_at=received_at)
    return row


def build_report(period):
    """月报事务边界: 单个事务内清旧数、按准入结果重算、写口径含义。"""
    with db.atomic():
        (MonthlyReport.delete()
         .where(MonthlyReport.period == period).execute())
        agg = (Intake.select(Intake.version, Intake.code,
                             fn.COUNT(Intake.id).alias("cnt"))
               .where((Intake.period == period) & (Intake.decision == "accepted"))
               .group_by(Intake.version, Intake.code))
        for r in agg:
            meanings = V1_CODES if r.version == "v1" else V2_CODES
            MonthlyReport.create(period=period, version=r.version, code=r.code,
                                 meaning=meanings[r.code], cnt=r.cnt)


def show_report(period):
    print(f"\n月报 {period} (仅 accepted 行, 键=期间+版本+码):")
    q = (MonthlyReport.select()
         .where(MonthlyReport.period == period)
         .order_by(MonthlyReport.version, MonthlyReport.code))
    if not q:
        print("  (空)")
    for r in q:
        print(f"  {r.period}  {r.version}  {r.code}  {r.meaning:<6} x{r.cnt}")


banner("第二部分: 切换方案 —— 逐条来件准入")
D = dt.datetime
# 1) 旧版 28 日已签的 n (切换前报送, 版本 v1 已确认)
admit("甲班", dt.date(2026, 11, 28), "n", "v1", D(2026, 11, 28, 18, 0), "旧版已签")
# 2) 次月 1 日的新版 n
admit("甲班", dt.date(2026, 12, 1), "n", "v2", D(2026, 12, 1, 9, 0), "新版首日报送")
# 3) 带旧版证明迟到的 28 日 n (切换后才收到, 但报送版本为 v1)
admit("乙班", dt.date(2026, 11, 28), "n", "v1", D(2026, 12, 3, 10, 0),
      "迟到件, 附旧版证明")
# 4) 当月无版本的 n -> 待核
admit("丙班", dt.date(2026, 12, 5), "n", None, D(2026, 12, 5, 14, 0), "无版次来件")
# 5) 一个批次: 有效新版 n + 新版明确已停的 s
batch = [("丁班", dt.date(2026, 12, 6), "n", "v2", D(2026, 12, 6, 9, 0), "批次-有效"),
         ("丁班", dt.date(2026, 12, 6), "s", "v2", D(2026, 12, 6, 9, 0), "批次-已停码")]
for args in batch:
    admit(*args)

print("\nintake 准入结论:")
for r in Intake.select().order_by(Intake.id):
    print(f"  #{r.id} {r.team} {r.work_date} code={r.code} ver={r.version}"
          f" -> {r.decision:<8} 期={r.period}  {r.note}")

print("\nreject_log 拒收证据:")
for r in RejectLog.select():
    print(f"  {r.payload}  原因: {r.reason}")

build_report("2026-11")
build_report("2026-12")
show_report("2026-11")
show_report("2026-12")
print("\n要点: 迟到的 v1 n 回到了 2026-11; 待核/拒收行均未进入有效月报;")
print("      v1 的 n(未复盘) 与 v2 的 n(无异常) 以版本列区分, 互不覆盖。")


# ---------------------------------------------------------------------------
# 第三部分: 复核后补旧版证明 -> 重算只影响它应属的那一期
# ---------------------------------------------------------------------------
banner("第三部分: 无版次 n 补到旧版证明后的重算")
pending = Intake.get(Intake.team == "丙班", Intake.decision == "pending")
print(f"复核通过: #{pending.id} 补到 v1 证明, 归属期 {pending.period}")
with db.atomic():                            # 改判与重算同事务
    pending.version = "v1"
    pending.decision = "accepted"
    pending.note += " -> 复核补旧版证明, 按 v1 认码"
    pending.save()
    build_report(pending.period)             # 只重算它应属的那一期
show_report(pending.period)
show_report("2026-11")
print("2026-11 已封月数据未被触碰; 重算只落在 2026-12。")


# ---------------------------------------------------------------------------
# 第四部分: 原生连接既有查询仍然可用
# ---------------------------------------------------------------------------
banner("第四部分: 原生连接上的既有查询")
raw = sqlite3.connect(DB_PATH)
for row in raw.execute(
        "SELECT period, version, code, cnt FROM monthly_report ORDER BY 1,2,3"):
    print("  原生 SELECT monthly_report:", row)
for row in raw.execute(
        "SELECT decision, COUNT(*) FROM intake GROUP BY decision"):
    print("  原生 SELECT intake:", row)
print("方案只新增列/表, 不改名不删列, 既有查询与旧程序读取路径不受影响。")
raw.close()


# ---------------------------------------------------------------------------
# 第五部分: 哪个方案切回旧程序会改错已封月统计 —— “就地改码”反模式实测
# ---------------------------------------------------------------------------
banner("第五部分: 反模式实测 —— 为消歧义把 v1 的 n 就地改成 n1")
shutil.copy(DB_PATH, TRAP_PATH)
trap = sqlite3.connect(TRAP_PATH)

old_q = ("SELECT COUNT(*) FROM intake "
         "WHERE period='2026-11' AND code='n' AND decision='accepted'")
print("旧程序口径(按码查 n)改码前 2026-11 计数:",
      trap.execute(old_q).fetchone()[0])
trap.execute("UPDATE intake SET code='n1' WHERE version='v1' AND code='n'")
trap.commit()
print("旧程序口径(按码查 n)改码后 2026-11 计数:",
      trap.execute(old_q).fetchone()[0])
print("-> 就地改码方案一旦切回旧程序, 已封月的 n 统计被静默改错;")
print("   本方案保留原码+版本列, 回滚后旧程序读到的封月数据与切换前一致。")
trap.close()

print("\n全部验证完成。数据库文件:", DB_PATH)
