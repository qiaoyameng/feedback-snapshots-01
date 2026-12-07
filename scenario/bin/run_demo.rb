#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end demo for GSB1109-PERSONAL-62848.
#
# Orchestrates the full scenario against the repository's real Net::FTP:
#   1. build the FTP root at the v1 stage (two complete daily reports, the
#      split station-day D2 across two files, and v1 covering D2+D3);
#   2. run the reconciliation as of v1 and persist the applied state;
#   3. publish v2, which withdraws D3 (new completed version members drop it);
#   4. run the current reconciliation, detect the withdrawal, revert D3 to
#      the preserved original daily report with its attribution;
#   5. render scenario/REPORT.md, work/read_plan_current.json,
#      work/result_current.json and work/current_daily_stats.csv.
#
# The default loopback transport executes the real Net::FTP protocol over
# AF_UNIX socket pairs (the sandbox forbids TCP bind/connect). Use
# --transport tcp on a normal machine to drive scenario/bin/ftp_fixture_server.rb.

require "socket"
require "fileutils"
require "csv"
require "rbconfig"

repo_lib = File.expand_path("../../lib", __dir__)
$LOAD_PATH.unshift(repo_lib) unless $LOAD_PATH.include?(repo_lib)

require_relative "../lib/gsb_recon/dataset"
require_relative "../lib/gsb_recon/ftp_server"
require_relative "../lib/gsb_recon/loopback"
require_relative "../lib/gsb_recon/reconciler"
require_relative "../lib/gsb_recon/report"

scenario_dir = File.expand_path("..", __dir__)

options = { transport: "loopback", port: GsbRecon::Dataset::CONTROL_PORT }
while ARGV.first&.start_with?("--")
  option = ARGV.shift
  case option
  when "--transport" then options[:transport] = ARGV.shift
  when "--port" then options[:port] = ARGV.shift.to_i
  when "--root" then options[:root] = File.expand_path(ARGV.shift)
  when "--help", "-h"
    puts "usage: ruby -Ilib scenario/bin/run_demo.rb [--transport loopback|tcp] [--port 2121] [--root DIR]"
    exit 0
  else
    warn "unknown option: #{option}"
    exit 1
  end
end

root = options[:root] || File.join(scenario_dir, "ftp_root")
work = File.join(scenario_dir, "work")
phase1_dir = File.join(work, "phase1")
FileUtils.mkdir_p(phase1_dir)
state_path = File.join(work, "state.json")
File.delete(state_path) if File.file?(state_path)

def run_loopback_phase(root, phase, paths)
  require "net/ftp"
  hub = GsbRecon::Loopback::Hub.new
  client_control, server_control = Socket.pair(:UNIX, :STREAM)

  server_thread = Thread.new do
    GsbRecon::FtpServer::Session.new(root).serve(
      server_control, data_factory: GsbRecon::Loopback::DataFactory.new(hub)
    )
  rescue StandardError => e
    warn "[ftp-server:#{phase}] #{e.class}: #{e.message}"
    warn e.backtrace.first(10).join("\n")
  end

  GsbRecon::Loopback::NetFtpPatch.apply!(client_control, hub)

  transcript = File.open(paths[:transcript], "w")
  ftp = Net::FTP.new
  ftp.debug_mode = true
  ftp.debug_output = transcript
  ftp.connect("127.0.0.1", GsbRecon::Loopback::CONTROL_PORT)
  ftp.login("gsb-demo", "demo-pass@example.local")

  reconciler = GsbRecon::Reconciler.new(
    ftp,
    phase: phase,
    state_path: paths[:state],
    plan_path: paths[:plan],
    result_path: paths[:result],
    transport: "real Net::FTP 0.3.9 over AF_UNIX loopback pair"
  )
  result = reconciler.run
  ftp.close
  transcript.close
  server_thread.join(5)
  server_thread.kill if server_thread.alive?
  result
ensure
  transcript&.close rescue nil
end

def run_tcp_phase(root, phase, port, paths, server_pid)
  require "net/ftp"
  transcript = File.open(paths[:transcript], "w")
  ftp = Net::FTP.new("127.0.0.1", port: port, passive: true)
  ftp.debug_mode = true
  ftp.debug_output = transcript
  ftp.login("gsb-demo", "demo-pass@example.local")
  reconciler = GsbRecon::Reconciler.new(
    ftp,
    phase: phase,
    state_path: paths[:state],
    plan_path: paths[:plan],
    result_path: paths[:result],
    transport: "real Net::FTP 0.3.9 over TCP loopback"
  )
  result = reconciler.run
  ftp.close
  transcript.close
  result
ensure
  transcript&.close rescue nil
end

def start_tcp_server(root, port)
  server_script = File.join(__dir__, "ftp_fixture_server.rb")
  log = File.join(scenario_dir, "work", "tcp_ftp_server.log")
  pid = Process.spawn(RbConfig.ruby, server_script, "--root", root, "--port", port.to_s,
                     out: log, err: [:child, :out])
  40.times do
    begin
      socket = TCPSocket.new("127.0.0.1", port)
      socket.close
      return pid
    rescue StandardError
      sleep 0.25
    end
  end
  warn "TCP FTP server did not become ready on port #{port}; see #{log}"
  pid
end

builder = GsbRecon::FixtureBuilder.new(root)
builder.build_v1!
puts "[demo] fixture built at v1 stage: #{root}"

tcp_pid = nil
if options[:transport] == "tcp"
  FileUtils.mkdir_p(work)
  tcp_pid = start_tcp_server(root, options[:port])
end

begin
  phase1_paths = {
    state: state_path,
    plan: File.join(phase1_dir, "read_plan.json"),
    result: File.join(phase1_dir, "result.json"),
    transcript: File.join(phase1_dir, "ftp_transcript.log")
  }
  phase1 = if options[:transport] == "tcp"
             run_tcp_phase(root, "baseline_v1", options[:port], phase1_paths, tcp_pid)
           else
             run_loopback_phase(root, "baseline_v1", phase1_paths)
           end
  puts "[demo] phase1 (v1) done: #{phase1[:read_plan].size} plan steps; totals #{phase1[:grand_totals]}"

  builder.publish_v2!
  puts "[demo] v2 published with withdrawal of #{GsbRecon::Dataset::WEEKLY_D3}"

  phase2_paths = {
    state: state_path,
    plan: File.join(work, "read_plan_current.json"),
    result: File.join(work, "result_current.json"),
    transcript: File.join(work, "ftp_transcript_current.log")
  }
  phase2 = if options[:transport] == "tcp"
             run_tcp_phase(root, "current_v2", options[:port], phase2_paths, tcp_pid)
           else
             run_loopback_phase(root, "current_v2", phase2_paths)
           end
  puts "[demo] phase2 (current v2) done: #{phase2[:read_plan].size} plan steps; totals #{phase2[:grand_totals]}"
  if phase2[:withdrawal]
    puts "[demo] withdrawal detected: #{phase2[:withdrawal][:removed_dates].join(", ")}"
    phase2[:withdrawal][:reversions].each do |reversion|
      puts "[demo]   revert #{reversion[:date]} -> #{reversion[:restored_daily][:path]} continuity=#{reversion[:continuity_check][:matches]}"
    end
  end
  phase2[:warnings].each { |warning| warn "[demo][warning] #{warning}" }
ensure
  if tcp_pid
    Process.kill("TERM", tcp_pid) rescue nil
    Process.wait(tcp_pid) rescue nil
  end
end

inventory_files = Dir.glob(File.join(root, "**", "*")).select { |path| File.file?(path) }.sort.map do |path|
  relative = path.sub(root + File::SEPARATOR, "")
  { path: relative, size: File.size(path), sha256: Digest::SHA256.hexdigest(File.binread(path)) }
end
inventory = { root: root, files: inventory_files }

csv_path = File.join(work, "current_daily_stats.csv")
CSV.open(csv_path, "w", headers: true, write_headers: true) do |csv|
  csv << %w[date source station station_name records kwh]
  phase2[:stats].each do |row|
    csv << [row[:date], row[:source], row[:station], row[:station_name], row[:records], row[:kwh]]
  end
end

transport_label = options[:transport] == "tcp" ? "TCP 回环（`scenario/bin/ftp_fixture_server.rb`）" : "进程内 AF_UNIX 配对回环（真实 Net::FTP 协议栈，沙箱禁 TCP 绑定）"
report = GsbRecon::Report.render(
  phase1: phase1,
  phase2: phase2,
  inventory: inventory,
  generated_at: Time.now.strftime("%Y-%m-%d %H:%M:%S %z"),
  transport_label: transport_label
)
report_path = File.join(scenario_dir, "REPORT.md")
File.write(report_path, report)

puts ""
puts "=== Current daily statistics (v2) ==="
puts "date        source              station  records  kwh"
phase2[:stats].each do |row|
  puts format("%<date>s  %<source>-18s  %<station>s %<name>-4s  %<records>6d  %<kwh>6d",
              date: row[:date], source: row[:source], station: row[:station],
              name: row[:station_name], records: row[:records], kwh: row[:kwh])
end
puts ""
phase2[:daily_totals].each { |date, totals| puts "#{date}  totals records=#{totals[:records]} kwh=#{totals[:kwh]}" }
puts "GRAND totals records=#{phase2[:grand_totals][:records]} kwh=#{phase2[:grand_totals][:kwh]}"
puts ""
puts "Report: #{report_path}"
puts "Plan:   #{File.join(work, "read_plan_current.json")}"
puts "Result: #{File.join(work, "result_current.json")}"
puts "CSV:    #{csv_path}"
