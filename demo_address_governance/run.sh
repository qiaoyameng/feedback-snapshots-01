#!/usr/bin/env bash
# run.sh —— 小库可执行的地址维治理全流程（SQLite + sqlite-utils）
# 阶段：T0 基线 -> R1 仅抽已证样本 -> R2 补来源拆开同文本组
set -euo pipefail

cd "$(dirname "$0")"
DB=addr_gov.db
SNAP_DIR=snapshots
mkdir -p "$SNAP_DIR"
rm -f "$DB" "$SNAP_DIR"/*.db

run() { sqlite3 "$DB" < "sql/$1"; }

echo '================ T0：建库 + 旧宽表种子（视图待外键挂接后创建） ================'
run 01_schema.sql
run 02_seed.sql
sqlite3 "$DB" ".backup '$SNAP_DIR/addr_gov_R0-baseline.db'"

echo '--- T0 原宽表（旧查询原样可跑）---'
sqlite3 -header -column "$DB" 'SELECT * FROM shipment_addr_wide;'
echo '--- T0 链路：全部未持外键 ---'
sqlite3 -header -column "$DB" 'SELECT fact_id, addr_key, link_status, decided_run FROM shipment_addr_link;'

echo
echo '================ R1-1：只暂存已证样本 ================'
run 03_r1_stage.sql
echo '--- R1 暂存表内容（F002 同文本但 pending，不在其中）---'
sqlite3 -header -column "$DB" 'SELECT * FROM stg_r1_addr;'

echo
echo '================ R1-2：sqlite-utils extract 抽维 ================'
sqlite-utils extract "$DB" stg_r1_addr addr_text \
    --table addr_dim_extract_r1 --fk-column addr_dim_id
echo '--- extract 产物：去重维表 + 暂存外键 ---'
sqlite3 -header -column "$DB" 'SELECT * FROM addr_dim_extract_r1;'
sqlite3 -header -column "$DB" 'SELECT * FROM stg_r1_addr;'

echo
echo '================ R1-3：升格正式维表 + 链路决定 ================'
run 04_r1_promote.sql
# 挂接受治理外键（可空，NULL 行不违规）
sqlite-utils transform "$DB" shipment_addr_link \
    --add-foreign-key addr_key addr_dim addr_key >/dev/null
run 06_views.sql
sqlite3 "$DB" ".backup '$SNAP_DIR/addr_gov_R1-verified.db'"

echo '--- R1 维表（仅 A001）---'
sqlite3 -header -column "$DB" 'SELECT addr_key, addr_text, domain_id, source_id, first_seen_run FROM addr_dim;'
echo '--- R1 链路（F001 verified；F002 pending NULL；F003 unextractable；F004 pending）---'
sqlite3 -header -column "$DB" 'SELECT fact_id, addr_key, link_status, decided_run FROM shipment_addr_link;'
echo '--- R1 外键约束已生效 ---'
sqlite3 "$DB" "SELECT sql FROM sqlite_master WHERE name='shipment_addr_link';"

echo
echo '================ R2：补外业调查来源，拆开同文本组 ================'
run 05_r2_split.sql
sqlite3 "$DB" ".backup '$SNAP_DIR/addr_gov_R2-split.db'"

echo '--- R2 维表：A001/A002 同文本不同验证键 ---'
sqlite3 -header -column "$DB" "SELECT addr_key, addr_text, domain_id, source_id, first_seen_run FROM addr_dim ORDER BY addr_key;"
echo '--- R2 链路：F002 -> A002，与 F001 -> A001 拆开；F003 仍 NULL ---'
sqlite3 -header -column "$DB" 'SELECT fact_id, addr_key, link_status, decided_run FROM shipment_addr_link ORDER BY fact_id;'

echo
echo '================ 复查：合计 / 事实 ID / 外键 / 时间线 ================'
run 07_reconcile.sql | sed -n '1,200p'

echo
echo '--- 外键完整性（无输出即通过）---'
sqlite3 "$DB" 'PRAGMA foreign_key_check;'

echo
echo '--- 治理视图（新读者，LEFT JOIN 保留缺位置行）---'
sqlite3 -header -column "$DB" 'SELECT * FROM v_shipment_governed;'

echo
echo "库文件快照：$SNAP_DIR"
ls -1 "$SNAP_DIR"
