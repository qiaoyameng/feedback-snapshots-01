# frozen_string_literal: true

require "json"
require "fileutils"

module Backfill
  # Append-only durable store with transactions, compensating rollbacks and
  # durable receipts.
  #
  # Layout inside the store directory:
  #   data.log      - JSON-lines journal: rec / com / rbk / rcp entries
  #   manifest.json - checkpoint: live index + rolled-back index + entry count
  #
  # Recovery (Store.open) reads the manifest once and replays only the
  # journal tail written after the checkpoint. A torn final line (crash in
  # the middle of an append) is discarded and truncated.
  #
  # Every persistent read is counted in #stats so the diagnostic can prove
  # its recovery reads stay below one tenth of a full reconciliation.
  class Store
    MANIFEST_FILE = "manifest.json"
    DATA_FILE = "data.log"
    FSYNC_EVERY = 500

    Stats = Struct.new(:manifest_reads, :journal_reads, :record_reads, :receipt_reads, keyword_init: true) do
      def persistent_reads
        manifest_reads + journal_reads + record_reads + receipt_reads
      end

      def to_h
        {
          manifest_reads: manifest_reads,
          journal_reads: journal_reads,
          record_reads: record_reads,
          receipt_reads: receipt_reads,
          persistent_reads: persistent_reads
        }
      end
    end

    attr_reader :stats

    def self.open(dir, checkpoint_every: 10_000)
      new(dir, checkpoint_every: checkpoint_every)
    end

    def initialize(dir, checkpoint_every: 10_000)
      @dir = dir
      @checkpoint_every = checkpoint_every
      @stats = Stats.new(manifest_reads: 0, journal_reads: 0, record_reads: 0, receipt_reads: 0)
      @live = {}            # reg => {off:, ph:, tx:, rcp:, rcp_off:}
      @rolled_back = {}     # reg => {off:, ph:, rcp:}
      @pending = Hash.new { |h, k| h[k] = [] } # tx => [{reg:, off:, ph:}]
      @tx_seq = 0
      @entry_count = 0
      @last_checkpoint_entry_count = 0
      @appends_since_fsync = 0
      FileUtils.mkdir_p(dir)
      recover!
      @io = File.open(data_path, "a")
      @io.sync = false
    end

    # -- transactional write path -------------------------------------------

    def begin_tx
      @tx_seq += 1
    end

    def stage(tx, record, content_hash)
      append(t: "rec", tx: tx, reg: record[:reg], ph: content_hash, pl: record)
    end

    def commit(tx)
      append(t: "com", tx: tx)
    end

    def rollback(tx, regs)
      append(t: "rbk", tx: tx, regs: regs)
    end

    def receipt(tx, reg, content_hash)
      append(t: "rcp", tx: tx, reg: reg, ph: content_hash)
    end

    # Writes a partial journal line and fsyncs it, simulating a crash in the
    # middle of an append. Recovery must discard the torn tail.
    def simulate_torn_write!(bytes)
      @io.write(bytes)
      @io.fsync
      @write_pos += bytes.bytesize
    end

    def maybe_checkpoint
      checkpoint! if @pending.empty? && @entry_count - @last_checkpoint_entry_count >= @checkpoint_every
    end

    def checkpoint!
      @io.fsync if @io && !@io.closed?
      manifest = {
        entry_count: @entry_count,
        tx_seq: @tx_seq,
        live: @live,
        rolled_back: @rolled_back
      }
      tmp = "#{manifest_path}.tmp"
      File.write(tmp, JSON.generate(manifest))
      File.rename(tmp, manifest_path)
      @last_checkpoint_entry_count = @entry_count
    end

    # Abandons the store without checkpointing (simulates process death).
    def abandon!
      @io.close unless @io.closed?
    end

    def close
      @io.fsync
      @io.close
    end

    # -- recovery-side read path --------------------------------------------
    # Index lookups are served from the recovered in-memory index and do not
    # count as persistent reads; only the fetches below touch the journal.

    def live_entry(reg)
      @live[reg]
    end

    def rolled_back_entry(reg)
      @rolled_back[reg]
    end

    def fetch_record(reg)
      entry = @live[reg]
      return nil unless entry

      @stats.record_reads += 1
      read_at(entry[:off])
    end

    def fetch_rolled_back(reg)
      entry = @rolled_back[reg]
      return nil unless entry

      @stats.record_reads += 1
      read_at(entry[:off])
    end

    def fetch_receipt(reg)
      entry = @live[reg]
      return nil unless entry && entry[:rcp_off]

      @stats.receipt_reads += 1
      read_at(entry[:rcp_off])
    end

    def data_path
      File.join(@dir, DATA_FILE)
    end

    def manifest_path
      File.join(@dir, MANIFEST_FILE)
    end

    private

    def append(entry)
      line = "#{JSON.generate(entry)}\n"
      offset = @write_pos
      @io.write(line)
      @write_pos += line.bytesize
      @entry_count += 1
      apply(entry, offset)
      @appends_since_fsync += 1
      if @appends_since_fsync >= FSYNC_EVERY
        @io.fsync
        @appends_since_fsync = 0
      end
      offset
    end

    def apply(entry, offset)
      case entry[:t]
      when "rec"
        @pending[entry[:tx]] << {reg: entry[:reg], off: offset, ph: entry[:ph]}
      when "com"
        @pending.delete(entry[:tx]).to_a.each do |staged|
          @live[staged[:reg]] = {off: staged[:off], ph: staged[:ph], tx: entry[:tx], rcp: false, rcp_off: nil}
          @rolled_back.delete(staged[:reg])
        end
      when "rbk"
        @pending.delete(entry[:tx])
        entry[:regs].each do |reg|
          live = @live[reg]
          next unless live && live[:tx] == entry[:tx]

          @rolled_back[reg] = {off: live[:off], ph: live[:ph], rcp: live[:rcp]}
          @live.delete(reg)
        end
      when "rcp"
        live = @live[entry[:reg]]
        if live && live[:tx] == entry[:tx]
          live[:rcp] = true
          live[:rcp_off] = offset
        end
      end
    end

    def recover!
      start_entry = 0
      if File.exist?(manifest_path)
        manifest = JSON.parse(File.read(manifest_path), symbolize_names: true)
        @stats.manifest_reads += 1
        @tx_seq = manifest[:tx_seq]
        start_entry = manifest[:entry_count]
        @last_checkpoint_entry_count = start_entry
        manifest[:live].each { |reg, entry| @live[reg.to_s] = entry }
        manifest[:rolled_back].each { |reg, entry| @rolled_back[reg.to_s] = entry }
      end

      @write_pos = 0
      return unless File.exist?(data_path)

      entries = 0
      good_pos = 0
      File.open(data_path, "r") do |f|
        while (line = f.gets)
          entries += 1
          if entries > start_entry
            begin
              entry = JSON.parse(line, symbolize_names: true)
            rescue JSON::ParserError
              entries -= 1 # torn tail from a crash mid-append
              break
            end
            @stats.journal_reads += 1
            @tx_seq = entry[:tx] if entry[:tx] && entry[:tx] > @tx_seq
            apply(entry, good_pos)
          end
          good_pos = f.pos
        end
      end
      File.truncate(data_path, good_pos) if File.size(data_path) != good_pos
      @entry_count = entries
      @write_pos = good_pos
      @pending.clear # in-flight transactions die with the crashed process
    end

    def read_at(offset)
      File.open(data_path, "r") do |f|
        f.seek(offset)
        JSON.parse(f.gets, symbolize_names: true)
      end
    end
  end
end
