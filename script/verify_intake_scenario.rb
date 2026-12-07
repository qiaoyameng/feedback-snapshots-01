#!/usr/bin/env ruby
# frozen_string_literal: true

# GSB1109-PERSONAL-62844
#
# 旧 FTP 入仓器（NLST + 逐件读取）迁移到 Net::FTP::MLSD 全量对账的
# 端到端核对脚本（实际请求通道）。
#
# 默认优先启动真实的脚本化 FTP 服务器（真实 AF_INET TCP 控制连接 +
# 被动数据连接，script/support/scripted_ftp_server.rb），用仓库里未经
# 修改的 Net::FTP 发出实际请求，再由 FtpIntake::ScenarioRunner 跑完整
# 时间轴与同一个 Inventory#query 核对。
#
# 若运行环境禁止绑定回环 TCP（如本任务的代理沙箱），自动回退到
# UNIX socketpair 传输（script/support/pair_transport.rb）：服务器协议
# 处理与 Net::FTP 请求/解析/异常路径仍是真实代码，只是传输载体不同。
# 可用 FTP_INTAKE_TRANSPORT=tcp|pair 强制通道。
#
# 运行：
#   ruby script/verify_intake_scenario.rb
#   sh .feedback/ruby-env.sh ruby script/verify_intake_scenario.rb
# 退出码 0 = 全部核对通过；非 0 = 有断言失败。

ROOT = File.expand_path("..", __dir__)
$LOAD_PATH.unshift(File.join(ROOT, "lib"))

# 直接用系统 ruby 运行时，把仓库随附的 gem 依赖（net-protocol/time 等）加入加载路径。
Dir.glob(File.join(ROOT, ".gems", "ruby", "*", "gems", "*", "lib")).each do |gem_lib|
  $LOAD_PATH.unshift(gem_lib)
end

require "fileutils"
require "ftp_intake"
require File.join(ROOT, "script", "support", "scripted_ftp_server.rb")
require File.join(ROOT, "script", "support", "pair_transport.rb")

STATE_DIR = File.join(ROOT, "tmp", "ftp-intake-scenario")
SEED_LEDGER = File.join(ROOT, "examples", "ftp_intake", "legacy_ledger.tsv")

def build_server_exchanges
  FtpIntake::ScenarioScript.exchange_specs.map do |spec|
    ScriptedFtpServer::Exchange.new(**spec)
  end
end

def run_tcp_channel(reporter, checks)
  server = ScriptedFtpServer.new(build_server_exchanges)
  reporter.puts "真实 TCP 通道：脚本化 FTP 服务器 127.0.0.1:#{server.port}（TCP 控制 + 被动数据连接）"

  ftp = Net::FTP.new
  ftp.passive = true
  ftp.read_timeout = 15
  begin
    ftp.connect("127.0.0.1", server.port)
    ftp.login
    reporter.puts "Net::FTP 已登录（实际发送 USER/PASS/TYPE I）"

    runner = FtpIntake::ScenarioRunner.new(
      state_dir: STATE_DIR,
      seed_ledger_path: SEED_LEDGER,
      reporter: reporter,
      checks: checks
    )
    runner.run(ftp)

    reporter.banner("实际 FTP 请求核对（TCP 服务器收到的原始命令）")
    requests = server.request_log
    requests.each_with_index { |line, index| reporter.puts format("  %02d  %s", index + 1, line) }
    File.write(File.join(STATE_DIR, "ftp_requests.log"), requests.join("\n") + "\n")
    PairTransport.assert_request_log(checks, requests)
    checks.check_true("脚本服务器无线程致命错误", server.fatal.nil?)
    checks.check_eq("脚本队列全部按序消费", server.remaining_exchanges, 0)
    { channel: :tcp, requests: requests }
  ensure
    begin
      ftp.quit
    rescue StandardError
      nil
    end
    ftp&.close rescue nil
    server&.close
  end
end

def run_pair_channel(reporter, checks)
  reporter.puts "回退通道：UNIX socketpair 承载真实 ScriptedFtpServer 协议与真实 Net::FTP"
  outcome = PairTransport.run_scenario(
    reporter: reporter,
    checks: checks,
    state_dir: STATE_DIR,
    seed_ledger_path: SEED_LEDGER
  )

  reporter.banner("实际 FTP 请求核对（socketpair 服务器收到的原始命令）")
  outcome[:requests].each_with_index do |line, index|
    reporter.puts format("  %02d  %s", index + 1, line)
  end
  File.write(File.join(STATE_DIR, "ftp_requests.log"), outcome[:requests].join("\n") + "\n")
  PairTransport.assert_request_log(checks, outcome[:requests])
  checks.check_true("脚本服务器无线程致命错误", outcome[:fatal].nil?)
  checks.check_true("服务器控制线程已结束", !outcome[:thread_alive])
  { channel: :pair, requests: outcome[:requests] }
end

def run
  reporter = FtpIntake::Reporter.new
  checks = FtpIntake::Checks.new(reporter)

  transport = ENV["FTP_INTAKE_TRANSPORT"] || "auto"
  result =
    if transport == "pair"
      run_pair_channel(reporter, checks)
    else
      begin
        run_tcp_channel(reporter, checks)
      rescue Errno::EPERM, Errno::EACCES, Errno::ECONNREFUSED, Errno::ECONNRESET,
             SocketError, Net::FTPError => e
        if transport == "tcp"
          raise
        end
        reporter.puts "TCP 回环通道不可用（#{e.class}: #{e.message.to_s.strip}），自动回退 socketpair。"
        run_pair_channel(reporter, checks)
      end
    end

  reporter.puts "本次核对传输通道: #{result[:channel]}"

  ok = checks.summary
  report_path = File.join(STATE_DIR, "verification_report.txt")
  reporter.write_report(report_path)
  reporter.puts
  reporter.puts "完整核对报告已写入: #{report_path}"
  reporter.puts "请求日志: #{File.join(STATE_DIR, "ftp_requests.log")}"
  reporter.puts "证据流水: #{File.join(STATE_DIR, "evidence.jsonl")}"
  ok
end

begin
  success = run
rescue StandardError => e
  warn "验证脚本异常中止: #{e.class}: #{e.message}"
  warn e.backtrace.first(12).join("\n")
  success = false
end

exit(success ? 0 : 1)
