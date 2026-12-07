#!/usr/bin/env ruby
# frozen_string_literal: true

# Verifies the generated scenario artifacts against the task rules.
# Run after `ruby -Ilib scenario/bin/run_demo.rb`:
#   ruby scenario/bin/self_check.rb

require "json"
require "fileutils"

scenario_dir = File.expand_path("..", __dir__)
work_dir = File.join(scenario_dir, "work")
root = File.join(scenario_dir, "ftp_root")

current = JSON.parse(File.read(File.join(work_dir, "result_current.json")))
phase1 = JSON.parse(File.read(File.join(work_dir, "phase1", "result.json")))
state = JSON.parse(File.read(File.join(work_dir, "state.json")))

failures = []
checks = 0

def check(condition, message, failures, checks)
  checks += 1
  unless condition
    failures << message
    puts "FAIL: #{message}"
  else
    puts "ok   : #{message}"
  end
  checks
end

checks = check(File.file?(File.join(root, "README.txt")), "FTP root README.txt exists", failures, checks)
%w[2026-11-30 2026-12-01 2026-12-02 2026-12-03].each do |date|
  checks = check(File.file?(File.join(root, "daily", date, "daily_report_#{date}.csv")),
                 "original daily CSV retained for #{date}", failures, checks)
  checks = check(File.file?(File.join(root, "daily", date, "collection.json")),
                 "collection marker retained for #{date}", failures, checks)
end
checks = check(Dir.glob(File.join(root, "weekly", "2026-W49", "v1", "*.csv")).size == 4,
               "v1 has 4 data members (D2 main + S02 shards + D3 all)", failures, checks)
checks = check(Dir.glob(File.join(root, "weekly", "2026-W49", "v2", "*.csv")).size == 3,
               "v2 has 3 data members (D2 main + S02 shards; D3 withdrawn)", failures, checks)
checks = check(File.read(File.join(root, "weekly", "CURRENT")).strip == "2026-W49/v2",
               "CURRENT pointer selects completed v2", failures, checks)

decision_by_date = current["decisions"].to_h { |decision| [decision["date"], decision["source"]] }
expected_decisions = {
  "2026-11-30" => "daily",
  "2026-12-01" => "weekly",
  "2026-12-02" => "daily",
  "2026-12-03" => "daily"
}
checks = check(decision_by_date == expected_decisions,
               "current source scope is D1/D4 daily, D2 weekly split, D3 reverted daily (#{decision_by_date.inspect})",
               failures, checks)

withdrawal = current["withdrawal"]
checks = check(!withdrawal.nil? && withdrawal["removed_dates"] == ["2026-12-02"],
               "withdrawal detected for 2026-12-02 via v1->v2 member diff", failures, checks)
reversion = withdrawal&.dig("reversions", 0)
checks = check(!reversion.nil? && reversion["continuity_check"]["matches"] == true,
               "reverted D3 daily stats match v1 weekly booked stats per station", failures, checks)
checks = check(reversion && reversion["restored_daily"]["collected_at"] == "2026-12-02T18:05:41+08:00",
               "original D3 collection attribution (collected_at) preserved", failures, checks)

split = current.dig("weekly_verification", "station_days", "2026-12-01", "S02")
checks = check(split && split["complete"] == true && split["records"] == 24 && split["segments"].size == 2,
               "S02 D2 cross-file split merges to complete 24-hour day from 2 shards", failures, checks)
checks = check(current["weekly_verification"]["complete_dates"] == ["2026-12-01"],
               "only D2 is in the verified weekly replacement scope under v2", failures, checks)

checks = check(current["grand_totals"]["records"] == 288,
               "current window has 288 hourly records (4 days x 3 stations x 24)", failures, checks)
checks = check(current["grand_totals"]["kwh"] == phase1["grand_totals"]["kwh"],
               "window kWh total unchanged by withdrawal (#{current["grand_totals"]["kwh"]})", failures, checks)
checks = check(current["warnings"].empty?, "no completeness warnings in current run", failures, checks)
checks = check(phase1["decisions"].to_h { |d| [d["date"], d["source"]] }.slice("2026-12-02") == { "2026-12-02" => "weekly" },
               "phase1 (v1) had booked D3 from weekly v1", failures, checks)

retention = current["retention"]
checks = check(retention.size == 8 && retention.all? { |item| item["exists_on_ftp"] && item["deleted"] == false },
               "all 8 daily files audited present and never deleted", failures, checks)
checks = check(retention.any? { |item| item["path"] == "/daily/2026-12-02/daily_report_2026-12-02.csv" && item["used_in_current_report"] },
               "withdrawn D3 original daily is used by the current report", failures, checks)
checks = check(retention.any? { |item| item["path"] == "/daily/2026-12-01/daily_report_2026-12-01.csv" && !item["used_in_current_report"] },
               "D2 daily stays retained as fallback while weekly D2 is authoritative", failures, checks)

retr_commands = current["read_plan"].map { |step| step["ftp_command"] }.compact.select { |command| command.start_with?("RETR") }
checks = check(retr_commands.none? { |command| command.include?("v1/") && command.end_with?(".csv") },
               "current plan never reads v1 weekly data files (only v1 manifest for diff)", failures, checks)
checks = check(retr_commands.any? { |command| command.include?("v1/MANIFEST.json") } &&
               retr_commands.any? { |command| command.include?("v2/MANIFEST.json") },
               "current plan reads both completed-version manifests to establish removal scope", failures, checks)
checks = check(retr_commands.count { |command| command.include?("daily/") } == 6,
               "daily supplement reads exactly 3 dates x (marker + CSV) = 6 segments", failures, checks)

checks = check(state["effective"]["version"] == 2 && state["applied"]["2026-12-02"]["source"] == "daily",
               "persisted state reflects v2 scope and D3 daily attribution", failures, checks)
checks = check(File.file?(File.join(scenario_dir, "REPORT.md")) &&
               File.file?(File.join(work_dir, "ftp_transcript_current.log")) &&
               File.file?(File.join(work_dir, "current_daily_stats.csv")),
               "report, FTP transcript and CSV artifacts exist", failures, checks)

puts ""
if failures.empty?
  puts "SELF-CHECK PASSED: #{checks} checks"
  exit 0
else
  puts "SELF-CHECK FAILED: #{failures.size} failure(s) / #{checks} checks"
  exit 1
end
