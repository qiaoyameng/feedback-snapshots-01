# frozen_string_literal: true

require 'json'
require 'fileutils'
require 'time'
require 'tempfile'

module SmarterCSV
  class Ledger
    # Long-term file archive for published batches.
    #
    # Layout: one directory per contract, one CSV + one JSON manifest per
    # batch. The manifest records the contract version and the precision
    # grants in effect at publish time, so historical batches remain
    # queryable under their original scope even after wider grants arrive.
    #
    # Partial corrections (`correct`) stream only the affected contract's
    # files row by row, cast only the affected fields, and rewrite only files
    # that actually changed — publishing a small batch never requires
    # reprocessing the archive's history, and the extra peak memory stays
    # well within MEMORY_HEADROOM_BYTES (128 MiB).
    class Archive
      MEMORY_HEADROOM_BYTES = 128 * 1024 * 1024

      attr_reader :root
      attr_accessor :registry

      def initialize(root, registry: nil)
        @root = root
        @registry = registry
      end

      # Persist a published batch: the emitted CSV plus a manifest capturing
      # the contract version and the grants in effect for this batch.
      def store(batch, endpoint, csv:, policy:)
        dir = contract_dir(batch.contract.id)
        FileUtils.mkdir_p(dir)
        base = base_name(batch.batch_seq)

        grants = policy.snapshot(endpoint: endpoint.name, contract: batch.contract.id, batch: batch.batch_seq)
        manifest = {
          'contract_id' => batch.contract.id,
          'contract_version' => batch.contract.version,
          'batch_seq' => batch.batch_seq,
          'endpoint' => endpoint.name.to_s,
          'grants' => grants.transform_keys(&:to_s).transform_values(&:to_h),
          'stored_at' => Time.now.utc.iso8601,
          'corrected_at' => nil,
        }
        atomic_write(File.join(dir, "#{base}.csv"), csv)
        atomic_write(File.join(dir, "#{base}.json"), JSON.pretty_generate(manifest))
        manifest
      end

      def manifest(contract_id, batch_seq)
        JSON.parse(File.read(manifest_path(contract_id, batch_seq)))
      end

      # Read a historical batch back. Uses the contract version recorded in
      # the manifest, so the true column identities of that era are preserved.
      def fetch(contract_id, batch_seq, col_sep: ',', row_sep: "\n", quote_char: '"')
        meta = manifest(contract_id, batch_seq)
        contract = registry.contract(meta['contract_id'], version: meta['contract_version'])
        Receiver.new.receive(
          contract, csv_path(meta['contract_id'], batch_seq),
          batch_seq: batch_seq, col_sep: col_sep, row_sep: row_sep, quote_char: quote_char
        )
      end

      # Partial correction of one contract's archived batches.
      #
      # Only the affected contract's files are opened. Within those files,
      # only the listed `fields` are cast to their canonical (numeric) types —
      # every other field passes through as its raw string. The block receives
      # the row (keyed by column id) and a context hash, and returns a Hash of
      # changes (or nil to keep the row). Files where nothing changed keep
      # their original bytes — untouched batches stay exactly as published.
      #
      # Returns stats: { files_scanned:, files_rewritten:, rows_examined:, rows_changed: }.
      def correct(contract_id, fields:, col_sep: ',', row_sep: "\n", quote_char: '"')
        raise ArgumentError, 'Archive#correct requires a block' unless block_given?

        fields = fields.map(&:to_sym)
        stats = { files_scanned: 0, files_rewritten: 0, rows_examined: 0, rows_changed: 0 }
        dir = contract_dir(contract_id)
        return stats unless File.directory?(dir)

        Dir.glob(File.join(dir, 'batch_*.json')).sort.each do |meta_path|
          meta = JSON.parse(File.read(meta_path))
          contract = registry.contract(meta['contract_id'], version: meta['contract_version'])
          stats[:files_scanned] += 1

          changed = correct_file(
            csv_path(meta['contract_id'], meta['batch_seq']), contract, fields, meta['batch_seq'],
            col_sep, row_sep, quote_char, stats
          ) { |row, ctx| yield row, ctx }

          next unless changed

          stats[:files_rewritten] += 1
          meta['corrected_at'] = Time.now.utc.iso8601
          atomic_write(meta_path, JSON.pretty_generate(meta))
        end
        stats
      end

      private

      def correct_file(path, contract, fields, batch_seq, col_sep, row_sep, quote_char, stats)
        keys = contract.columns.map(&:id)
        field_set = fields.to_h { |f| [f, true] }
        changed = false

        Tempfile.create('smarter_csv_ledger') do |tmp|
          header_line = File.open(path, 'r:utf-8') { |file| Stream.read_header_line(file, row_sep) }
          tmp.write(header_line)
          writer = SmarterCSV::Writer.new(tmp, col_sep: col_sep, row_sep: row_sep, quote_char: quote_char,
                                              headers: keys, discover_headers: false, write_headers: false)
          Stream.each_row(path, keys: keys, col_sep: col_sep, row_sep: row_sep, quote_char: quote_char) do |raw|
            stats[:rows_examined] += 1
            row = cast_partial(contract, raw, field_set)
            replacement = yield(row, { contract_id: contract.id, batch_seq: batch_seq, row_number: stats[:rows_examined] })
            if replacement
              changed = true
              stats[:rows_changed] += 1
              row = row.merge(replacement)
            end
            writer << serialize_partial(contract, row, field_set)
          end
          writer.finalize
          FileUtils.mv(tmp.path, path) if changed
        end
        changed
      end

      # Cast only the listed fields; everything else stays a raw string.
      def cast_partial(contract, raw, field_set)
        contract.columns.each_with_object({}) do |column, out|
          value = raw[column.id]
          out[column.id] = field_set[column.id] ? Typing.cast(column, value) : value
        end
      end

      # Listed fields are serialized canonically from their cast value;
      # unlisted fields are written back from their raw string untouched.
      def serialize_partial(contract, row, field_set)
        contract.columns.each_with_object({}) do |column, out|
          value = row[column.id]
          out[column.id] = field_set[column.id] ? Typing.serialize(column, value) : value
        end
      end

      def contract_dir(contract_id)
        File.join(@root, contract_id.to_s.gsub(/[^A-Za-z0-9_.-]/, '_'))
      end

      def base_name(batch_seq)
        format('batch_%06d', batch_seq)
      end

      def csv_path(contract_id, batch_seq)
        File.join(contract_dir(contract_id), "#{base_name(batch_seq)}.csv")
      end

      def manifest_path(contract_id, batch_seq)
        File.join(contract_dir(contract_id), "#{base_name(batch_seq)}.json")
      end

      def atomic_write(path, content)
        tmp_path = "#{path}.tmp"
        File.write(tmp_path, content)
        FileUtils.mv(tmp_path, path)
      end
    end
  end
end
