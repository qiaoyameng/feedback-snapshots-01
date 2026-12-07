# frozen_string_literal: true
#
# = net/ftp/freight_archive.rb - Quarter/partition freight archiving over FTP
#
# This module builds on {Net::FTP}[rdoc-ref:Net::FTP] (and keeps using the
# existing single-file download API, Net::FTP#getbinaryfile) to archive a
# freight tree organised by quarter (first level) and business partition
# (second level).
#
# The scenario it is designed for:
#
# * Newer sites list directories with MLSD; some directories on older sites
#   only answer NLST.  A failed MLSD is transparently retried with NLST and
#   the directory records a distinct +fallback+ status.
# * A top-level catalog directory may expose a partition through an alias
#   (a second entry path, e.g. a symlink or a catalog shortcut).  Every route
#   is really entered with CWD and its canonical location is recovered with
#   PWD, so the alias and the canonical quarter/partition path settle onto
#   the *same* partition receipt, tracked by the real version.
# * A listing can complete with a normal 226 reply yet still omit entries
#   (a partial list).  Listings are verified against the server-side
#   partition manifest; a missing declared entry gives the independent
#   +incomplete+ status instead of being treated as a full list.
# * Empty directories get their own +empty+ status, and a directory that
#   cannot be entered (for example a partition that disappears halfway
#   through a run) gets +missing+.
# * Repeated runs persist partition receipts and a run ledger.  On the
#   second run the levels that had to be re-read (the quarter level that
#   rediscovers a missing partition, and the affected partition levels)
#   are recorded, while files already fully delivered stay on the same
#   partition receipt and are not downloaded again.
#
# Basic usage:
#
#   report = FreightArchive.run(
#     host: "ftp.example.com",
#     root: "/freight",
#     local_root: "/var/archive/freight"
#   )
#   report.status_counts          # => {"complete"=>3, "fallback"=>1, ...}
#   report.incomplete_directories # => [DirectoryScan, ...]
#   report.reread_levels          # => ["quarter", "partition"]
#
# The archiver accepts any duck-typed FTP client responding to +chdir+,
# +pwd+, +mlsd+, +nlst+ and +getbinaryfile+ (the real Net::FTP is the
# default), which makes the whole flow testable without sockets.
#

# The file is normally loaded either by `require "net/ftp"` (which loads
# this extension at the bottom of net/ftp.rb, when Net::FTP already exists)
# or directly via `require "net/ftp/freight_archive"`.  Only pull in the
# core library on the direct path to avoid a circular require.
require "net/ftp" unless defined?(::Net::FTP)
require "json"
require "digest"
require "fileutils"
require "time"

# Freight archiving orchestration built on top of Net::FTP.
module FreightArchive
  VERSION = "0.1.0"

  # Directory scan outcomes.  Each one is an independent, queryable state.
  STATUS_COMPLETE   = "complete"   # MLSD (or NLST) read fully and verified
  STATUS_EMPTY      = "empty"      # listing read to the end with no entries
  STATUS_FALLBACK   = "fallback"   # MLSD unavailable, NLST listing used
  STATUS_INCOMPLETE = "incomplete" # partial list / read did not finish / gaps
  STATUS_MISSING    = "missing"   # directory could not be entered
  STATUS_FAILED     = "failed"    # unexpected error while scanning

  # Listing transports.
  MODE_MLSD = "mlsd"
  MODE_NLST = "nlst"

  # Tree levels recorded on every scan so a re-read can be located precisely.
  LEVEL_ROOT      = "root"
  LEVEL_QUARTER   = "quarter"
  LEVEL_PARTITION = "partition"

  # Outcomes that count as a verified, settled partition state.
  SETTLED_STATUSES = [STATUS_COMPLETE, STATUS_EMPTY, STATUS_FALLBACK].freeze

  # Raised when a delivered file fails its size/checksum verification.
  class VerificationError < StandardError; end

  # Raised when the configuration is unusable (no client/host, bad paths).
  class ConfigurationError < StandardError; end

  # A single normalized listing entry.
  class Entry
    attr_reader :name, :size, :mode, :facts, :raw
    attr_accessor :path

    def initialize(name:, path:, directory: false, size: nil, mode: nil,
                   facts: {}, raw: nil)
      @name = name
      @path = path
      @directory = !!directory
      @size = size
      @mode = mode
      @facts = facts || {}
      @raw = raw
    end

    def directory?
      @directory
    end

    def file?
      !@directory
    end

    def to_h
      {
        name: name, path: path, directory: directory?, size: size,
        mode: mode, facts: facts, raw: raw
      }
    end
  end

  # Result of scanning one entered directory.
  class DirectoryScan
    attr_accessor :run_number, :level, :via, :requested_path, :canonical_path,
                  :key, :quarter, :partition, :status, :listing_mode,
                  :read_completed, :fallback_reason, :error, :reread,
                  :reread_reason, :entries, :expected_names, :missing_entries

    def initialize(run_number:, level:, requested_path:, via: "directory")
      @run_number = run_number
      @level = level
      @requested_path = requested_path
      @via = via
      @status = nil
      @listing_mode = nil
      @entries = []
      @expected_names = []
      @missing_entries = []
      @read_completed = false
      @reread = false
      @facts = {}
    end

    def mark_reread!(reason)
      @reread = true
      @reread_reason = reason
    end

    def complete?
      status == STATUS_COMPLETE
    end

    def empty?
      status == STATUS_EMPTY
    end

    def fallback?
      status == STATUS_FALLBACK
    end

    def incomplete?
      status == STATUS_INCOMPLETE
    end

    def missing?
      status == STATUS_MISSING
    end

    def failed?
      status == STATUS_FAILED
    end

    def settled?
      SETTLED_STATUSES.include?(status)
    end

    def file_entries
      entries.select(&:file?)
    end

    def to_h
      {
        run_number: run_number,
        level: level,
        via: via,
        requested_path: requested_path,
        canonical_path: canonical_path,
        key: key,
        quarter: quarter,
        partition: partition,
        status: status,
        listing_mode: listing_mode,
        read_completed: read_completed,
        fallback_reason: fallback_reason,
        error: error,
        reread: reread,
        reread_reason: reread_reason,
        expected_names: expected_names,
        missing_entries: missing_entries,
        entries: entries.map(&:to_h)
      }
    end
  end

  # A recorded re-read of a particular tree level during a run.
  class Reread
    attr_reader :run_number, :level, :path, :key, :reason, :previous_status

    def initialize(run_number:, level:, path:, key: nil, reason:,
                   previous_status: nil)
      @run_number = run_number
      @level = level
      @path = path
      @key = key
      @reason = reason
      @previous_status = previous_status
    end

    def to_h
      {
        run_number: run_number, level: level, path: path, key: key,
        reason: reason, previous_status: previous_status
      }
    end
  end

  # One file delivery (or cache hit) on a partition receipt.
  class Delivery
    attr_reader :run_number, :key, :name, :local_path, :size, :sha256,
                :version, :status, :at

    def initialize(run_number:, key:, name:, local_path:, size:, sha256:,
                   version:, status:, at:)
      @run_number = run_number
      @key = key
      @name = name
      @local_path = local_path
      @size = size
      @sha256 = sha256
      @version = version
      @status = status # "delivered" or "cached" or "failed"
      @at = at
    end

    def to_h
      {
        run_number: run_number, key: key, name: name, local_path: local_path,
        size: size, sha256: sha256, version: version, status: status, at: at
      }
    end
  end

  # The persistent "partition receipt": one per canonical business partition,
  # shared by every entry route (canonical path and aliases) and every run.
  class Receipt
    attr_reader :key
    attr_accessor :quarter, :partition, :canonical_path, :real_version,
                  :catalog_version, :routes, :files, :run_numbers,
                  :created_at, :updated_at, :path

    def initialize(key, quarter: nil, partition: nil)
      @key = key
      @quarter = quarter
      @partition = partition
      @canonical_path = nil
      @real_version = nil
      @catalog_version = nil
      @routes = []
      @files = {}
      @run_numbers = []
      now = utc_stamp
      @created_at = now
      @updated_at = now
    end

    def self.slug(key)
      key.to_s.gsub("/", "__").gsub(/[^A-Za-z0-9_.-]/, "_")
    end

    def self.path_for(receipt_dir, key)
      File.join(receipt_dir, "#{slug(key)}.json")
    end

    def self.from_h(hash)
      receipt = new(hash["key"])
      receipt.quarter = hash["quarter"]
      receipt.partition = hash["partition"]
      receipt.canonical_path = hash["canonical_path"]
      receipt.real_version = hash["real_version"]
      receipt.catalog_version = hash["catalog_version"]
      receipt.routes = Array(hash["routes"])
      receipt.files = Hash(hash["files"])
      receipt.run_numbers = Array(hash["run_numbers"])
      receipt.created_at = hash["created_at"]
      receipt.updated_at = hash["updated_at"]
      receipt
    end

    def to_h
      {
        key: key,
        quarter: quarter,
        partition: partition,
        canonical_path: canonical_path,
        real_version: real_version,
        catalog_version: catalog_version,
        routes: routes,
        run_numbers: run_numbers,
        files: files,
        created_at: created_at,
        updated_at: updated_at
      }
    end

    def add_route(path, via:, canonical_path: nil, at: nil)
      entry = { "path" => path, "via" => via,
                "canonical_path" => canonical_path || self.canonical_path,
                "at" => at || utc_stamp }
      unless routes.any? { |r| r["path"] == path && r["via"] == via }
        routes << entry
      end
      self.canonical_path ||= canonical_path
      touch
    end

    def record_run(run_number)
      run_numbers << run_number unless run_numbers.include?(run_number)
      touch
    end

    def file_record(name)
      files[name]
    end

    def confirm_delivery(name, size:, sha256:, version:, local_path:, run_number:)
      record = files[name] || {
        "name" => name,
        "local_path" => local_path,
        "deliveries" => []
      }
      record["local_path"] = local_path
      record["size"] = size
      record["sha256"] = sha256
      record["version"] = version
      record["status"] = "delivered"
      record["updated_at"] = utc_stamp
      record["deliveries"] << {
        "run" => run_number, "status" => "delivered", "at" => utc_stamp
      }
      files[name] = record
      touch
      record
    end

    def confirm_cached(name, run_number:)
      record = files[name]
      return record unless record
      already = Array(record["deliveries"]).any? do |d|
        d["run"] == run_number && d["status"] == "cached"
      end
      unless already
        record["deliveries"] << {
          "run" => run_number, "status" => "cached", "at" => utc_stamp
        }
      end
      record["last_verified_run"] = run_number
      touch
      record
    end

    def mark_failed(name, run_number:, error:)
      record = files[name] || { "name" => name, "deliveries" => [] }
      record["status"] = "failed"
      record["error"] = error
      record["deliveries"] << {
        "run" => run_number, "status" => "failed", "at" => utc_stamp,
        "error" => error
      }
      files[name] = record
      touch
      record
    end

    def delivered?(name, sha256: nil)
      record = files[name]
      return false unless record && record["status"] == "delivered"
      return true if sha256.nil?
      record["sha256"] == sha256
    end

    def save(path)
      FileUtils.mkdir_p(File.dirname(path))
      tmp = "#{path}.tmp-#{Process.pid}-#{Thread.current.object_id}"
      File.open(tmp, "wb") { |f| f.write(JSON.pretty_generate(to_h)) }
      File.rename(tmp, path)
      path
    end

    def self.load(path)
      return nil unless File.file?(path)
      from_h(JSON.parse(File.read(path)))
    rescue JSON::ParserError, Errno::ENOENT
      nil
    end

    private

    def touch
      @updated_at = utc_stamp
    end

    def utc_stamp
      Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    end
  end

  # Persistent storage for receipts, run ledgers and cross-run state.
  class ReceiptStore
    attr_reader :local_root, :state_dir, :receipt_dir, :run_dir, :state_path

    def initialize(local_root)
      @local_root = File.expand_path(local_root)
      @state_dir = File.join(@local_root, ".freight-archive")
      @receipt_dir = File.join(@state_dir, "receipts")
      @run_dir = File.join(@state_dir, "runs")
      @state_path = File.join(@state_dir, "state.json")
      FileUtils.mkdir_p(@receipt_dir)
      FileUtils.mkdir_p(@run_dir)
    end

    def receipt_path(key)
      Receipt.path_for(@receipt_dir, key)
    end

    def load_receipt(key)
      Receipt.load(receipt_path(key))
    end

    def save_receipt(receipt)
      receipt.path = receipt_path(receipt.key)
      receipt.save(receipt.path)
    end

    def run_ledger_path(run_number)
      File.join(@run_dir, format("run-%04d.json", run_number))
    end

    def save_run_ledger(report_hash, run_number)
      path = run_ledger_path(run_number)
      File.write(path, JSON.pretty_generate(report_hash))
      path
    end

    def load_state
      return {} unless File.file?(@state_path)
      JSON.parse(File.read(@state_path))
    rescue JSON::ParserError
      {}
    end

    def save_state(state_hash)
      File.write(@state_path, JSON.pretty_generate(state_hash))
    end

    def next_run_number
      load_state["run_number"].to_i + 1
    end
  end

  # The verified server-side partition manifest (freight-catalog.json).
  class Catalog
    FileSpec = Struct.new(:name, :size, :sha256, keyword_init: true) do
      def self.parse(raw)
        if raw.is_a?(String)
          new(name: raw, size: nil, sha256: nil)
        else
          new(name: raw["name"], size: raw["size"]&.to_i, sha256: raw["sha256"])
        end
      end
    end

    Partition = Struct.new(:key, :quarter, :partition, :path, :version,
                            :files, keyword_init: true) do
      def file_names
        files.map(&:name)
      end

      def file_spec(name)
        files.find { |f| f.name == name }
      end
    end

    Alias = Struct.new(:path, :target, :key, keyword_init: true)

    attr_reader :root, :quarters, :partitions, :aliases, :raw

    def initialize(data, root:)
      @raw = data
      @root = data["root"] || root
      @quarters = Array(data["quarters"]).map(&:to_s)
      @partitions = Array(data["partitions"]).map do |p|
        files = Array(p["files"]).map { |f| FileSpec.parse(f) }
        key = p["key"] || "#{p["quarter"]}/#{p["partition"]}"
        Partition.new(
          key: key,
          quarter: p["quarter"],
          partition: p["partition"],
          path: p["path"],
          version: p["version"],
          files: files
        )
      end
      @aliases = Array(data["aliases"]).map do |a|
        Alias.new(path: a["path"], target: a["target"], key: a["key"])
      end
    end

    def empty?
      @partitions.empty? && @aliases.empty?
    end

    def partition_for_key(key)
      @partitions.find { |p| p.key == key }
    end

    def partitions_for_quarter(quarter)
      @partitions.select { |p| p.quarter == quarter }
    end

    def alias_for_path(path)
      @aliases.find { |a| a.path == path }
    end

    def summary
      {
        "root" => root,
        "quarters" => quarters,
        "partitions" => partitions.map(&:key),
        "aliases" => aliases.map(&:path)
      }
    end
  end

  # Cross-run view of the previous ledger, used to mark re-read levels.
  class PreviousRun
    attr_reader :run_number, :unresolved_keys, :unresolved_paths,
                :status_by_path, :unresolved_by_quarter

    def initialize(state)
      @run_number = state["run_number"]
      @unresolved_keys = Set.new
      @unresolved_paths = {}
      @status_by_path = {}
      @unresolved_by_quarter = Hash.new { |h, k| h[k] = Set.new }
      Array(state["unresolved"]).each do |u|
        key = u["key"]
        path = u["path"]
        status = u["status"]
        quarter = u["quarter"]
        @unresolved_keys << key if key
        @unresolved_paths[path] = status if path
        @status_by_path[path] = status if path
        @unresolved_by_quarter[quarter] << key if quarter && key
      end
      Hash(state["scans"] || {}).each do |path, status|
        @status_by_path[path] ||= status
      end
    end

    def self.none
      new({})
    end

    def unresolved_key?(key)
      key && @unresolved_keys.include?(key)
    end

    def unresolved_path?(path)
      path && @unresolved_paths.key?(path)
    end

    def status_for_path(path)
      @status_by_path[path]
    end

    def unresolved_quarter?(quarter)
      quarter && @unresolved_by_quarter.key?(quarter) &&
        !@unresolved_by_quarter[quarter].empty?
    end
  end

  # Aggregated settlement for one canonical business partition.
  class PartitionAggregate
    attr_reader :key
    attr_accessor :quarter, :partition, :canonical_path, :receipt, :routes,
                  :scans, :catalog_part

    def initialize(key)
      @key = key
      @routes = []
      @scans = []
    end

    def add_scan(scan)
      @scans << scan
      @quarter ||= scan.quarter
      @partition ||= scan.partition
      @canonical_path ||= scan.canonical_path
    end

    def add_route(scan)
      @routes << {
        "requested_path" => scan.requested_path,
        "canonical_path" => scan.canonical_path,
        "via" => scan.via,
        "status" => scan.status,
        "level" => scan.level
      }
    end

    def representative_scan
      @scans.find { |s| s.via == "canonical" && s.status } ||
        @scans.find { |s| s.via == "canonical" } ||
        @scans.first
    end

    def status
      representative_scan&.status
    end

    # A partition is covered once at least one really-entered route reached
    # a settled state; per-route outcomes remain visible on every scan.
    def settled?
      @scans.any? { |s| SETTLED_STATUSES.include?(s.status) }
    end

    def real_version
      receipt&.real_version || catalog_part&.version
    end

    def to_h
      {
        key: key,
        quarter: quarter,
        partition: partition,
        canonical_path: canonical_path,
        real_version: real_version,
        status: status,
        settled: settled?,
        routes: routes,
        scan_paths: scans.map(&:requested_path),
        receipt_path: receipt&.path
      }
    end
  end

  # The full result of one archive run.
  class Report
    attr_reader :run_number, :root, :local_root, :started_at, :scans,
                :rereads, :deliveries, :errors
    attr_accessor :finished_at, :catalog, :aggregates, :ledger_path

    def initialize(run_number:, root:, local_root:, started_at:)
      @run_number = run_number
      @root = root
      @local_root = local_root
      @started_at = started_at
      @finished_at = nil
      @scans = []
      @rereads = []
      @deliveries = []
      @errors = []
      @catalog = nil
      @aggregates = {}
    end

    def add_scan(scan)
      @scans << scan
      scan
    end

    def add_reread(reread)
      @rereads << reread
    end

    def add_delivery(delivery)
      @deliveries << delivery
    end

    def add_error(message)
      @errors << message
    end

    def scans_with_status(status)
      @scans.select { |s| s.status == status }
    end

    def empty_directories
      scans_with_status(STATUS_EMPTY)
    end

    def fallback_directories
      scans_with_status(STATUS_FALLBACK)
    end

    def incomplete_directories
      scans_with_status(STATUS_INCOMPLETE)
    end

    def missing_directories
      scans_with_status(STATUS_MISSING)
    end

    def failed_directories
      scans_with_status(STATUS_FAILED)
    end

    def status_counts
      counts = Hash.new(0)
      @scans.each { |s| counts[s.status] += 1 if s.status }
      counts
    end

    def reread_levels
      @rereads.map(&:level).uniq
    end

    def reread_for_level(level)
      @rereads.find { |r| r.level == level }
    end

    def partition_keys
      @aggregates.keys
    end

    # Canonical partition key ("quarter/partition") => PartitionAggregate.
    def partitions
      @aggregates
    end

    def coverage
      declared = @catalog ? @catalog.partitions.map(&:key) : @aggregates.keys
      processed = @aggregates.keys
      settled = @aggregates.values.select(&:settled?).map(&:key)
      unresolved = @aggregates.values.reject(&:settled?).map(&:key)
      {
        "declared" => declared,
        "processed" => processed,
        "verified" => settled,
        "missing" => declared - processed,
        "unresolved" => unresolved,
        "covered" => (declared & settled)
      }
    end

    # True when every manifest partition was entered and reached a settled
    # state (complete / empty / fallback).  Partial and missing partitions
    # keep the run non-complete and drive the next run's re-reads.
    def complete_coverage?
      cov = coverage
      cov["missing"].empty? && cov["unresolved"].empty? && @errors.empty?
    end

    def success?
      complete_coverage?
    end

    def summary
      {
        run_number: run_number,
        started_at: started_at,
        finished_at: finished_at,
        root: root,
        local_root: local_root,
        status_counts: status_counts,
        scans: scans.size,
        rereads: @rereads.map(&:to_h),
        deliveries: @deliveries.size,
        cached: @deliveries.count { |d| d.status == "cached" },
        downloaded: @deliveries.count { |d| d.status == "delivered" },
        errors: @errors,
        coverage: coverage
      }
    end

    def to_h
      {
        run_number: run_number,
        started_at: started_at,
        finished_at: finished_at,
        root: root,
        local_root: local_root,
        catalog: @catalog ? @catalog.summary : nil,
        status_counts: status_counts,
        scans: @scans.map(&:to_h),
        rereads: @rereads.map(&:to_h),
        deliveries: @deliveries.map(&:to_h),
        errors: @errors,
        coverage: coverage,
        partitions: @aggregates.values.map { |a| aggregate_hash(a) }
      }
    end

    def to_state
      unresolved = @aggregates.values.reject(&:settled?).map do |a|
        canonical = a.canonical_path || a.routes.first&.fetch("canonical_path", nil)
        requested = a.routes.first&.fetch("requested_path", nil)
        {
          "key" => a.key,
          "quarter" => a.quarter,
          "path" => canonical || requested,
          "requested_path" => requested,
          "level" => LEVEL_PARTITION,
          "status" => a.status
        }
      end
      # Include missing/failed directory scans that never formed an aggregate.
      @scans.select { |s| [STATUS_MISSING, STATUS_FAILED, STATUS_INCOMPLETE].include?(s.status) }
            .each do |s|
        next if unresolved.any? { |u| u["path"] == (s.canonical_path || s.requested_path) }
        unresolved << {
          "key" => s.key,
          "quarter" => s.quarter,
          "path" => s.canonical_path || s.requested_path,
          "requested_path" => s.requested_path,
          "level" => s.level,
          "status" => s.status
        }
      end
      {
        "run_number" => run_number,
        "finished_at" => finished_at,
        "status_counts" => status_counts,
        "unresolved" => unresolved,
        "scans" => @scans.map { |s| [s.requested_path, s.status] }.to_h
      }
    end

    private

    def aggregate_hash(aggregate)
      hash = aggregate.to_h
      hash["receipt"] = aggregate.receipt&.to_h
      hash
    end
  end

  # Normalizes raw MLSD/NLST results into Entry objects and decides the scan
  # status.  Works against Net::FTP as well as test doubles.
  module ListingInspector
    UNSUPPORTED_PATTERN =
      /\A50[012]\b|MLSD|not\s+implemented|not\s+supported|unknown\s+command|command\s+not/i

    class ListingOutcome
      attr_reader :entries, :mode, :read_completed, :fallback_reason, :error

      def initialize(entries:, mode:, read_completed:, fallback_reason: nil,
                     error: nil)
        @entries = entries
        @mode = mode
        @read_completed = read_completed
        @fallback_reason = fallback_reason
        @error = error
      end
    end

    module_function

    def unsupported_command_error?(error)
      return false unless error
      message = error.message.to_s
      return true if error.is_a?(Net::FTPPermError) &&
                     message.match?(/\A50[012]\b/)
      message.match?(UNSUPPORTED_PATTERN)
    end

    # Fetches a listing of the client's current directory (the caller has
    # already CWD'd into the real directory).  MLSD is tried first; an
    # unsupported command triggers the NLST fallback.
    def fetch(client)
      mlsd_error = nil
      begin
        raw = client.mlsd
        entries = normalize(raw, MODE_MLSD)
        return ListingOutcome.new(entries: entries, mode: MODE_MLSD,
                                  read_completed: true)
      rescue StandardError => error
        mlsd_error = error
      end

      begin
        raw = client.nlst
        entries = normalize(raw, MODE_NLST)
        reason = if unsupported_command_error?(mlsd_error)
                   "MLSD unavailable (#{mlsd_error.class}: #{mlsd_error.message.strip})"
                 else
                   "MLSD listing failed (#{mlsd_error.class}: #{mlsd_error.message.strip}); " \
                   "fell back to NLST"
                 end
        return ListingOutcome.new(entries: entries, mode: MODE_NLST,
                                  read_completed: true,
                                  fallback_reason: reason)
      rescue StandardError => nlst_error
        return ListingOutcome.new(
          entries: [], mode: MODE_NLST, read_completed: false,
          fallback_reason: "MLSD failed: #{mlsd_error.class}: #{mlsd_error.message.strip}",
          error: "NLST failed: #{nlst_error.class}: #{nlst_error.message.strip}"
        )
      end
    end

    def normalize(raw_entries, mode)
      Array(raw_entries).filter_map do |raw|
        if raw.respond_to?(:pathname)
          pathname = raw.pathname.to_s
          next nil if pathname == "." || pathname == ".."
          facts = raw.respond_to?(:facts) ? Hash(raw.facts) : {}
          type = facts["type"].to_s.downcase
          next nil if %w[cdir pdir].include?(type)
          directory = raw.respond_to?(:directory?) ? !!raw.directory? :
                      /\A[cp]?dir\z/.match?(type)
          name = File.basename(pathname)
          next nil if name == "." || name == ".."
          Entry.new(
            name: name,
            path: pathname.start_with?("/") ? pathname : name,
            directory: directory,
            size: facts["size"]&.to_i,
            mode: mode,
            facts: facts,
            raw: pathname
          )
        elsif raw.is_a?(String)
          line = raw.strip
          next nil if line.empty? || line == "." || line == ".."
          name = File.basename(line)
          next nil if name == "." || name == ".."
          Entry.new(name: name, path: line, directory: false,
                    mode: mode, raw: line)
        else
          nil
        end
      end
    end

    # Decides the independent status for a scan given the normalized entries
    # and the manifest's expected file names.
    def classify(outcome, expected_names)
      unless outcome.read_completed
        return [STATUS_INCOMPLETE, []]
      end
      files = outcome.entries.reject(&:directory?)
      present = files.map(&:name)
      expected = Array(expected_names)
      missing = expected - present
      if !missing.empty?
        [STATUS_INCOMPLETE, missing]
      elsif outcome.entries.empty?
        [STATUS_EMPTY, []]
      elsif outcome.mode == MODE_NLST && outcome.fallback_reason
        [STATUS_FALLBACK, []]
      else
        [STATUS_COMPLETE, []]
      end
    end
  end

  # The archive orchestrator.  Call +run+ once per archiving pass; reuse the
  # same +local_root+ (and receipt store) across runs to get resume, receipt
  # continuity and re-read reporting.
  class Archiver
    QUARTER_PATTERN = /\A\d{4}Q[1-4]\z/

    attr_reader :root, :local_root, :store

    def initialize(host: nil, port: Net::FTP::FTP_PORT, username: "anonymous",
                   password: nil, root: "/", local_root: "freight-archive",
                   catalog_name: "freight-catalog.json", quarters: nil,
                   passive: true, ftp: nil, ftp_factory: nil, logger: nil,
                   now: nil)
      if ftp.nil? && host.nil? && ftp_factory.nil?
        raise ConfigurationError,
              "FreightArchive::Archiver requires host:, ftp:, or ftp_factory:"
      end
      @host = host
      @port = port
      @username = username
      @password = password
      @root = normalize_remote(root)
      @local_root = local_root
      @catalog_name = catalog_name
      @quarters = Array(quarters).map(&:to_s) unless quarters.nil?
      @quarters ||= nil
      @passive = passive
      @injected_ftp = ftp
      @ftp_factory = ftp_factory
      @logger = logger
      @now = now || -> { Time.now.utc }
      @store = ReceiptStore.new(@local_root)
    end

    # Runs one archive pass and returns a Report.
    def run
      run_number = @store.next_run_number
      previous = PreviousRun.new(@store.load_state)
      report = Report.new(run_number: run_number, root: @root,
                          local_root: File.expand_path(@local_root),
                          started_at: stamp)
      client = @injected_ftp || build_client
      owns_client = @injected_ftp.nil?
      begin
        walk(client, report, previous, run_number)
      ensure
        client.close if owns_client && client.respond_to?(:close)
      end
      report.finished_at = stamp
      @store.save_run_ledger(report.to_h, run_number)
      @store.save_state(report.to_state)
      report.ledger_path = @store.run_ledger_path(run_number)
      report
    end

    alias_method :archive, :run

    private

    def stamp
      @now.call.strftime("%Y-%m-%dT%H:%M:%SZ")
    end

    def log(message)
      @logger&.info(message) if @logger.respond_to?(:info)
    end

    def build_client
      if @ftp_factory
        client = @ftp_factory.call
        return client
      end
      client = Net::FTP.new(@host, port: @port, passive: @passive)
      client.login(@username, @password)
      client
    end

    def walk(client, report, previous, run_number)
      # Level 0: the 总目录 (top-level catalog directory).
      root_scan = scan_directory(client, @root, level: LEVEL_ROOT, via: "root",
                                run_number: run_number, previous: previous,
                                report: report)
      report.add_scan(root_scan)
      root_canonical = root_scan.canonical_path || @root

      catalog = load_catalog(client, root_canonical)
      report.catalog = catalog
      log("run #{run_number}: catalog #{catalog&.summary || '(none)'}")

      aggregates = report.aggregates

      root_dirs = root_scan.entries.select(&:directory?)
      quarter_routes = []
      root_alias_paths = []
      root_dirs.each do |entry|
        if QUARTER_PATTERN.match?(entry.name)
          quarter_routes << [entry.path, entry.name]
        else
          root_alias_paths << entry.path
        end
      end

      declared_quarters = @quarters || catalog&.quarters || []
      declared_quarters.each do |quarter|
        qpath = if catalog
                  catalog_path_for_quarter(catalog, quarter, root_canonical)
                else
                  join_remote(root_canonical, quarter)
                end
        quarter_routes << [qpath, quarter] unless quarter_routes.any? { |_, q| q == quarter }
      end

      # Level 1: quarter directories -> level 2 partition directories.
      quarter_routes.each do |qpath, quarter|
        qscan = scan_directory(client, qpath, level: LEVEL_QUARTER, via: "quarter",
                               run_number: run_number, previous: previous,
                               report: report, quarter: quarter)
        qscan.quarter = quarter
        qscan.key = quarter
        report.add_scan(qscan)

        if qscan.status == STATUS_MISSING || qscan.status == STATUS_FAILED
          catalog&.partitions_for_quarter(quarter)&.each do |cp|
            add_missing_partition(report, aggregates, run_number: run_number,
                                  key: cp.key, quarter: quarter,
                                  partition: cp.partition,
                                  path: cp.path || join_remote(qpath, cp.partition),
                                  reason: "quarter directory #{qscan.status}: #{qscan.error}")
          end
          next
        end

        listed_partition_names = qscan.entries.select(&:directory?).map(&:name)
        qscan.entries.select(&:directory?).each do |entry|
          key = "#{quarter}/#{entry.name}"
          cp = catalog&.partition_for_key(key)
          route = Route.new(path: entry.path, key: key, quarter: quarter,
                            partition: entry.name, via: "canonical",
                            catalog_part: cp)
          process_partition_route(client, route, report, aggregates,
                                  previous, run_number)
        end

        # Manifest-declared partitions absent from the quarter listing are
        # still entered (the directory may vanish between listing and entry,
        # i.e. the halfway-missing case) and recorded as missing.
        catalog&.partitions_for_quarter(quarter)&.each do |cp|
          next if listed_partition_names.include?(cp.partition) ||
                  aggregates.key?(cp.key)
          route = Route.new(path: cp.path || join_remote(qpath, cp.partition),
                            key: cp.key, quarter: cp.quarter || quarter,
                            partition: cp.partition, via: "catalog",
                            catalog_part: cp)
          process_partition_route(client, route, report, aggregates,
                                  previous, run_number)
        end
      end

      # Root-level alias entries: the 总目录 re-lists a business partition
      # through a second entry path.  CWD+PWD resolves the real target and
      # merges the route onto the canonical receipt.
      root_alias_paths.each do |path|
        alias_cp = catalog&.alias_for_path(path)
        key = alias_cp&.key
        route = Route.new(path: path, key: key,
                          quarter: key&.split("/", 2)&.first,
                          partition: key&.split("/", 2)&.last,
                          via: "alias", catalog_part: nil,
                          alias_target: alias_cp&.target)
        process_partition_route(client, route, report, aggregates,
                                previous, run_number)
      end

      # Explicit catalog aliases (path may not appear in the raw root list).
      catalog&.aliases&.each do |alias_entry|
        next if root_alias_paths.include?(alias_entry.path) ||
                report.scans.any? { |s| s.requested_path == alias_entry.path }
        route = Route.new(path: alias_entry.path, key: alias_entry.key,
                          quarter: alias_entry.key&.split("/", 2)&.first,
                          partition: alias_entry.key&.split("/", 2)&.last,
                          via: "catalog_alias", catalog_part: nil,
                          alias_target: alias_entry.target)
        process_partition_route(client, route, report, aggregates,
                                previous, run_number)
      end

      # Manifest partitions whose quarter was never walked.
      catalog&.partitions&.each do |cp|
        next if aggregates.key?(cp.key)
        add_missing_partition(report, aggregates, run_number: run_number,
                              key: cp.key, quarter: cp.quarter,
                              partition: cp.partition, path: cp.path,
                              reason: "never reached by the directory walk")
      end

      report.aggregates = aggregates
    end

    Route = Struct.new(:path, :key, :quarter, :partition, :via,
                       :catalog_part, :alias_target, keyword_init: true)

    def scan_directory(client, path, level:, via:, run_number:, previous:,
                      report:, quarter: nil, expected_names: [])
      scan = DirectoryScan.new(run_number: run_number, level: level,
                                requested_path: path, via: via)
      scan.quarter = quarter
      mark_reread = lambda do |reason, previous_status|
        scan.mark_reread!(reason)
        report.add_reread(Reread.new(run_number: run_number, level: level,
                                     path: path, key: scan.key,
                                     reason: reason,
                                     previous_status: previous_status))
      end

      begin
        client.chdir(path)
      rescue Net::FTPPermError => error
        scan.status = STATUS_MISSING
        scan.read_completed = false
        scan.error = error.message.strip
        if previous.unresolved_path?(path) || previous.unresolved_key?(scan.key)
          mark_reread.call("retry_after_#{STATUS_MISSING}",
                           previous.status_for_path(path))
        end
        return scan
      rescue StandardError => error
        scan.status = STATUS_FAILED
        scan.error = "#{error.class}: #{error.message}"
        return scan
      end

      begin
        scan.canonical_path = client.pwd
      rescue StandardError
        scan.canonical_path = path
      end
      scan.canonical_path = normalize_remote(scan.canonical_path)

      if level == LEVEL_PARTITION
        scan.key = route_key(path: path, canonical: scan.canonical_path,
                             hint: nil)
        scan.quarter ||= scan.key.split("/", 2).first
        scan.partition ||= scan.key.split("/", 2).last
      elsif level == LEVEL_QUARTER && quarter
        scan.key = quarter
      else
        scan.key = scan.canonical_path
      end

      if previous.unresolved_path?(path) ||
         (level == LEVEL_PARTITION && previous.unresolved_key?(scan.key)) ||
         (level == LEVEL_QUARTER && previous.unresolved_quarter?(quarter))
        previous_status = previous.status_for_path(path)
        reason = if level == LEVEL_QUARTER
                   "re-read_quarter_to_reconcile_unresolved_partitions"
                 elsif previous_status
                   "retry_after_#{previous_status}"
                 else
                   "re-read_unresolved_target"
                 end
        mark_reread.call(reason, previous_status)
      end

      outcome = ListingInspector.fetch(client)
      scan.entries = outcome.entries
      # Listing entries are commonly bare names (or server-relative lines);
      # anchor every path to the canonical directory actually entered so
      # later RETR/CWD calls use absolute real locations.
      base = scan.canonical_path || path
      scan.entries.each do |entry|
        entry.path = entry.path.start_with?("/") ?
                     entry.path : join_remote(base, entry.path)
      end
      scan.listing_mode = outcome.mode
      scan.read_completed = outcome.read_completed
      scan.fallback_reason = outcome.fallback_reason
      scan.error = outcome.error
      scan.expected_names = Array(expected_names)
      status, missing = ListingInspector.classify(outcome, scan.expected_names)
      scan.status = status
      scan.missing_entries = missing
      scan
    end

    # Records a manifest partition that could not be reached/entered as an
    # independent missing scan and settlement/receipt row, so coverage
    # settlement and the next run's re-read planning see it.
    def add_missing_partition(report, aggregates, run_number:, key:, quarter:,
                              partition:, path:, reason:)
      scan = DirectoryScan.new(run_number: run_number, level: LEVEL_PARTITION,
                                requested_path: path, via: "catalog")
      scan.key = key
      scan.quarter = quarter
      scan.partition = partition
      scan.canonical_path = path
      scan.status = STATUS_MISSING
      scan.read_completed = false
      scan.error = reason
      report.add_scan(scan)

      aggregate = aggregates[key] ||= PartitionAggregate.new(key)
      aggregate.quarter = quarter
      aggregate.partition = partition
      aggregate.canonical_path = path
      aggregate.add_scan(scan)
      aggregate.add_route(scan)

      receipt = @store.load_receipt(key) ||
                Receipt.new(key, quarter: quarter, partition: partition)
      receipt.quarter ||= quarter
      receipt.partition ||= partition
      receipt.canonical_path ||= path
      receipt.add_route(path, via: "catalog", canonical_path: path)
      receipt.record_run(run_number)
      aggregate.receipt = receipt
      @store.save_receipt(receipt)
    end

    def process_partition_route(client, route, report, aggregates,
                                previous, run_number)
      route.catalog_part ||= report.catalog&.partition_for_key(route.key) if route.key
      expected_names = route.catalog_part ? route.catalog_part.file_names : []
      scan = scan_directory(client, route.path, level: LEVEL_PARTITION,
                            via: route.via, run_number: run_number,
                            previous: previous, report: report,
                            expected_names: expected_names)
      # Prefer the canonical identity recovered from PWD (this is what makes
      # an alias route settle onto the real partition receipt); fall back to
      # the manifest/route key when canonical derivation is unavailable.
      derived_key = derive_key_from_canonical(scan.canonical_path)
      key = derived_key || route.key || scan.key
      scan.key = key
      scan.quarter = route.quarter || key.split("/", 2).first
      scan.partition = route.partition || key.split("/", 2).last

      report.add_scan(scan)

      aggregate = aggregates[key] ||= PartitionAggregate.new(key)
      aggregate.quarter = scan.quarter
      aggregate.partition = scan.partition
      aggregate.canonical_path = scan.canonical_path
      aggregate.catalog_part ||= route.catalog_part
      aggregate.add_scan(scan)
      aggregate.add_route(scan)

      receipt = @store.load_receipt(key) || Receipt.new(key,
                                                        quarter: scan.quarter,
                                                        partition: scan.partition)
      receipt.quarter ||= scan.quarter
      receipt.partition ||= scan.partition
      receipt.canonical_path ||= scan.canonical_path
      receipt.catalog_version ||= route.catalog_part&.version
      receipt.add_route(route.path, via: route.via,
                         canonical_path: scan.canonical_path)
      receipt.record_run(run_number)
      aggregate.receipt = receipt

      version = read_version_marker(client, scan.canonical_path, report)
      receipt.real_version = version if version

      if [STATUS_COMPLETE, STATUS_EMPTY, STATUS_FALLBACK,
          STATUS_INCOMPLETE].include?(scan.status)
        scan.file_entries.each do |entry|
          download_entry(client, entry, scan, route, receipt, report,
                         run_number)
        end
      end

      @store.save_receipt(receipt)
      aggregate
    end

    def download_entry(client, entry, scan, route, receipt, report, run_number)
      name = entry.name
      relative_local = File.join(scan.key.split("/", 2), name)
      local_path = File.join(@local_root, relative_local)
      FileUtils.mkdir_p(File.dirname(local_path))

      spec = route.catalog_part&.file_spec(name)
      expected_sha = spec&.sha256
      expected_size = spec&.size || entry.size

      record = receipt.file_record(name)
      if record && record["status"] == "delivered" && File.file?(local_path) &&
         digest_matches?(local_path, record["sha256"], record["size"])
        receipt.confirm_cached(name, run_number: run_number)
        report.add_delivery(Delivery.new(
          run_number: run_number, key: scan.key, name: name,
          local_path: relative_local, size: record["size"],
          sha256: record["sha256"],
          version: receipt.real_version, status: "cached", at: stamp
        ))
        log("run #{run_number}: cached #{scan.key}/#{name}")
        return
      end

      tmp_path = "#{local_path}.part-#{Process.pid}-#{run_number}"
      begin
        client.getbinaryfile(entry.path, tmp_path)
        actual_size = File.size(tmp_path)
        actual_sha = Digest::SHA256.file(tmp_path).hexdigest

        if expected_size && actual_size != expected_size
          raise VerificationError,
                "size mismatch for #{entry.path}: expected #{expected_size}, " \
                "got #{actual_size}"
        end
        if expected_sha && actual_sha != expected_sha
          raise VerificationError,
                "sha256 mismatch for #{entry.path}: expected #{expected_sha}, " \
                "got #{actual_sha}"
        end

        File.rename(tmp_path, local_path)
        receipt.confirm_delivery(name, size: actual_size, sha256: actual_sha,
                                 version: receipt.real_version,
                                 local_path: relative_local,
                                 run_number: run_number)
        report.add_delivery(Delivery.new(
          run_number: run_number, key: scan.key, name: name,
          local_path: relative_local, size: actual_size, sha256: actual_sha,
          version: receipt.real_version, status: "delivered", at: stamp
        ))
        log("run #{run_number}: delivered #{scan.key}/#{name} (#{actual_size} bytes)")
      rescue StandardError => error
        FileUtils.rm_f(tmp_path)
        receipt.mark_failed(name, run_number: run_number, error: error.message)
        report.add_error("#{scan.key}/#{name}: #{error.class}: #{error.message}")
        report.add_delivery(Delivery.new(
          run_number: run_number, key: scan.key, name: name,
          local_path: relative_local, size: nil, sha256: nil,
          version: receipt.real_version, status: "failed", at: stamp
        ))
      end
    end

    def read_version_marker(client, canonical_path, report)
      return nil unless canonical_path
      content = read_remote_file(client, join_remote(canonical_path, "VERSION"))
      return nil if content.nil?
      version = content.to_s.strip
      version.empty? ? nil : version
    rescue StandardError => error
      report.add_error("version marker at #{canonical_path}: #{error.message}")
      nil
    end

    def load_catalog(client, root_canonical)
      path = join_remote(root_canonical, @catalog_name)
      content = read_remote_file(client, path)
      return nil if content.nil? || content.empty?
      Catalog.new(JSON.parse(content), root: root_canonical)
    rescue JSON::ParserError => error
      log("catalog #{path} unparseable: #{error.message}")
      nil
    end

    # Reads a whole remote file into a String via the existing single-file
    # binary download API (localfile = nil returns the data).
    def read_remote_file(client, remote_path)
      result = client.getbinaryfile(remote_path, nil)
      return result if result.is_a?(String)
      nil
    rescue Net::FTPPermError, Net::FTPReplyError, Net::FTPError
      nil
    end

    def digest_matches?(local_path, sha256, size)
      return false unless File.file?(local_path)
      return false if size && File.size(local_path) != size
      return Digest::SHA256.file(local_path).hexdigest == sha256 if sha256
      true
    end

    def catalog_path_for_quarter(_catalog, quarter, root_canonical)
      # The catalog entries describe partitions; the quarter level itself is
      # always the <root>/<quarter> directory.
      join_remote(root_canonical, quarter)
    end

    def derive_key_from_canonical(canonical_path)
      segments = canonical_path.to_s.split("/").reject(&:empty?)
      return nil if segments.empty?
      return segments.last if segments.size == 1
      "#{segments[-2]}/#{segments.last}"
    end

    def route_key(path:, canonical:, hint:)
      return hint if hint
      derive_key_from_canonical(canonical) || derive_key_from_canonical(path)
    end

    def normalize_remote(path)
      value = path.to_s.dup
      value = "/" if value.empty?
      value.sub!(%r{/+\z}, "") unless value == "/"
      value
    end

    def join_remote(base, name)
      base = normalize_remote(base)
      name = name.to_s.sub(%r{\A/}, "")
      base == "/" ? "/#{name}" : "#{base}/#{name}"
    end
  end

  # Convenience entry point: FreightArchive.run(host: ..., root: ...).
  def self.run(**options)
    Archiver.new(**options).run
  end
end

# Expose the feature on the Net::FTP namespace as well, and add a small
# instance convenience method for an already connected FTP client.
module Net
  class FTP
    # The freight archive subsystem, reachable as Net::FTP::FreightArchive.
    FreightArchive = ::FreightArchive

    # Runs a freight archive pass using this connected FTP session as the
    # client.  The caller retains ownership of the connection.
    def freight_archive(**options)
      FreightArchive::Archiver.new(ftp: self, **options).run
    end

    alias_method :archive_freight, :freight_archive
    alias_method :fetch_freight_archive, :freight_archive
  end
end
