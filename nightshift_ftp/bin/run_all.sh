#!/bin/bash
# 依次运行全部场景。每个供方维护独立历史库，历史成功只决定下次先试什么。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/bin"
SCN="$ROOT/scenarios"
OUT="$ROOT/receipts"
LOG="$ROOT/transcripts"
DL="$ROOT/downloads"
STORE="$ROOT/receipts/history_store.json"

mkdir -p "$OUT" "$LOG" "$DL"

run() {
    local name="$1"; shift
    echo "== $name =="
    perl "$BIN/night_driver.pl" "$@"
}

# 生成夹具与场景
perl "$BIN/setup_fixtures.pl"
rm -f "$STORE"

# ---- 第一轮 ----
# 甲：A 的 MLSD 完整并取文件；B 的 MLSD 在 150 后 426，回退 NLST 成功。
run jia-round1 \
  --vendor jia --config "$SCN/jia_round1.json" --session 1 \
  --dirs /A,/B --fetch \
  --receipt "$OUT/jia_round1.json" \
  --transcript "$LOG/jia_round1.ftp.log" \
  --serverlog "$LOG/jia_round1.server.log" \
  --store "$STORE" --download "$DL/jia_r1" --run-id JIA-R1

# 乙：A 的 MLSD 明确 502，NLST 成功后正常取文件。
run yi-round1 \
  --vendor yi --config "$SCN/yi_round1.json" --session 1 \
  --dirs /A --fetch \
  --receipt "$OUT/yi_round1.json" \
  --transcript "$LOG/yi_round1.ftp.log" \
  --serverlog "$LOG/yi_round1.server.log" \
  --store "$STORE" --download "$DL/yi_r1" --run-id YI-R1

# ---- 第二轮：原账号重连 / 复用模板 ----
# 甲原账号重连，A 这次是完整空表（hint=MLSD，仍先试 MLSD）。
run jia-round2 \
  --vendor jia --config "$SCN/jia_round2.json" --session 2 \
  --dirs /A \
  --receipt "$OUT/jia_round2.json" \
  --transcript "$LOG/jia_round2.ftp.log" \
  --serverlog "$LOG/jia_round2.server.log" \
  --store "$STORE" --download "$DL/jia_r2" --run-id JIA-R2

# 乙复用模板，hint=NLST，本次只发 NLST 并取文件。
run yi-round2 \
  --vendor yi --config "$SCN/yi_round2.json" --session 2 \
  --dirs /A --fetch \
  --receipt "$OUT/yi_round2.json" \
  --transcript "$LOG/yi_round2.ftp.log" \
  --serverlog "$LOG/yi_round2.server.log" \
  --store "$STORE" --download "$DL/yi_r2" --run-id YI-R2

# ---- 变异一：甲 B 的 MLSD 改为 502 ----
# 常规夜班：hint=NLST，表面只剩 NLST 记录。
run jia-mutated-surface \
  --vendor jia --config "$SCN/jia_mutated.json" --session 3 \
  --dirs /B \
  --receipt "$OUT/jia_mutated_surface.json" \
  --transcript "$LOG/jia_mutated_surface.ftp.log" \
  --serverlog "$LOG/jia_mutated_surface.server.log" \
  --store "$STORE" --download "$DL/jia_m1" --run-id JIA-M1-SURFACE

# 诊断复核：强制先 MLSD 再 NLST，取得 502 的本会话证据。
run jia-mutated-reprobe \
  --vendor jia --config "$SCN/jia_mutated.json" --session 4 \
  --dirs /B --probe-order MLSD,NLST \
  --receipt "$OUT/jia_mutated_reprobe.json" \
  --transcript "$LOG/jia_mutated_reprobe.ftp.log" \
  --serverlog "$LOG/jia_mutated_reprobe.server.log" \
  --store "$STORE" --download "$DL/jia_m1b" --run-id JIA-M1-REPROBE

# ---- 变异二：乙 A 的 NLST 终态改为 426（MLSD 仍 502）----
# 常规夜班：hint=NLST，NLST 直接 426，无回退可用，覆盖不完整。
run yi-mutated-surface \
  --vendor yi --config "$SCN/yi_mutated.json" --session 3 \
  --dirs /A \
  --receipt "$OUT/yi_mutated_surface.json" \
  --transcript "$LOG/yi_mutated_surface.ftp.log" \
  --serverlog "$LOG/yi_mutated_surface.server.log" \
  --store "$STORE" --download "$DL/yi_m1" --run-id YI-M1-SURFACE

# 诊断复核：强制 MLSD,NLST，确认两条路径分别为 502 与 426。
run yi-mutated-reprobe \
  --vendor yi --config "$SCN/yi_mutated.json" --session 4 \
  --dirs /A --probe-order MLSD,NLST \
  --receipt "$OUT/yi_mutated_reprobe.json" \
  --transcript "$LOG/yi_mutated_reprobe.ftp.log" \
  --serverlog "$LOG/yi_mutated_reprobe.server.log" \
  --store "$STORE" --download "$DL/yi_m1b" --run-id YI-M1-REPROBE

echo
echo "all runs complete; receipts in $OUT, transcripts in $LOG"
