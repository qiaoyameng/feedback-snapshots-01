# frozen_string_literal: true

require "digest"
require "fileutils"
require "json"
require "securerandom"

module Dry
  module Schema
    module Inventory
      # File-backed store with explicit logical read/write accounting.
      #
      # One parsed record counts as one read; one appended record, written JSON
      # document or atomically replaced file counts as one write. File opens are
      # tracked separately. Tests use `reads` and `writes` to compare targeted
      # correction work with a full replay.
      #
      # @api private
      class Store
        SHARDS = 256

        attr_reader :root
        attr_accessor :fault

        def initialize(root, fault: nil)
          @root = File.expand_path(root)
          @fault = fault
          reset_stats!
          FileUtils.mkdir_p(@root)
        end

        def reset_stats!
          @stats = {
            reads: 0,
            writes: 0,
            file_reads: 0,
            file_writes: 0,
            journal_reads: 0,
            journal_writes: 0,
            item_reads: 0,
            item_writes: 0,
            index_reads: 0,
            index_writes: 0,
            spec_reads: 0,
            spec_writes: 0,
            seen_reads: 0,
            seen_writes: 0,
            cursor_reads: 0,
            cursor_writes: 0,
            report_reads: 0,
            report_writes: 0
          }
          self
        end

        def stats
          @stats.dup
        end

        # Run a block and return its own logical access counts, leaving the
        # store totals intact.
        def measure
          before = @stats.dup
          yield
          after = @stats
          diff = after.each_with_object({}) do |(key, value), result|
            result[key] = value - before.fetch(key, 0)
          end
          diff
        ensure
          @stats = after if defined?(after) && after
        end

        def inject(point, payload = nil)
          @fault&.call(point, payload)
        end

        def path(*parts)
          File.join(@root, *parts.map(&:to_s))
        end

        def exist?(relative)
          File.exist?(path(relative))
        end

        # Items live in one append-only log. Each record is a complete item
        # snapshot; the latest record for an id wins. Readers locate records by
        # byte offset recorded in the in-process index, so a targeted update
        # touches one record rather than one file per item.
        def item_log
          File.join("state", "items.ndjson")
        end

        def item_offsets_path
          File.join("state", "item_offsets.json")
        end

        def append_items(items, kind: :item)
          full = path(item_log)
          FileUtils.mkdir_p(File.dirname(full))
          offset = File.exist?(full) ? File.size(full) : 0
          offsets = {}
          File.open(full, "ab") do |file|
            items.each do |item|
              line = ::JSON.generate(item)
              offsets[item.fetch("item_id")] = offset
              file.write(line)
              file.write("\n")
              offset += line.bytesize + 1
              track_write(kind)
            end
          end
          track_file_write
          offsets
        end

        def read_item_at(offset, kind: :item)
          full = path(item_log)
          return nil unless File.exist?(full)

          track_file_read
          File.open(full, "rb") do |file|
            file.seek(offset)
            line = file.gets
            return nil unless line

            track_read(kind)
            ::JSON.parse(line)
          end
        end

        def each_item_record(kind: :item)
          full = path(item_log)
          return unless File.exist?(full)

          track_file_read
          offset = 0
          File.open(full, "rb") do |file|
            while (line = file.gets)
              track_read(kind)
              yield ::JSON.parse(line), offset
              offset += line.bytesize
            end
          end
        end

        def load_items
          latest = {}
          each_item_record { |item, _| latest[item.fetch("item_id")] = item }
          latest.values
        end

        # Offset index is derived data. It is written in one shot after item
        # log appends so restart can seek directly instead of scanning.
        def write_item_offsets(offsets)
          full = path(item_offsets_path)
          FileUtils.mkdir_p(File.dirname(full))
          tmp = "#{full}.tmp-#{Process.pid}"
          File.write(tmp, ::JSON.generate(offsets))
          File.rename(tmp, full)
          track_write(:state)
        end

        def read_item_offsets
          read_json(item_offsets_path, kind: :state)
        end

        def seen_path(kind, id)
          hex = Digest::SHA256.hexdigest("#{kind}:#{id}")
          File.join("state", "seen", (hex[0, 8].to_i(16) % SHARDS).to_s, "#{hex}.json")
        end

        def date_index(date)
          File.join("index", "dates", date.to_s, "all.ndjson")
        end

        def date_sku_index(date, sku)
          File.join("index", "dates", date.to_s, "skus", "#{Digest::SHA256.hexdigest(sku.to_s)}.ndjson")
        end

        def read_json(relative, kind: :cursor)
          full = path(relative)
          return nil unless File.exist?(full)

          track_read(kind)
          ::JSON.parse(File.read(full))
        end

        def write_json(relative, payload, kind: :cursor)
          full = path(relative)
          FileUtils.mkdir_p(File.dirname(full))
          tmp = "#{full}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
          File.write(tmp, ::JSON.generate(payload))
          File.rename(tmp, full)
          track_write(kind, file: true)
        end

        def read_bytes(relative, kind: :report)
          full = path(relative)
          return nil unless File.exist?(full)

          track_read(kind)
          File.binread(full)
        end

        def write_bytes(relative, bytes, kind: :report)
          full = path(relative)
          FileUtils.mkdir_p(File.dirname(full))
          tmp = "#{full}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
          File.write(tmp, bytes)
          File.rename(tmp, full)
          track_write(kind, file: true)
        end

        def each_ndjson(relative, kind: :journal)
          full = path(relative)
          return unless File.exist?(full)

          track_file_read
          File.foreach(full, chomp: true) do |line|
            next if line.empty?

            track_read(kind)
            yield ::JSON.parse(line)
          end
        end

        def read_ndjson(relative, kind: :journal)
          records = []
          each_ndjson(relative, kind: kind) { |record| records << record }
          records
        end

        def read_from(relative, offset, kind: :journal)
          full = path(relative)
          return [[], offset] unless File.exist?(full)

          track_file_read
          records = []
          position = offset
          File.open(full, "rb") do |file|
            file.seek(offset)
            while (line = file.gets)
              break unless line.end_with?("\n")

              position += line.bytesize
              next if line.strip.empty?

              track_read(kind)
              records << ::JSON.parse(line)
            end
          end
          [records, position]
        end

        def append_ndjson(relative, payload, kind: :journal)
          full = path(relative)
          FileUtils.mkdir_p(File.dirname(full))
          line = ::JSON.generate(payload)
          offset = File.exist?(full) ? File.size(full) : 0
          File.open(full, "ab") do |file|
            file.write(line)
            file.write("\n")
          end
          track_write(kind, file: true)
          {file: relative, offset: offset, length: line.bytesize, hash: Digest::SHA256.hexdigest(line)}
        end

        def append_ids(relative, ids, kind: :index)
          return if ids.empty?

          full = path(relative)
          FileUtils.mkdir_p(File.dirname(full))
          File.open(full, "ab") do |file|
            ids.sort.each do |id|
              file.write(::JSON.generate(id))
              file.write("\n")
              track_write(kind)
            end
          end
          track_file_write
        end

        def read_ids(relative, kind: :index)
          read_ndjson(relative, kind: kind).uniq
        end

        def file_size(relative)
          full = path(relative)
          File.exist?(full) ? File.size(full) : 0
        end

        def glob(relative)
          pattern = path(relative)
          Dir.glob(pattern).sort.map { |full| full.delete_prefix("#{path}/") }
        end

        def remove(relative)
          FileUtils.rm_rf(path(relative))
        end

        def rename(from_relative, to_relative)
          to = path(to_relative)
          FileUtils.mkdir_p(File.dirname(to))
          File.rename(path(from_relative), to)
        end

        def staging_dirs
          glob("reports/.staging-*")
        end

        def published_dates
          glob("reports/*/manifest.json").map { |relative| relative.split(File::SEPARATOR)[-2] }.sort
        end

        def track_write(kind, file: false)
          @stats[:writes] += 1
          key = :"#{kind}_writes"
          @stats[key] += 1 if @stats.key?(key)
          track_file_write if file
        end

        private

        def track_read(kind)
          @stats[:reads] += 1
          key = :"#{kind}_reads"
          @stats[key] += 1 if @stats.key?(key)
        end

        def track_file_read
          @stats[:file_reads] += 1
        end

        def track_file_write
          @stats[:file_writes] += 1
        end
      end
    end
  end
end
