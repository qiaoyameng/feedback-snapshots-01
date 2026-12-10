# frozen_string_literal: true

require "json"
require "fileutils"

class CSV
  class MeasurementArchive
    # An append-only JSON-lines journal plus atomically replaced derived
    # outputs. Events are the authority; outputs can always be rebuilt.
    class Store
      JOURNAL_BASENAME = "journal.jsonl"
      OUTPUTS_BASENAME = "outputs"
      SCHEMA_KEY = "schema"

      attr_reader :root

      def initialize(root)
        @root = File.expand_path(root)
        @mutex = Mutex.new
      end

      def journal_path
        File.join(@root, JOURNAL_BASENAME)
      end

      def outputs_path
        File.join(@root, OUTPUTS_BASENAME)
      end

      def exist?
        File.directory?(@root)
      end

      def events
        return [] unless File.file?(journal_path)
        result = []
        File.foreach(journal_path, mode: "r:bom|utf-8").with_index(1) do |line, lineno|
          next if line.strip.empty?
          begin
            result << JSON.parse(line)
          rescue JSON::ParserError => error
            raise ArchiveError,
                  "corrupt journal at #{journal_path}:#{lineno}: #{error.message}"
          end
        end
        result
      end

      def append(event)
        append_many([event])
      end

      def append_many(events)
        return if events.empty?
        @mutex.synchronize do
          ensure_root
          File.open(journal_path, "a:utf-8") do |file|
            file.flock(File::LOCK_EX)
            events.each do |event|
              file.write(JSON.generate(event), "\n")
            end
            file.flush
            file.fsync
          end
        end
      end

      def ensure_root
        FileUtils.mkdir_p(@root)
      end

      def read_output(name)
        path = output_path(name)
        return nil unless File.file?(path)
        JSON.parse(File.read(path, mode: "r:bom|utf-8"))
      end

      def output_path(name)
        File.join(outputs_path, "#{name}.json")
      end

      def write_output(name, payload)
        @mutex.synchronize do
          ensure_root
          FileUtils.mkdir_p(outputs_path)
          path = output_path(name)
          temporary = "#{path}.tmp.#{Process.pid}.#{Thread.current.object_id}"
          File.open(temporary, "w:utf-8") do |file|
            file.write(JSON.pretty_generate(payload), "\n")
            file.flush
            file.fsync
          end
          File.rename(temporary, path)
        end
        nil
      end

      def csv_export_path(name)
        FileUtils.mkdir_p(outputs_path)
        File.join(outputs_path, "#{name}.csv")
      end

      def write_csv(name, rows)
        path = csv_export_path(name)
        temporary = "#{path}.tmp.#{Process.pid}.#{Thread.current.object_id}"
        headers = rows.empty? ? [] : rows.first.keys
        File.open(temporary, "w:utf-8") do |file|
          csv = CSV.new(file, headers: headers, write_headers: !headers.empty?)
          begin
            rows.each { |row| csv << row }
          ensure
            csv.close
          end
        end
        File.rename(temporary, path)
        nil
      end

      def read_csv_export(name)
        path = File.join(outputs_path, "#{name}.csv")
        return nil unless File.file?(path)
        CSV.read(path, headers: true)
      end

      def list_outputs
        return [] unless File.directory?(outputs_path)
        Dir.children(outputs_path)
           .select { |name| name.end_with?(".json") }
           .sort
           .map { |name| name.delete_suffix(".json") }
      end
    end
  end
end
