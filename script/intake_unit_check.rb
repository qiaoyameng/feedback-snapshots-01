#!/usr/bin/env ruby
# frozen_string_literal: true

# 无 socket 的逻辑核对：在不绑定任何 TCP 端口的环境里（例如本仓库的
# 受限沙箱），用 FakeScriptedFtp 注入与真实服务器相同的脚本交换，
# 但 MLSD 行仍交给仓库里真实的 Net::FTP#parse_mlsx_entry 解析，
# 场景时间轴/断言与 script/verify_intake_scenario.rb 共用
# FtpIntake::ScenarioRunner。
#
# 另外覆盖：老账转义往返、RETR 读取失败不改账、ScriptedFtpServer
# 控制连接的问候/登录/类型/QUIT 帧（经 UNIX socketpair）。
#
# 运行：ruby script/intake_unit_check.rb

require "fileutils"
require "socket"

ROOT = File.expand_path("..", __dir__)
$LOAD_PATH.unshift(File.join(ROOT, "lib"))

Dir.glob(File.join(ROOT, ".gems", "ruby", "*", "gems", "*", "lib")).each do |gem_lib|
  $LOAD_PATH.unshift(gem_lib)
end

require File.join(ROOT, "script", "support", "scripted_ftp_server.rb")
require "ftp_intake"

STATE_DIR = File.join(ROOT, "tmp", "intake-unit-check")
SEED_LEDGER = File.join(ROOT, "examples", "ftp_intake", "legacy_ledger.tsv")

# 进程内假 FTP：实现 ScenarioRunner 用到的三个请求面，
# MLSD 条目用真实 Net::FTP 的解析器从脚本行构造。
class FakeScriptedFtp
  def initialize(specs)
    @specs = specs.map(&:dup)
    @calls = []
    @parser = Net::FTP.new
  end

  attr_reader :calls

  def remaining
    @specs.size
  end

  def mlsd(dir)
    spec = shift_spec(:mlsd, dir)
    @calls << ["MLSD", dir]
    if spec[:abort]
      spec[:partial_lines].each { |line| @parser.send(:parse_mlsx_entry, line) }
      raise Net::FTPTempError, "426 Connection closed; transfer aborted.\r\n"
    end
    spec[:lines].map { |line| @parser.send(:parse_mlsx_entry, line) }
  end

  def nlst(dir)
    spec = shift_spec(:nlst, dir)
    @calls << ["NLST", dir]
    spec[:lines].dup
  end

  def retrbinary(command, _blocksize = 4096)
    verb, arg = command.split(" ", 2)
    spec = shift_spec(:retr, arg.to_s)
    @calls << [verb.upcase, arg.to_s]
    data = spec[:bytes].to_s
    offset = 0
    while offset < data.bytesize
      yield data.byteslice(offset, 4096).b
      offset += 4096
    end
  end

  private

  def shift_spec(kind, arg)
    index = @specs.index { |spec| spec[:kind] == kind && spec[:arg] == arg }
    raise "FakeScriptedFtp 脚本顺序不匹配：#{kind} #{arg.inspect}" if index.nil?
    @specs.delete_at(index)
  end
end

def run_scenario_checks(reporter, checks)
  fake = FakeScriptedFtp.new(FtpIntake::ScenarioScript.exchange_specs)
  runner = FtpIntake::ScenarioRunner.new(
    state_dir: STATE_DIR,
    seed_ledger_path: SEED_LEDGER,
    reporter: reporter,
    checks: checks
  )
  result = runner.run(fake)

  data_commands = fake.calls.map { |verb, arg| "#{verb} #{arg}" }
  checks.check_eq("假 FTP 收到的数据命令序列与脚本一致",
                  data_commands, FtpIntake::ScenarioScript::EXPECTED_DATA_COMMANDS)
  checks.check_eq("假 FTP 脚本队列全部消费", fake.remaining, 0)
  result
end

def run_ledger_unit_checks(reporter, checks)
  reporter.banner("补充核对 1：六字段老账的转义与往返")
  weird = FtpIntake::LedgerEntry.new(
    site: "S\tITE", dir: "A\nDIR", name: "x\\y", recv_no: 7,
    content: "第一行\n第二行\t带制表符\\反斜杠", tail_mark: "TAIL\t7"
  )
  ledger = FtpIntake::LegacyLedger.new([weird])
  text = ledger.to_s
  checks.check_eq("每行恰好六列（转义后）", text.lines.first.count("\t"), 5)
  reloaded = FtpIntake::LegacyLedger.parse(text)
  restored = reloaded.find("S\tITE", "A\nDIR", "x\\y")
  checks.check_true("特殊字符字段往返一致", restored && restored.content == weird.content &&
                                          restored.tail_mark == weird.tail_mark &&
                                          restored.recv_no == 7)

  seed = FtpIntake::LegacyLedger.load(SEED_LEDGER)
  checks.check_eq("种子老账可读且有两行", seed.entries.size, 2)
  checks.check_true("种子老账读入再写回逐字节一致",
                    FtpIntake::LegacyLedger.load(SEED_LEDGER).to_s == File.read(SEED_LEDGER))

  malformed = "S\tA\tx\tnotanumber\tc\tt\n"
  raised = false
  begin
    FtpIntake::LegacyLedger.parse(malformed)
  rescue FtpIntake::LedgerFormatError
    raised = true
  end
  checks.check_true("非法接收号触发 LedgerFormatError", raised)
end

def run_read_failure_check(reporter, checks)
  reporter.banner("补充核对 2：RETR 真正失败时旧规矩不改账")
  state_dir = File.join(ROOT, "tmp", "intake-read-failure")
  FileUtils.rm_rf(state_dir)
  FileUtils.mkdir_p(state_dir)
  ledger_path = File.join(state_dir, "ledger.tsv")
  FileUtils.cp(SEED_LEDGER, ledger_path)
  ledger = FtpIntake::LegacyLedger.load(ledger_path)
  journal = FtpIntake::EvidenceJournal.new(File.join(state_dir, "evidence.jsonl"))
  inventory = FtpIntake::Inventory.new(ledger: ledger, journal: journal, ledger_path: ledger_path)

  broken_ftp = Class.new do
    def nlst(_dir)
      ["x"]
    end

    def retrbinary(_command, _blocksize)
      raise Errno::ECONNRESET, "Connection reset by peer"
    end
  end.new

  importer = FtpIntake::NlstImporter.new(broken_ftp, inventory, ledger)
  result = importer.import_directory(site: FtpIntake::SCENARIO_SITE, dir: "A", step: "read-fail-A")
  outcome = result[:results].first
  checks.check_eq("读取失败结果标记 read_failed", outcome[:reason], "read_failed")
  row = ledger.find(FtpIntake::SCENARIO_SITE, "A", "x")
  checks.check_eq("读取失败后老账 A/x 接收号仍为 10", row.recv_no, 10)
  checks.check_eq("读取失败后老账内容不变", row.content,
                   FtpIntake::LegacyLedger.load(SEED_LEDGER).find(
                     FtpIntake::SCENARIO_SITE, "A", "x"
                   ).content)
  checks.check_true("证据流水记录 piece_read_failed",
                    journal.events.any? { |e| e["kind"] == "piece_read_failed" })
  checks.check_true("读取失败后账本文件未被改写（内容仍等于种子）",
                    File.read(ledger_path) == File.read(SEED_LEDGER))
end

def run_control_framing_smoke(reporter, checks)
  reporter.banner("补充核对 3：ScriptedFtpServer 控制帧（经 UNIX socketpair，无需 TCP 绑定）")
  client_end, server_end = Socket.pair(:UNIX, :STREAM, 0)
  server = ScriptedFtpServer.allocate
  server.instance_variable_set(:@exchanges, [])
  server.instance_variable_set(:@requests, [])
  server.instance_variable_set(:@mutex, Mutex.new)
  server.instance_variable_set(:@fatal, nil)
  thread = Thread.new { server.send(:handle_control, server_end) }

  begin
    greeting = client_end.gets
    checks.check_true("服务器先发 220 问候", greeting.to_s.start_with?("220"))
    client_end.write("USER anonymous\r\n")
    checks.check_true("USER 回 331", client_end.gets.start_with?("331"))
    client_end.write("PASS anonymous@\r\n")
    checks.check_true("PASS 回 230", client_end.gets.start_with?("230"))
    client_end.write("TYPE I\r\n")
    checks.check_true("TYPE I 回 200 Binary", client_end.gets.include?("Binary"))
    client_end.write("NOPE\r\n")
    checks.check_true("未知命令回 502", client_end.gets.start_with?("502"))
    client_end.write("QUIT\r\n")
    checks.check_true("QUIT 回 221", client_end.gets.start_with?("221"))
    thread.join(3)
    checks.check_true("控制处理线程正常结束", !thread.alive?)
    requests = server.instance_variable_get(:@requests)
    checks.check_eq("控制命令被完整记录",
                    requests, ["USER anonymous", "PASS anonymous@", "TYPE I", "NOPE", "QUIT"])
  ensure
    client_end.close rescue nil
    server_end.close rescue nil
  end
end

def run_cli_query_check(reporter, checks)
  reporter.banner("补充核对 4：落盘状态可由独立查询入口重建")
  journal_path = File.join(STATE_DIR, "evidence.jsonl")
  seed_path = File.join(STATE_DIR, "seed_ledger.tsv")
  checks.check_true("场景状态目录含证据流水", File.exist?(journal_path))
  rebuilt = FtpIntake::Inventory.rebuild(seed_ledger_path: seed_path, journal_path: journal_path)
  view_a = rebuilt.query(FtpIntake::SCENARIO_SITE, "A", "x")
  view_b = rebuilt.query(FtpIntake::SCENARIO_SITE, "B", "x")
  checks.check_eq("重建查询 A/x=present/22", [view_a.status, view_a.recv_no], [:present, 22])
  checks.check_eq("重建查询 B/x=present/24", [view_b.status, view_b.recv_no], [:present, 24])
end

def main
  reporter = FtpIntake::Reporter.new
  checks = FtpIntake::Checks.new(reporter)

  reporter.banner("GSB1109 场景逻辑核对（socket-free，真实 MLSD 解析器 + 同一 ScenarioRunner）")
  run_scenario_checks(reporter, checks)
  run_ledger_unit_checks(reporter, checks)
  run_read_failure_check(reporter, checks)
  run_control_framing_smoke(reporter, checks)
  run_cli_query_check(reporter, checks)

  ok = checks.summary
  report_path = File.join(ROOT, "tmp", "intake-unit-check-report.txt")
  reporter.write_report(report_path)
  reporter.puts "报告已写入: #{report_path}"
  ok
end

begin
  success = main
rescue StandardError => e
  warn "单元核对异常中止: #{e.class}: #{e.message}"
  warn e.backtrace.first(15).join("\n")
  success = false
end

exit(success ? 0 : 1)
