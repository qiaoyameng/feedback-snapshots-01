# frozen_string_literal: true

require "net/ftp"
require "test/unit"
require "tmpdir"
require "fileutils"
require "json"
require "ostruct"
require "freight_archive_scenario"
require "freight_archive_scenario_server"

# Fake whose quarter directory refuses CWD, exercising the branch that
# records manifest partitions as missing without aborting the whole run.
class MissingQuarterFake < FreightArchiveFakeFtp
  def chdir(path)
    if path == FreightArchiveScenario::QUARTER_PATH
      raise Net::FTPPermError, "550 quarter directory unavailable.\r\n"
    end
    super
  end
end

# Socket-free two-pass narrative against FreightArchiveFakeFtp.  This is the
# executable specification of the quarter/partition freight archiving
# scenario: independent statuses, alias de-duplication onto one receipt,
# same-named data, the halfway-missing directory, and the second-run
# re-read level.
class FreightArchiveNarrativeTest < Test::Unit::TestCase
  include FreightArchiveScenario

  def setup
    @local_root = Dir.mktmpdir("freight-archive-narrative-")
  end

  def teardown
    FileUtils.remove_entry(@local_root) if @local_root && Dir.exist?(@local_root)
  end

  def run_pass(phase)
    fake = FreightArchiveFakeFtp.new(phase: phase)
    report = FreightArchive::Archiver.new(
      ftp: fake,
      local_root: @local_root,
      root: ROOT
    ).run
    [fake, report]
  end

  def receipt_dir
    File.join(@local_root, ".freight-archive", "receipts")
  end

  def receipt_path(key)
    FreightArchive::Receipt.path_for(receipt_dir, key)
  end

  def read_receipt(key)
    JSON.parse(File.read(receipt_path(key)))
  end

  def test_first_pass_has_independent_statuses_for_empty_fallback_partial_and_missing
    fake1, report = run_pass(1)

    assert_equal(
      [EMPTY],
      report.empty_directories.map(&:requested_path)
    )
    empty_scan = report.empty_directories.first
    assert_equal(FreightArchive::STATUS_EMPTY, empty_scan.status)
    assert_equal("mlsd", empty_scan.listing_mode)
    assert_equal([], empty_scan.entries)

    assert_equal(
      [LEGACY],
      report.fallback_directories.map(&:requested_path)
    )
    legacy_scan = report.fallback_directories.first
    assert_equal(FreightArchive::STATUS_FALLBACK, legacy_scan.status)
    assert_equal("nlst", legacy_scan.listing_mode)
    assert_match(/MLSD/, legacy_scan.fallback_reason.to_s)
    assert_equal(%w[VERSION freight.csv], legacy_scan.entries.map(&:name))

    assert_equal(
      [WEST],
      report.incomplete_directories.map(&:requested_path)
    )
    west_scan = report.incomplete_directories.first
    assert_equal(FreightArchive::STATUS_INCOMPLETE, west_scan.status)
    assert_equal(["summary.csv"], west_scan.missing_entries)
    assert_equal("mlsd", west_scan.listing_mode)
    assert(west_scan.read_completed) # 226 returned, but manifest gap remains

    assert_equal(
      [NORTH],
      report.missing_directories.map(&:requested_path)
    )
    north_scan = report.missing_directories.first
    assert_equal(FreightArchive::STATUS_MISSING, north_scan.status)
    assert_match(/550/, north_scan.error)

    # The ordinary new-style MLSD partition is complete.
    east_scans = report.scans.select { |s| s.key == "2026Q1/east" }
    assert(east_scans.any? { |s| s.via == "canonical" && s.complete? })
    assert(east_scans.any? { |s| s.via == "alias" && s.complete? })

    # Single-file download API is the only transfer mechanism used.
    retr_calls = fake1.commands.select { |command, _arg| command == "RETR" }
    assert(retr_calls.any? { |_c, arg| arg == "#{EAST}/freight.csv" })
    assert(retr_calls.any? { |_c, arg| arg == "#{LEGACY}/freight.csv" })

    # Run 1 cannot settle full coverage: west is partial and north is gone.
    assert_false(report.complete_coverage?)
    assert_includes(report.coverage["unresolved"], "2026Q1/west")
    assert_includes(report.coverage["unresolved"], "2026Q1/north")
  end

  def test_alias_entry_settles_on_the_real_partition_receipt_with_real_version
    _fake1, report = run_pass(1)

    east = report.partitions["2026Q1/east"]
    assert_not_nil(east)
    assert_equal(EAST, east.canonical_path)
    assert_equal("east-real-v7", east.receipt.real_version)
    assert_equal("2026Q1/east", east.receipt.key)

    route_paths = east.routes.map { |route| route["requested_path"] }
    assert_includes(route_paths, EAST)
    assert_includes(route_paths, EAST_ALIAS)

    # Exactly one receipt per canonical partition; the alias never gets its
    # own receipt file.
    receipt_names = Dir.glob(File.join(receipt_dir, "*.json")).map { |p| File.basename(p) }.sort
    assert_equal(
      ["2026Q1__east.json", "2026Q1__empty.json", "2026Q1__legacy.json",
       "2026Q1__north.json", "2026Q1__west.json"],
      receipt_names
    )
    assert_nil(Dir.glob(File.join(receipt_dir, "*alias*")).first)

    east_receipt = read_receipt("2026Q1/east")
    assert_equal("east-real-v7", east_receipt["real_version"])
    assert_equal(EAST, east_receipt["canonical_path"])
    assert_equal(
      [EAST, EAST_ALIAS].sort,
      east_receipt["routes"].map { |r| r["path"] }.sort
    )
    assert_equal(["VERSION", "freight.csv"].sort, east_receipt["files"].keys.sort)
    freight_record = east_receipt["files"]["freight.csv"]
    assert_equal("delivered", freight_record["status"])
    assert_equal(FreightArchiveScenario.sha256(EAST_FREIGHT), freight_record["sha256"])
  end

  def test_same_named_data_stays_partition_scoped_on_disk
    run_pass(1)

    assert_equal(EAST_FREIGHT, File.read(File.join(@local_root, "2026Q1/east/freight.csv")))
    assert_equal(WEST_FREIGHT, File.read(File.join(@local_root, "2026Q1/west/freight.csv")))
    assert_equal(LEGACY_FREIGHT, File.read(File.join(@local_root, "2026Q1/legacy/freight.csv")))
    assert_equal(EAST_VERSION.strip, File.read(File.join(@local_root, "2026Q1/east/VERSION")).strip)

    # The partial west list only delivered the entries it actually returned.
    assert(File.exist?(File.join(@local_root, "2026Q1/west/freight.csv")))
    assert_false(File.exist?(File.join(@local_root, "2026Q1/west/summary.csv")))
    # The missing north directory delivered nothing.
    assert_false(File.exist?(File.join(@local_root, "2026Q1/north/freight.csv")))
  end

  def test_second_pass_locates_reread_level_and_keeps_files_on_same_receipt
    fake1, report1 = run_pass(1)
    assert_equal(1, report1.run_number)
    assert(File.exist?(File.join(@local_root, ".freight-archive/runs/run-0001.json")))

    east_freight_downloads_pass1 = fake1.downloads.count do |remote, local|
      remote == "#{EAST}/freight.csv" && !local.nil?
    end
    assert_equal(1, east_freight_downloads_pass1)

    # Scenario is repaired: north directory is back and west lists fully.
    fake2, report2 = run_pass(2)
    assert_equal(2, report2.run_number)

    # The re-read level is explicitly locatable: the quarter level was
    # re-listed to reconcile the missing partition, and the two affected
    # partition levels were re-read as well.
    quarter_reread = report2.rereads.find do |r|
      r.level == FreightArchive::LEVEL_QUARTER && r.path == QUARTER_PATH
    end
    assert_not_nil(quarter_reread, "expected a quarter-level re-read record")
    assert_match(/reconcile/, quarter_reread.reason)
    assert_includes(report2.reread_levels, FreightArchive::LEVEL_QUARTER)
    assert_includes(report2.rereads.map(&:path), NORTH)
    assert_includes(report2.rereads.map(&:path), WEST)
    north_reread = report2.rereads.find { |r| r.path == NORTH }
    assert_equal(FreightArchive::STATUS_MISSING, north_reread.previous_status)
    west_reread = report2.rereads.find { |r| r.path == WEST }
    assert_equal(FreightArchive::STATUS_INCOMPLETE, west_reread.previous_status)

    # Second completion settles the whole verified manifest.
    assert(report2.complete_coverage?)
    assert_equal([], report2.incomplete_directories.map(&:requested_path))
    assert_equal([], report2.missing_directories.map(&:requested_path))
    assert_equal(FreightArchive::STATUS_COMPLETE, report2.partitions["2026Q1/west"].status)
    assert_equal(FreightArchive::STATUS_COMPLETE, report2.partitions["2026Q1/north"].status)

    # Newly visible data is delivered through the same partition layout.
    assert_equal(WEST_SUMMARY, File.read(File.join(@local_root, "2026Q1/west/summary.csv")))
    assert_equal(NORTH_FREIGHT, File.read(File.join(@local_root, "2026Q1/north/freight.csv")))

    # Already fully delivered east files remain on the SAME receipt file,
    # with the run-1 delivery intact and run-2 verified as cached.
    east_receipt_file = receipt_path("2026Q1/east")
    assert(File.exist?(east_receipt_file))
    east_receipt = read_receipt("2026Q1/east")
    assert_equal([1, 2], east_receipt["run_numbers"])
    freight_record = east_receipt["files"]["freight.csv"]
    assert(freight_record["deliveries"].any? do |d|
      d["run"] == 1 && d["status"] == "delivered"
    end)
    assert(freight_record["deliveries"].any? do |d|
      d["run"] == 2 && d["status"] == "cached"
    end)
    # No second download of the complete east file on pass two.
    east_freight_downloads_pass2 = fake2.downloads.count do |remote, local|
      remote == "#{EAST}/freight.csv" && !local.nil?
    end
    assert_equal(0, east_freight_downloads_pass2)
    # Still exactly one east receipt (alias never forks a receipt).
    assert_equal(
      ["2026Q1__east.json"],
      Dir.glob(File.join(receipt_dir, "*east*.json")).map { |p| File.basename(p) }
    )
    # Same-named data still has distinct, correct contents after pass two.
    assert_equal(EAST_FREIGHT, File.read(File.join(@local_root, "2026Q1/east/freight.csv")))
    assert_equal(WEST_FREIGHT, File.read(File.join(@local_root, "2026Q1/west/freight.csv")))
    assert(File.exist?(File.join(@local_root, ".freight-archive/runs/run-0002.json")))
  end

  def test_convenience_entry_point_and_ftp_namespace_alias
    fake = FreightArchiveFakeFtp.new(phase: 1)
    report = FreightArchive.run(ftp: fake, local_root: @local_root, root: ROOT)
    assert_equal(FreightArchive::Archiver, FreightArchive::Archiver.new(
      ftp: fake, local_root: @local_root, root: ROOT
    ).class)
    assert_equal(1, report.run_number)
    assert(Net::FTP.const_defined?(:FreightArchive))
    assert_equal(FreightArchive, Net::FTP::FreightArchive)
    assert(Net::FTP.instance_methods.include?(:freight_archive))
    assert(Net::FTP.instance_methods.include?(:archive_freight))
  end

  def test_archiver_requires_a_client_or_host
    assert_raise(FreightArchive::ConfigurationError) do
      FreightArchive::Archiver.new(local_root: @local_root).run
    end
  end

  def test_failed_quarter_entry_records_manifest_partitions_and_alias_can_rescue
    fake = MissingQuarterFake.new(phase: 1)
    report = FreightArchive::Archiver.new(
      ftp: fake, local_root: @local_root, root: ROOT
    ).run

    quarter_scan = report.scans.find do |s|
      s.level == FreightArchive::LEVEL_QUARTER && s.requested_path == QUARTER_PATH
    end
    assert_equal(FreightArchive::STATUS_MISSING, quarter_scan.status)

    missing_keys = report.missing_directories.map(&:key)
    assert_includes(missing_keys, "2026Q1/west")
    assert_includes(missing_keys, "2026Q1/north")
    assert_includes(missing_keys, "2026Q1/east")

    # The root alias is a real second entry that still reaches east, so the
    # east partition is settled by an actually-entered route even though the
    # quarter level itself could not be entered.
    east = report.partitions["2026Q1/east"]
    assert(east.settled?)
    alias_scan = report.scans.find { |s| s.requested_path == EAST_ALIAS }
    assert_equal(FreightArchive::STATUS_COMPLETE, alias_scan.status)
    assert_equal(EAST_FREIGHT, File.read(File.join(@local_root, "2026Q1/east/freight.csv")))

    # Every manifest partition still got a receipt row.
    assert(File.exist?(receipt_path("2026Q1/west")))
    assert(File.exist?(receipt_path("2026Q1/north")))
  end
end

# Focused unit tests for listing status classification and receipt persistence.
class FreightArchiveListingUnitTest < Test::Unit::TestCase
  def mlsd_entry(name, type: "file", size: 1)
    Net::FTP::MLSxEntry.new({ "type" => type, "size" => size, "perm" => "r" }, name)
  end

  def test_mlsd_full_listing_is_complete
    client = Object.new
    def client.mlsd
      [Net::FTP::MLSxEntry.new({ "type" => "file", "size" => 3 }, "a.csv")]
    end
    def client.nlst
      raise "NLST must not be used when MLSD succeeds"
    end
    outcome = FreightArchive::ListingInspector.fetch(client)
    assert_equal("mlsd", outcome.mode)
    assert(outcome.read_completed)
    status, missing = FreightArchive::ListingInspector.classify(outcome, ["a.csv"])
    assert_equal(FreightArchive::STATUS_COMPLETE, status)
    assert_equal([], missing)
  end

  def test_mlsd_unsupported_falls_back_to_nlst_with_independent_status
    client = Object.new
    def client.mlsd
      raise Net::FTPPermError, "500 MLSD command not understood.\r\n"
    end
    def client.nlst
      ["a.csv", "b.csv"]
    end
    outcome = FreightArchive::ListingInspector.fetch(client)
    assert_equal("nlst", outcome.mode)
    assert(outcome.read_completed)
    assert_match(/MLSD unavailable/, outcome.fallback_reason)
    status, _missing = FreightArchive::ListingInspector.classify(outcome, ["a.csv", "b.csv"])
    assert_equal(FreightArchive::STATUS_FALLBACK, status)
  end

  def test_empty_listing_is_its_own_status
    client = Object.new
    def client.mlsd; []; end
    def client.nlst; raise "no nlst"; end
    outcome = FreightArchive::ListingInspector.fetch(client)
    status, missing = FreightArchive::ListingInspector.classify(outcome, [])
    assert_equal(FreightArchive::STATUS_EMPTY, status)
    assert_equal([], missing)
  end

  def test_normal_226_partial_listing_is_incomplete_against_manifest
    client = Object.new
    def client.mlsd
      [Net::FTP::MLSxEntry.new({ "type" => "file", "size" => 10 }, "freight.csv")]
    end
    def client.nlst; raise "no nlst"; end
    outcome = FreightArchive::ListingInspector.fetch(client)
    # The transport read ended cleanly (226), but the verified manifest
    # expects summary.csv as well: the list is only partial.
    status, missing = FreightArchive::ListingInspector.classify(
      outcome, ["freight.csv", "summary.csv"]
    )
    assert_equal(FreightArchive::STATUS_INCOMPLETE, status)
    assert_equal(["summary.csv"], missing)
  end

  def test_listing_that_never_reads_to_end_is_incomplete
    client = Object.new
    def client.mlsd
      raise EOFError, "data connection closed mid-listing"
    end
    def client.nlst
      raise Net::FTPError, "data connection reset"
    end
    outcome = FreightArchive::ListingInspector.fetch(client)
    assert_false(outcome.read_completed)
    status, _missing = FreightArchive::ListingInspector.classify(outcome, ["a.csv"])
    assert_equal(FreightArchive::STATUS_INCOMPLETE, status)
  end

  def test_receipt_round_trip_is_atomic_and_keyed_by_canonical_partition
    Dir.mktmpdir("freight-receipt-") do |dir|
      receipt = FreightArchive::Receipt.new("2026Q1/east", quarter: "2026Q1", partition: "east")
      receipt.canonical_path = "/archive/2026Q1/east"
      receipt.real_version = "v9"
      receipt.add_route("/archive/east-alias", via: "alias")
      receipt.record_run(1)
      receipt.confirm_delivery("freight.csv", size: 12, sha256: "abc",
                               version: "v9", local_path: "2026Q1/east/freight.csv",
                               run_number: 1)
      path = FreightArchive::Receipt.path_for(dir, "2026Q1/east")
      receipt.save(path)

      loaded = FreightArchive::Receipt.load(path)
      assert_equal("2026Q1/east", loaded.key)
      assert_equal("v9", loaded.real_version)
      assert_equal([1], loaded.run_numbers)
      assert_equal("abc", loaded.files["freight.csv"]["sha256"])
      assert_equal("/archive/east-alias", loaded.routes.first["path"])
      assert_equal("2026Q1__east.json", File.basename(path))
    end
  end
end

# End-to-end coverage through the REAL Net::FTP stack and a scripted FTP
# server (MLSD parsing, passive data connections, getbinaryfile).  Binds a
# loopback TCP port; environments that forbid bind omit these tests.
class FreightArchiveScenarioServerTest < Test::Unit::TestCase
  include FreightArchiveScenario

  def setup
    @local_root = Dir.mktmpdir("freight-archive-server-")
    begin
      @server = FreightArchiveScenarioServer.new(phase: 1)
      @bind_error = nil
    rescue Errno::EPERM, Errno::EACCES, SocketError => error
      @server = nil
      @bind_error = error
    end
  end

  def teardown
    @server&.close
    FileUtils.remove_entry(@local_root) if @local_root && Dir.exist?(@local_root)
  end

  def test_two_real_ftp_passes_cover_scenario_and_preserve_receipt
    omit("loopback TCP bind unavailable in this environment: #{@bind_error.class}") if @bind_error

    report1 = FreightArchive::Archiver.new(
      host: "127.0.0.1", port: @server.port,
      local_root: @local_root, root: ROOT, passive: true
    ).run

    assert_equal([EMPTY], report1.empty_directories.map(&:requested_path))
    assert_equal([LEGACY], report1.fallback_directories.map(&:requested_path))
    assert_equal([WEST], report1.incomplete_directories.map(&:requested_path))
    assert_equal([NORTH], report1.missing_directories.map(&:requested_path))
    assert_equal("nlst", report1.fallback_directories.first.listing_mode)
    east1 = report1.partitions["2026Q1/east"]
    assert_includes(east1.routes.map { |r| r["requested_path"] }, EAST_ALIAS)
    assert_equal(EAST_VERSION.strip, east1.receipt.real_version)
    assert_equal(EAST_FREIGHT, File.read(File.join(@local_root, "2026Q1/east/freight.csv")))
    assert_equal(LEGACY_FREIGHT, File.read(File.join(@local_root, "2026Q1/legacy/freight.csv")))

    # Repair the scenario for the second completion.
    @server.set_phase!(2)

    report2 = FreightArchive::Archiver.new(
      host: "127.0.0.1", port: @server.port,
      local_root: @local_root, root: ROOT, passive: true
    ).run

    assert(report2.complete_coverage?, report2.summary.inspect)
    quarter_reread = report2.rereads.find { |r| r.level == "quarter" }
    assert_not_nil(quarter_reread)
    assert_equal(QUARTER_PATH, quarter_reread.path)
    assert_includes(report2.rereads.map(&:path), NORTH)
    assert_includes(report2.rereads.map(&:path), WEST)

    assert_equal(WEST_SUMMARY, File.read(File.join(@local_root, "2026Q1/west/summary.csv")))
    assert_equal(NORTH_FREIGHT, File.read(File.join(@local_root, "2026Q1/north/freight.csv")))
    assert_equal(EAST_FREIGHT, File.read(File.join(@local_root, "2026Q1/east/freight.csv")))

    east_receipt = JSON.parse(File.read(
      FreightArchive::Receipt.path_for(File.join(@local_root, ".freight-archive/receipts"),
                                       "2026Q1/east")
    ))
    assert_equal([1, 2], east_receipt["run_numbers"])
    assert_equal(EAST_VERSION.strip, east_receipt["real_version"])
    assert_equal(
      [EAST, EAST_ALIAS].sort,
      east_receipt["routes"].map { |r| r["path"] }.sort
    )
    freight_deliveries = east_receipt["files"]["freight.csv"]["deliveries"]
    assert(freight_deliveries.any? { |d| d["run"] == 1 && d["status"] == "delivered" })
    assert(freight_deliveries.any? { |d| d["run"] == 2 && d["status"] == "cached" })
  end
end

# Socket-free wire-protocol check for the scripted scenario server's session
# handlers: drives the same command sequence the real Net::FTP uses (PASV
# before every data command) with in-memory IO doubles and parses the MLSD
# payload with Net::FTP's own parser.
class FreightArchiveScenarioProtocolTest < Test::Unit::TestCase
  include FreightArchiveScenario

  class FakeControl
    attr_reader :out
    def initialize; @out = String.new; end
    def print(text); @out << text; end
    def close; end
  end

  class FakeDataConn
    attr_reader :written
    def initialize; @written = String.new; end
    def print(text); @written << text; end
    def write(text); @written << text; end
    def close; end
  end

  class FakeDataServer
    attr_reader :conn
    def initialize; @conn = FakeDataConn.new; end
    def local_address; OpenStruct.new(ip_port: 40_000); end
    def accept; @conn; end
    def close; end
  end

  # TCPServer double that records the data servers created during a session.
  class RecordingTCPServer
    @servers = []

    def self.reset!
      @servers = []
    end

    def self.servers
      @servers
    end

    def self.new(*_args)
      FakeDataServer.new.tap { |server| @servers << server }
    end
  end

  def last_payload
    RecordingTCPServer.servers.last.conn.written
  end

  def test_server_wire_formats_and_phase_behavior
    original_tcp = TCPServer
    Object.const_set(:TCPServer, RecordingTCPServer)
    begin
      RecordingTCPServer.reset!
      control = FakeControl.new
      session = FreightArchiveScenarioServer::Session.new(
        control, OpenStruct.new(phase: 1)
      )

      session.handle("CWD", ROOT)
      session.handle("PASV", "")
      session.handle("MLSD", "")
      root_entries = last_payload.lines.map do |line|
        Net::FTP.new.send(:parse_mlsx_entry, line.chomp)
      end
      assert_equal(
        %w[2026Q1 east-alias freight-catalog.json],
        root_entries.map(&:pathname)
      )
      assert(root_entries.find { |e| e.pathname == "east-alias" }.directory?)

      session.handle("CWD", LEGACY)
      session.handle("PASV", "")
      session.handle("MLSD", "")
      assert_match(/500 MLSD command not understood/, control.out)
      session.handle("PASV", "")
      session.handle("NLST", "")
      assert_equal("VERSION\r\nfreight.csv\r\n".b, last_payload.b)

      session.handle("CWD", WEST)
      session.handle("PASV", "")
      session.handle("MLSD", "")
      west_names = last_payload.lines.map { |line| line.chomp.split(" ", 2).last }
      assert_equal(%w[VERSION freight.csv], west_names)

      session.handle("CWD", NORTH)
      assert_match(/550 Failed to change directory/, control.out)

      session.handle("CWD", EAST_ALIAS)
      session.handle("PWD", "")
      assert_match(%r{257 "/archive/2026Q1/east"}, control.out)

      session.handle("PASV", "")
      session.handle("RETR", "#{EAST}/freight.csv")
      assert_equal(EAST_FREIGHT.b, last_payload.b)

      # Phase 2 repairs the missing directory and the truncated listing.
      RecordingTCPServer.reset!
      control2 = FakeControl.new
      session2 = FreightArchiveScenarioServer::Session.new(
        control2, OpenStruct.new(phase: 2)
      )
      session2.handle("CWD", NORTH)
      assert_match(/250 Directory successfully changed/, control2.out)
      session2.handle("CWD", WEST)
      session2.handle("PASV", "")
      session2.handle("MLSD", "")
      names = last_payload.lines.map { |line| line.chomp.split(" ", 2).last }
      assert_equal(%w[VERSION freight.csv summary.csv], names)
    ensure
      Object.const_set(:TCPServer, original_tcp)
    end
  end
end

if __FILE__ == $0
  Test::Unit::AutoRunner.run
end
