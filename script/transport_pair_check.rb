#!/usr/bin/env ruby
# frozen_string_literal: true

# 传输层集成核对（无需 TCP 绑定）：用 UNIX socketpair 承载
# ScriptedFtpServer 与真实 Net::FTP 的完整协议对话，跑同一个
# FtpIntake::ScenarioRunner 时间轴与全部库存/依据断言。
#
# 运行：ruby script/transport_pair_check.rb

ROOT = File.expand_path("..", __dir__)
$LOAD_PATH.unshift(File.join(ROOT, "lib"))

Dir.glob(File.join(ROOT, ".gems", "ruby", "*", "gems", "*", "lib")).each do |gem_lib|
  $LOAD_PATH.unshift(gem_lib)
end

require "ftp_intake"
require File.join(ROOT, "script", "support", "scripted_ftp_server.rb")
require File.join(ROOT, "script", "support", "pair_transport.rb")

STATE_DIR = File.join(ROOT, "tmp", "intake-pair-check")
SEED_LEDGER = File.join(ROOT, "examples", "ftp_intake", "legacy_ledger.tsv")

def main
  reporter = FtpIntake::Reporter.new
  checks = FtpIntake::Checks.new(reporter)

  reporter.banner("传输集成核对：真实 ScriptedFtpServer 协议 × 真实 Net::FTP（UNIX socketpair 传输）")

  outcome = PairTransport.run_scenario(
    reporter: reporter,
    checks: checks,
    state_dir: STATE_DIR,
    seed_ledger_path: SEED_LEDGER
  )

  reporter.banner("pair 传输下的实际请求核对")
  outcome[:requests].each_with_index do |line, index|
    reporter.puts format("  %02d  %s", index + 1, line)
  end
  PairTransport.assert_request_log(checks, outcome[:requests])
  checks.check_true("服务器协议线程无致命错误", outcome[:fatal].nil?)
  checks.check_true("服务器控制线程已结束", !outcome[:thread_alive])

  ok = checks.summary
  report_path = File.join(ROOT, "tmp", "transport-pair-check-report.txt")
  reporter.write_report(report_path)
  reporter.puts "报告已写入: #{report_path}"
  ok
end

begin
  success = main
rescue StandardError => e
  warn "传输集成核对异常中止: #{e.class}: #{e.message}"
  warn e.backtrace.first(15).join("\n")
  success = false
end

exit(success ? 0 : 1)
