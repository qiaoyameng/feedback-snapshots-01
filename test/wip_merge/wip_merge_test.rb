#!/usr/bin/env ruby
# frozen_string_literal: true

# Dependency-free regression suite for the two-factory WIP reconciliation.
# Run from the repository root (or anywhere):
#   ruby test/wip_merge/wip_merge_test.rb
#
# It exercises the canonical narrative fixture under examples/scenario/data
# (every rule in the task statement is instantiated there) plus focused unit
# checks for header adaptation, UTC parsing, the state machine and the
# wide-cell segment expander.

ROOT = File.expand_path("../..", __dir__)
$LOAD_PATH.unshift(File.join(ROOT, "lib"))

require "fileutils"
require "tmpdir"
require "json"
require "csv"
require "wip_merge"
require "wip_merge/cli"

$passed = 0
$failures = []

def check(name, condition, detail = nil)
  if condition
    $passed += 1
    puts "  ok - #{name}"
  else
    $failures << [name, detail]
    puts "  FAIL - #{name}#{detail ? " :: #{detail}" : ""}"
  end
end

def assert_eq(name, expected, actual)
  check(name, expected == actual, "expected=#{expected.inspect} actual=#{actual.inspect}")
end

SCENARIO = File.join(ROOT, "examples", "scenario", "data")

puts "== unit: header normalization and aliases =="
assert_eq("normalize strips punctuation/spaces", "工单编号", WipMerge::Headers.normalize("工单 编号"))
assert_eq("alias maps 工单号", :work_order, WipMerge::Headers.field_for("工单号"))
assert_eq("alias maps 工单编号", :work_order, WipMerge::Headers.field_for("工单编号"))
assert_eq("alias maps 来件确认时间", :confirmed_at, WipMerge::Headers.field_for("来件确认时间"))
assert_eq("alias maps 旧发生号", :old_occurrence_id, WipMerge::Headers.field_for("旧发生号"))
assert_eq("alias maps 接收发生号", :receiving_occurrence_id, WipMerge::Headers.field_for("接收发生号"))
assert_eq("alias maps 订正目标发生号", :approved_occurrence_id, WipMerge::Headers.field_for("订正目标发生号"))

puts "== unit: shift and step canonicalization =="
assert_eq("白班 variants", "白班", WipMerge::Headers.canonical_shift("日班"))
assert_eq("night variants", "夜班", WipMerge::Headers.canonical_shift("晚班"))
assert_eq("header shift day", "白班", WipMerge::Headers.shift_from_header("白班_复检"))
assert_eq("header shift night", "夜班", WipMerge::Headers.shift_from_header("夜班_复检_确认时间"))
assert_eq("step from wide header", "复检", WipMerge::Headers.step_from_header("白班_复检"))
assert_eq("canonical step family", "复检", WipMerge::Headers.canonical_step("复验（复检）"))

puts "== unit: UTC time contract =="
naive = WipMerge::Headers.parse_utc("2026-12-09 10:05:00")
assert_eq("naive timestamp treated as UTC", Time.utc(2026, 12, 9, 10, 5, 0), naive)
zulu = WipMerge::Headers.parse_utc("2026-12-09T18:05:00Z")
assert_eq("Z timestamp parses to UTC", Time.utc(2026, 12, 9, 18, 5, 0), zulu)
offset = WipMerge::Headers.parse_utc("2026-12-10T02:20:00+08:00")
assert_eq("offset converted to UTC", Time.utc(2026, 12, 9, 18, 20, 0), offset)
assert_eq("iso formatting", "2026-12-09T10:05:00Z", WipMerge::Headers.utc_iso(Time.utc(2026, 12, 9, 10, 5)))

puts "== unit: operation vocabulary =="
assert_eq("handoff completion is complete", :complete, WipMerge::Headers.kind_from_text("复检完成(分段交接)"))
assert_eq("plain completion", :complete, WipMerge::Headers.kind_from_text("完成"))
assert_eq("returned for rework", :rework, WipMerge::Headers.kind_from_text("复检不合格退回"))
assert_eq("redo", :rework, WipMerge::Headers.kind_from_text("退回重做"))
assert_eq("re-sign", :sign, WipMerge::Headers.kind_from_text("重新签收"))
assert_eq("correction", :correction, WipMerge::Headers.kind_from_text("订正批准"))

puts "== unit: wide-cell bundled segments (one column, two shifts) =="
segments = WipMerge::Ingest.expand_cell(
  "[白班] 分段交接复检完成 发生号=OLD-9001 签收=是 来件确认=2026-12-08T10:20:00Z;" \
  "[夜班] 分段交接复检完成 发生号=OLD-9002 签收=是 来件确认=2026-12-08T22:10:00Z"
)
assert_eq("two segments expanded", 2, segments.size)
assert_eq("segment 1 shift", "白班", segments[0][:shift])
assert_eq("segment 1 occurrence", "OLD-9001", segments[0][:occurrence_id])
assert_eq("segment 1 kind", :complete, segments[0][:kind])
check("segment 1 signed evidence", segments[0][:signed] == true)
assert_eq("segment 2 shift", "夜班", segments[1][:shift])
assert_eq("segment 2 occurrence", "OLD-9002", segments[1][:occurrence_id])
check("segment 2 confirmed UTC", segments[1][:confirmed_at] == Time.utc(2026, 12, 8, 22, 10))
plain = WipMerge::Ingest.expand_cell("完成")
assert_eq("plain cell one segment", 1, plain.size)
assert_eq("plain cell defaults complete", :complete, plain[0][:kind])

puts "== unit: completion / rework / re-sign state machine =="
def ev(kind, at, occ = "E1", ref = nil, signed = false)
  WipMerge::Event.new(
    uid: "#{occ}-#{kind}-#{at}", site: "B", source_file: "f.csv", source_rel: "f.csv",
    source_row: 1, source_column: nil, source_ref: "f.csv:1", order_no: "O1",
    work_order: "WO", station: "ST", step: "复检", process_code: "GX", shift: "白班",
    business_date: "2026-12-09", occurrence_id: occ, ref_occurrence_id: ref, kind: kind,
    result_text: kind.to_s, confirmed_at: at, event_at: nil, signed: signed, signer: nil, raw: {}
  )
end
restored = WipMerge::StateMachine.reduce([
  ev(:complete, Time.utc(2026, 12, 9, 10), "C1"),
  ev(:rework, Time.utc(2026, 12, 9, 13), "R1", "C1"),
  ev(:sign, Time.utc(2026, 12, 9, 15), "S1", "R1", true)
])
assert_eq("complete -> rework -> re-sign restores", WipMerge::STATUS_COMPLETED, restored.status)
check("restore clears the currently-open reopen pointer", restored.reopen_event.nil?)
check("restore retains the rework as historical evidence", restored.historical_reopen_event&.occurrence_id == "R1")
check("restore chain still contains the rework occurrence", restored.events.map(&:occurrence_id).include?("R1"))
check("restore effective sign is S1", restored.effective_sign_event&.occurrence_id == "S1")

open_chain = WipMerge::StateMachine.reduce([
  ev(:complete, Time.utc(2026, 12, 9, 10), "C2"),
  ev(:rework, Time.utc(2026, 12, 10, 2), "R2", "C2")
])
assert_eq("rework without re-sign stays reworked", WipMerge::STATUS_REWORKED, open_chain.status)
check("open chain reopen event R2", open_chain.reopen_event&.occurrence_id == "R2")

puts "== integration: canonical narrative scenario =="
out_dir = Dir.mktmpdir("wip-merge-test-")
at_exit { FileUtils.remove_entry(out_dir) if File.directory?(out_dir) }
result = WipMerge.run(SCENARIO, out_dir, {})
s = result.summary

assert_eq("25 physical shift keys (roster universe)", 25, s[:total_keys])
assert_eq("18 completed", 18, s[:completed])
assert_eq("4 reworked", 4, s[:reworked])
assert_eq("3 no-report", 3, s[:no_report])
assert_eq("2 cross-factory conflicts", 2, s[:conflicts])
assert_eq("6 link candidates", 6, s[:link_candidates])
assert_eq("2 merged link groups", 2, s[:merged])
assert_eq("4 independent link groups", 4, s[:independent])
assert_eq("5 currently reopened logical items", 5, s[:reopened_items])
assert_eq("exactly 1 cross-shift merged reopen", 1, s[:reopened_merged])
assert_eq("supplement covers exactly one work order", ["WO-4001"], s[:supplement_work_orders])
assert_eq("11 source volumes read", 11, s[:source_files_read])
assert_eq("55 occurrences ingested", 55, s[:events])
check("no unparsed source files", result.ingestion.skipped.empty?, result.ingestion.skipped.inspect)

by_key = result.shift_rows.each_with_object({}) { |r, h| h[[r.work_order, r.shift, r.business_date, r.step]] = r }

wo2001_day = by_key[["WO-2001", "白班", "2026-12-09", "复检"]]
assert_eq("WO-2001 joint reworked", WipMerge::STATUS_REWORKED, wo2001_day.joint_status)
assert_eq("WO-2001 A claims completed", WipMerge::STATUS_COMPLETED, wo2001_day.a_status)
assert_eq("WO-2001 B claims reworked", WipMerge::STATUS_REWORKED, wo2001_day.b_status)
check("WO-2001 rework trace coordinates", wo2001_day.rework_trace.include?("B-2001-R") && wo2001_day.rework_trace.include?("20_乙厂_操作明细.csv:2"))

wo2002_day = by_key[["WO-2002", "白班", "2026-12-09", "复检"]]
assert_eq("WO-2002 recovered to completed", WipMerge::STATUS_COMPLETED, wo2002_day.joint_status)
check("WO-2002 re-sign trace", wo2002_day.resign_trace.include?("B-2002-S"))

wo2003_ri = by_key[["WO-2003", "白班", "2026-12-09", "复检"]]
assert_eq("WO-2003 re-inspection no report", WipMerge::STATUS_NO_REPORT, wo2003_ri.joint_status)
check("WO-2003 reason names B never reported the step", wo2003_ri.reason.include?("从未上报复检"))

wo5001 = by_key[["WO-5001", "白班", "2026-12-09", "复检"]]
assert_eq("WO-5001 no report", WipMerge::STATUS_NO_REPORT, wo5001.joint_status)

wo4001_old = by_key[["WO-4001", "夜班", "2026-12-09", "复检"]]
assert_eq("WO-4001 old night completed by late credential", WipMerge::STATUS_COMPLETED, wo4001_old.joint_status)
wo4001_new = by_key[["WO-4001", "白班", "2026-12-10", "复检"]]
assert_eq("WO-4001 new shift stays completed", WipMerge::STATUS_COMPLETED, wo4001_new.joint_status)

wo3001_day = by_key[["WO-3001", "白班", "2026-12-08", "复检"]]
wo3001_night = by_key[["WO-3001", "夜班", "2026-12-08", "复检"]]
assert_eq("WO-3001 day single reconciliation ended completed", WipMerge::STATUS_COMPLETED, wo3001_day.joint_status)
assert_eq("WO-3001 night single reconciliation ended completed", WipMerge::STATUS_COMPLETED, wo3001_night.joint_status)
assert_eq("WO-3001 day carries merged group", "MG-WO-3001-GX-900", wo3001_day.group_id)
assert_eq("WO-3001 night carries merged group", "MG-WO-3001-GX-900", wo3001_night.group_id)

wo3201_night = by_key[["WO-3201", "夜班", "2026-12-08", "复检"]]
wo3201_day = by_key[["WO-3201", "白班", "2026-12-08", "复检"]]
assert_eq("WO-3201 correction retags occurrence to night", WipMerge::STATUS_COMPLETED, wo3201_night.joint_status)
assert_eq("WO-3201 day still independently completed", WipMerge::STATUS_COMPLETED, wo3201_day.joint_status)
override = result.ingestion.correction_overrides["OLD-8402-N"]
check("correction override scoped to OLD-8402-N -> 夜班", override && override[:shift] == "夜班" && override[:correction_id] == "CORR-3201", override.inspect)

puts "== integration: strict cross-shift linkage gate =="
decisions = result.link_decisions.each_with_object({}) { |d, h| h[d.work_order] = d }
ok3001 = decisions["WO-3001"]
assert_eq("WO-3001 merged", "merged", ok3001.decision)
check("WO-3001 all five evidence checks true", ok3001.checks.values.all?)
check("WO-3001 sign names old/receiving/shift",
      ok3001.sign_evidence[:old_occurrence_id] == "OLD-9001" &&
      ok3001.sign_evidence[:receiving_occurrence_id] == "NEW-9000" &&
      ok3001.sign_evidence[:business_shift] == "白班+夜班")
check("WO-3001 cross-version reopen flagged", ok3001.cross_reopen == true)
assert_eq("WO-3003 merged after valid sign", "merged", decisions["WO-3003"].decision)
check("WO-3003 recovered by re-sign (not reopened)", decisions["WO-3003"].cross_reopen == false)
assert_eq("WO-3101 fails triple", "sign_triple_incomplete", decisions["WO-3101"].reason_code)
assert_eq("WO-3102 fails arrival", "originals_not_all_arrived", decisions["WO-3102"].reason_code)
assert_eq("WO-3103 fails separate sign-off", "originals_not_separately_signed", decisions["WO-3103"].reason_code)
assert_eq("WO-3201 no cross-shift sign", "no_qualifying_sign", decisions["WO-3201"].reason_code)
check("published determination preserved in decision trail",
      decisions["WO-3001"].prior_decision.to_s.include?("independent"))

puts "== integration: conflicts carry both receipts and business days =="
conflict_wo = result.conflicts.map(&:work_order)
assert_eq("conflict work orders", ["WO-2001", "WO-2004"], conflict_wo)
result.conflicts.each do |c|
  check("#{c.work_order} has both traces", !c.a_trace.empty? && !c.b_trace.empty?)
  check("#{c.work_order} both UTC receipts", !c.a_receipt_utc.empty? && !c.b_receipt_utc.empty?)
  check("#{c.work_order} both business days", c.a_business_date == "2026-12-09" && c.b_business_date == "2026-12-09")
end

puts "== integration: supplement / late arrival / publication semantics =="
assert_eq("supplement row count", 1, result.supplement.size)
sup = result.supplement.first
assert_eq("supplement WO", "WO-4001", sup.work_order)
assert_eq("supplement shift", "夜班", sup.shift)
assert_eq("supplement prior", WipMerge::STATUS_NO_REPORT, sup.prior_status)
assert_eq("supplement current", WipMerge::STATUS_COMPLETED, sup.current_status)
check("supplement cites late credential", sup.late_trace.include?("B-4001-L"))
check("latest publication id referenced", result.latest_publication == "PUB-20261210T2000Z")
check("prior snapshot rows retained immutably", result.ingestion.published.size == 25)

merged_reopens = result.reopened.select { |r| r.level == "merged_cross_shift" }
assert_eq("exactly one merged-cross-shift reopen item", 1, merged_reopens.size)
assert_eq("the reopened merged item is WO-3001", "WO-3001", merged_reopens.first.work_order)
check("merged reopen cites RW-9001", merged_reopens.first.reopen_trace.include?("RW-9001"))
shift_reopens = result.reopened.select { |r| r.level == "shift" }.map(&:work_order).sort
assert_eq("physical reopen work orders", ["WO-2001", "WO-2004", "WO-3002", "WO-3002"], shift_reopens)

puts "== integration: traceability and read receipts =="
result.shift_rows.each do |r|
  next if r.joint_status == WipMerge::STATUS_NO_REPORT
  trace = [r.completed_trace, r.rework_trace, r.resign_trace].join(" ")
  check("#{r.work_order}/#{r.shift}/#{r.step} traceable to source coordinate", trace.include?(".csv:"), trace[0, 120])
end
receipts = result.ingestion.receipts
assert_eq("one receipt per source volume", 11, receipts.size)
assert_eq("receipt paths unique", receipts.map(&:path).uniq.size, receipts.size)
receipts.each do |rc|
  check("receipt #{rc.rel_path} has sha256", rc.sha256.match?(/\A[0-9a-f]{64}\z/))
  check("receipt #{rc.rel_path} has row count", rc.data_rows >= 0)
  check("receipt #{rc.rel_path} has read UTC", !rc.read_at_utc.nil?)
end
pub_receipt = receipts.find { |r| r.role == "published" }
check("published receipt annotated with work orders", pub_receipt.work_orders.include?("WO-3001"))

puts "== integration: rendered artifacts =="
expected_files = %w[
  WIP联合进度报表.md report.json 班次进度报表.csv 类别汇总.csv 补发清单.csv 跨厂冲突.csv
  重关联决定.csv 重开项.csv 订正记录.csv 宽表列归属.csv 读取回执.csv 读取范围.json
  machine/shift_progress.csv machine/category_summary.csv machine/supplement_list.csv
  machine/conflicts.csv machine/link_decisions.csv machine/reopened_items.csv
  machine/corrections.csv machine/read_receipts.csv machine/scope.json
]
expected_files.each do |rel|
  check("artifact exists: #{rel}", File.file?(File.join(out_dir, rel)))
end
pub_snapshots = Dir.glob(File.join(out_dir, "publications", "PUB-*_shift_report.csv"))
check("new publication snapshot written", pub_snapshots.size == 1, pub_snapshots.map { |p| File.basename(p) }.inspect)
manifest = JSON.parse(File.read(File.join(out_dir, "publications", "manifest.json")))
check("publication manifest lists snapshot", manifest["publications"].size == 1)
scope = JSON.parse(File.read(File.join(out_dir, "读取范围.json")))
check("scope lists merged work orders", scope["merged_work_orders"].sort == %w[WO-3001 WO-3003])
check("scope states read-once rule", scope["scope_rule"].include?("只读一遍"))

md = File.read(File.join(out_dir, "WIP联合进度报表.md"))
check("report names the exactly-one merged reopen", md.include?("**恰有 1 项**") && md.include?("MG-WO-3001-GX-900"))
check("report shows three buckets per shift", md.include?("已完成") && md.include?("已返工") && md.include?("无报告"))
check("report documents strict merge conditions", md.include?("旧发生号") && md.include?("接收发生号") && md.include?("业务班次"))

puts "== integration: re-running into an existing output directory =="
rerun_dir = Dir.mktmpdir("wip-rerun-test-")
begin
  WipMerge.run(SCENARIO, rerun_dir, {})
  WipMerge.run(SCENARIO, rerun_dir, {})
  mf = JSON.parse(File.read(File.join(rerun_dir, "publications", "manifest.json")))
  check("manifest remains valid on re-run", mf["publications"].is_a?(Array) && !mf["publications"].empty?)
  check("manifest entries carry string-keyed metadata",
        mf["publications"].all? { |p| p["id"] && p["published_at_utc"] && p["sha256"] })
  snap_count = Dir.glob(File.join(rerun_dir, "publications", "PUB-*_shift_report.csv")).size
  check("snapshot files match manifest entries", snap_count == mf["publications"].size,
        "snapshots=#{snap_count} manifest=#{mf["publications"].size}")
  check("main report still regenerated on re-run", File.file?(File.join(rerun_dir, "WIP联合进度报表.md")))
ensure
  FileUtils.remove_entry(rerun_dir) if File.directory?(rerun_dir)
end

puts "== CLI smoke =="
cli_out = Dir.mktmpdir("wip-cli-test-")
begin
  code = WipMerge::CLI.start([SCENARIO, cli_out])
  assert_eq("CLI exits 0", 0, code)
  check("CLI produced main report", File.file?(File.join(cli_out, "WIP联合进度报表.md")))
  cli_json = JSON.parse(File.read(File.join(cli_out, "report.json")))
  assert_eq("CLI report summary keys", 25, cli_json["summary"]["total_keys"])
ensure
  FileUtils.remove_entry(cli_out) if File.directory?(cli_out)
end

puts
puts "=================================================="
puts "WipMerge tests: #{ $passed } passed, #{ $failures.size } failed"
if $failures.any?
  $failures.each { |name, detail| puts "FAILED: #{name}#{detail ? " -- #{detail}" : ""}" }
  exit 1
end
puts "ALL TESTS PASSED"
