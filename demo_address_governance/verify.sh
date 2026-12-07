#!/usr/bin/env bash
# verify.sh —— 对最终库与各期文件快照做硬性断言
set -euo pipefail
cd "$(dirname "$0")"
DB=addr_gov.db

assert_eq() { # 描述 实际 期望
  if [[ "$2" != "$3" ]]; then
    echo "断言失败：$1（实际=$2 期望=$3）" >&2
    exit 1
  fi
  echo "OK  $1 = $2"
}

# 1) 合计与事实 ID：当前库与三个快照版本逐版一致
ROWS=$(sqlite3 "$DB" 'SELECT COUNT(*) FROM shipment_addr_wide;')
SUM=$(sqlite3 "$DB" 'SELECT COALESCE(SUM(amount),0) FROM shipment_addr_wide;')
assert_eq '当前宽表行数' "$ROWS" 4
assert_eq '当前宽表金额合计' "$SUM" 1000

for V in R0-baseline R1-verified R2-split; do
  R=$(sqlite3 "$DB" "SELECT COUNT(*) FROM shipment_addr_wide_snap WHERE snap_version='$V';")
  S=$(sqlite3 "$DB" "SELECT COALESCE(SUM(amount),0) FROM shipment_addr_wide_snap WHERE snap_version='$V';")
  assert_eq "快照 $V 行数" "$R" 4
  assert_eq "快照 $V 金额合计" "$S" 1000
done

# 2) 事实 ID 集合无丢失
IDS=$(sqlite3 "$DB" "SELECT group_concat(fact_id) FROM (SELECT fact_id FROM shipment_addr_wide ORDER BY fact_id);")
assert_eq '原事实 ID 集合' "$IDS" 'F001,F002,F003,F004'

# 3) 同文本拆成两个验证键，且分属不同域
KEYS=$(sqlite3 "$DB" "SELECT group_concat(addr_key||':'||domain_id) FROM (SELECT addr_key,domain_id FROM addr_dim WHERE addr_text='园区路 8 号' ORDER BY addr_key);")
assert_eq '同文本不同域验证键' "$KEYS" 'A001:REG-DOMAIN-1,A002:SUR-DOMAIN-9'

# 4) 缺位置行不可抽取、不持外键，但仍在正式表与治理视图中
UNEX=$(sqlite3 "$DB" "SELECT fact_id||'/'||COALESCE(addr_key,'NULL') FROM shipment_addr_link WHERE link_status='unextractable';")
assert_eq '暂不能抽取的行' "$UNEX" 'F003/NULL'
INVIEW=$(sqlite3 "$DB" "SELECT COUNT(*) FROM v_shipment_governed WHERE fact_id='F003';")
assert_eq '缺位置行仍出现在治理视图' "$INVIEW" 1

# 5) 外键正反向测试：悬空键拒绝，NULL 放行
sqlite3 "$DB" 'PRAGMA foreign_keys=ON;'
if sqlite3 "$DB" "PRAGMA foreign_keys=ON; INSERT INTO shipment_addr_link(fact_id,addr_key,link_status,decided_run,decided_at) VALUES('FBAD','A999','verified','X','X');" 2>/dev/null; then
  echo '断言失败：悬空外键应被拒绝' >&2; exit 1
fi
echo 'OK  悬空 addr_key 被外键拒绝'
sqlite3 "$DB" "PRAGMA foreign_keys=ON; INSERT INTO shipment_addr_link(fact_id,addr_key,link_status,decided_run,decided_at) VALUES('FNULL',NULL,'pending','X','X'); DELETE FROM shipment_addr_link WHERE fact_id='FNULL';"
echo 'OK  NULL addr_key（待核对/不可抽取）放行'

# 6) 后到歧义只改链路、不动旧决定：F001 始终 A001，F002 从 NULL 改 A002
F001=$(sqlite3 "$DB" "SELECT addr_key FROM shipment_addr_link WHERE fact_id='F001';")
F002=$(sqlite3 "$DB" "SELECT addr_key FROM shipment_addr_link WHERE fact_id='F002';")
assert_eq 'F001 决定不被后到证据改写' "$F001" A001
assert_eq 'F002 后到证据指向新验证键' "$F002" A002
HIST=$(sqlite3 "$DB" "SELECT COUNT(*) FROM shipment_addr_link_history WHERE fact_id='F002';")
assert_eq 'F002 旧决定留存于历史表' "$HIST" 1

# 7) 文件级快照可被旧读者独立打开，且旧查询结构不变
for F in snapshots/addr_gov_R0-baseline.db snapshots/addr_gov_R1-verified.db snapshots/addr_gov_R2-split.db; do
  N=$(sqlite3 "$F" 'SELECT COUNT(*) FROM shipment_addr_wide;')
  assert_eq "$F 旧宽表可读行数" "$N" 4
done

echo
echo '全部断言通过。'
