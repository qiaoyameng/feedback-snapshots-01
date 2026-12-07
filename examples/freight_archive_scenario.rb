#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end executable version of the freight archive scenario described in
# the task: a two-level (quarter -> partition) tiny FTP tree with
#
#   * MLSD on the new-style directories and NLST-only legacy partition,
#   * a top-level alias (`east-alias`) re-listing the east partition,
#   * a west listing that returns 226 but omits summary.csv in pass one,
#   * an empty partition,
#   * a north partition whose directory is missing on entry during pass one
#     and restored before pass two,
#   * same-named `freight.csv` data in several partitions with distinct
#     contents,
#   * persistent partition receipts and a second run that records the
#     re-read quarter level while keeping delivered files on the same receipt.
#
# Run:
#   ruby examples/freight_archive_scenario.rb
#
# It boots a scripted loopback FTP server (real Net::FTP stack).  In a
# sandbox where loopback bind is denied it falls back to the in-process
# FakeFtp double so the orchestration scenario still runs.

require "pathname"
require "fileutils"

ROOT_DIR = Pathname.new(__dir__).parent
$LOAD_PATH.unshift(ROOT_DIR.join("lib").to_s)
$LOAD_PATH.unshift(ROOT_DIR.join("test", "lib").to_s)

require "net/ftp"
require "json"
require "tmpdir"
require "freight_archive_scenario"
require "freight_archive_scenario_server"

include FreightArchiveScenario

def section(title)
  puts
  puts "=== #{title} ==="
end

def show_scans(report)
  report.scans.each do |scan|
    flags = []
    flags << "REREAD(#{scan.reread_reason})" if scan.reread
    missing = scan.missing_entries.empty? ? "" : " missing=#{scan.missing_entries.inspect}"
    puts format(
      "  %-8s %-13s %-42s -> %-11s mode=%-5s%s %s",
      scan.level, scan.via, scan.requested_path, scan.status,
      scan.listing_mode || "-", missing, flags.join(" ")
    )
  end
end

def assert!(condition, message)
  unless condition
    warn "SCENARIO FAILED: #{message}"
    exit 1
  end
  puts "  ok - #{message}"
end

local_root = Dir.mktmpdir("freight-archive-demo-")
puts "local archive root: #{local_root}"

server = nil
transport = "real Net::FTP + scripted server"
begin
  server = FreightArchiveScenarioServer.new(phase: 1)
  puts "scripted FTP server listening on 127.0.0.1:#{server.port}"
rescue Errno::EPERM, Errno::EACCES, SocketError => error
  transport = "in-process FakeFtp (loopback bind unavailable: #{error.class})"
  puts "WARNING: #{transport}"
end

def run_pass(phase, server, local_root)
  if server
    FreightArchive::Archiver.new(
      host: "127.0.0.1", port: server.port,
      local_root: local_root, root: ROOT
    ).run
  else
    fake = FreightArchiveFakeFtp.new(phase: phase)
    FreightArchive::Archiver.new(
      ftp: fake, local_root: local_root, root: ROOT
    ).run
  end
end

begin
  section("Pass 1 - first archive run")
  report1 = run_pass(1, server, local_root)
  show_scans(report1)
  puts "status counts: #{report1.status_counts.inspect}"

  assert!(report1.empty_directories.map(&:requested_path) == [EMPTY],
          "empty directory has independent status")
  assert!(report1.fallback_directories.map(&:requested_path) == [LEGACY],
          "NLST-only legacy directory is recorded as fallback")
  west1 = report1.incomplete_directories.find { |s| s.requested_path == WEST }
  assert!(west1 && west1.missing_entries == ["summary.csv"],
          "normal 226 partial list is flagged incomplete with missing entry")
  assert!(report1.missing_directories.map(&:requested_path) == [NORTH],
          "halfway-missing north directory is recorded missing")
  east1 = report1.partitions["2026Q1/east"]
  assert!(east1.canonical_path == EAST, "alias resolves to canonical east path")
  assert!(east1.receipt.real_version == EAST_VERSION,
          "coverage follows the real partition version")
  assert!(east1.routes.map { |r| r["requested_path"] }.include?(EAST_ALIAS),
          "both entry routes are recorded on the east settlement")
  assert!(File.read(File.join(local_root, "2026Q1/east/freight.csv")) == EAST_FREIGHT,
          "same-named east freight.csv is stored under its partition")
  assert!(File.read(File.join(local_root, "2026Q1/west/freight.csv")) == WEST_FREIGHT,
          "same-named west freight.csv keeps distinct content")
  assert!(!File.exist?(File.join(local_root, "2026Q1/west/summary.csv")),
          "missing west entry is not delivered in pass one")
  assert!(!report1.complete_coverage?, "pass one does not settle full coverage")

  section("Repair scenario: north restored, west listing complete")
  server&.set_phase!(2)

  section("Pass 2 - second archive run")
  report2 = run_pass(2, server, local_root)
  show_scans(report2)
  puts "status counts: #{report2.status_counts.inspect}"
  puts "re-reads: #{report2.rereads.map { |r| [r.level, r.path, r.reason] }.inspect}"

  quarter_reread = report2.rereads.find do |r|
    r.level == FreightArchive::LEVEL_QUARTER && r.path == QUARTER_PATH
  end
  assert!(!quarter_reread.nil?, "the re-read quarter level is locatable")
  assert!(report2.reread_levels.include?("partition"),
          "affected partition levels are also re-read")
  assert!(report2.complete_coverage?, "pass two settles the whole verified manifest")
  assert!(File.read(File.join(local_root, "2026Q1/west/summary.csv")) == WEST_SUMMARY,
          "previously missing west summary.csv is delivered on re-read")
  assert!(File.read(File.join(local_root, "2026Q1/north/freight.csv")) == NORTH_FREIGHT,
          "restored north partition is delivered")

  east_receipt_path = FreightArchive::Receipt.path_for(
    File.join(local_root, ".freight-archive/receipts"), "2026Q1/east"
  )
  east_receipt = JSON.parse(File.read(east_receipt_path))
  assert!(east_receipt["run_numbers"] == [1, 2],
          "east receipt persists across both runs at the same path")
  assert!(east_receipt["files"]["freight.csv"]["deliveries"].any? do |d|
    d["run"] == 1 && d["status"] == "delivered"
  end, "run-one delivered east file stays on the same partition receipt")
  assert!(east_receipt["files"]["freight.csv"]["deliveries"].any? do |d|
    d["run"] == 2 && d["status"] == "cached"
  end, "complete east file is verified as cached on pass two")
  assert!(
    Dir.glob(File.join(local_root, ".freight-archive/receipts", "*east*.json")).map { |p| File.basename(p) } ==
      ["2026Q1__east.json"],
    "alias never forks a second east receipt"
  )

  section("Partition receipts")
  Dir.glob(File.join(local_root, ".freight-archive/receipts/*.json")).sort.each do |path|
    receipt = JSON.parse(File.read(path))
    puts format(
      "  %-24s version=%-14s runs=%s files=%s routes=%d",
      File.basename(path), receipt["real_version"].to_s,
      receipt["run_numbers"].inspect, receipt["files"].keys.inspect,
      receipt["routes"].size
    )
  end
  puts "run ledgers: #{Dir.glob(File.join(local_root, '.freight-archive/runs/*.json')).map { |p| File.basename(p) }.inspect}"

  puts
  puts "SCENARIO OK (#{transport})"
ensure
  server&.close
  FileUtils.remove_entry(local_root) if local_root && Dir.exist?(local_root)
end
