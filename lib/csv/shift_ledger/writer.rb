# frozen_string_literal: true

require "fileutils"
require "stringio"
require_relative "time_util"

class CSV
  module ShiftLedger
    # Writes the transitional format with Ruby CSV.
    #
    # Outputs:
    # * current.csv         all current rows
    # * current-utc.csv     same rows re-openable in UTC order
    # * daily/YYYY-MM-DD.csv per business day, UTC-sorted
    # * history.csv         every published version, incl. old candidates
    # * patches/<rev>.csv   scoped correction output
    module Writer
      module_function

      def csv_text(rows, columns:)
        io = StringIO.new
        csv = CSV.new(io)
        csv << columns
        rows.each do |row|
          values = row.respond_to?(:to_row) ? row.to_row : row
          csv << columns.map { |column| values[column] }
        end
        io.string
      end

      def write_ledger_set_current(path, ledger_set)
        write_rows(path, ledger_set.current, columns: COLUMNS)
      end

      def write_ledger_set_history(path, ledger_set)
        write_rows(path, ledger_set.history, columns: HISTORY_COLUMNS)
      end

      def write_rows(path, rows, columns:)
        FileUtils.mkdir_p(File.dirname(path))
        File.write(path, csv_text(rows, columns: columns))
        path
      end

      def write_current(path, ledger)
        write_rows(path, ledger.current, columns: COLUMNS)
      end

      def write_current_utc_sorted(path, ledger)
        write_rows(path, utc_sorted(ledger.current), columns: COLUMNS)
      end

      def write_history(path, ledger)
        write_rows(path, ledger.history, columns: HISTORY_COLUMNS)
      end

      def write_daily(directory, ledger)
        FileUtils.mkdir_p(directory)
        ledger.current.group_by(&:business_date).sort_by(&:first).each do |date, rows|
          path = File.join(directory, "#{TimeUtil.format_date(date)}.csv")
          write_rows(path, utc_sorted(rows), columns: COLUMNS)
        end
        directory
      end

      # Per-day historical view: every version ever published for that day,
      # including superseded rows and original candidates.
      def write_daily_history(directory, ledger)
        FileUtils.mkdir_p(directory)
        ledger.history.group_by { |row| row.record.business_date }
              .sort_by(&:first).each do |date, rows|
          path = File.join(directory, "#{TimeUtil.format_date(date)}.csv")
          write_rows(path, rows, columns: HISTORY_COLUMNS)
        end
        directory
      end

      def write_patch(directory, ledger, correction)
        version = ledger.revise(correction)
        code = version.records.first.station.code
        write_rows(File.join(directory, "#{code}-#{version.revision_id}.csv"),
                   utc_sorted(version.records), columns: COLUMNS)
        write_rows(File.join(directory, "#{code}-#{version.revision_id}-scope.csv"),
                   scope_rows(ledger.patch_manifest(version)),
                   columns: %w[station business_date result_business_dates
                               addressed_dates utc_start utc_end record_ids
                               revision_id version])
        "#{code}-#{version.revision_id}"
      end

      def write_bundle(directory, ledger)
        FileUtils.mkdir_p(directory)
        write_current(File.join(directory, "current.csv"), ledger)
        write_current_utc_sorted(File.join(directory, "current-utc.csv"), ledger)
        write_history(File.join(directory, "history.csv"), ledger)
        write_daily(File.join(directory, "daily"), ledger)
        write_daily_history(File.join(directory, "daily-history"), ledger)
        directory
      end

      def scope_rows(manifest)
        manifest.flat_map do |station|
          station["dates"].map do |date|
            {
              "station" => station["station"],
              "business_date" => date["business_date"],
              "result_business_dates" => date["result_business_dates"].join("|"),
              "addressed_dates" => station["addressed_dates"].join("|"),
              "utc_start" => date["utc_start"],
              "utc_end" => date["utc_end"],
              "record_ids" => date["record_ids"].join("|"),
              "revision_id" => station["revision_id"],
              "version" => station["version"],
            }
          end
        end
      end

      def utc_sorted(rows)
        rows.sort_by do |row|
          [
            utc_sort_key(row),
            row.station.code,
            row.business_date.to_s,
            row.record_id.to_s,
          ]
        end
      end

      def utc_sort_key(row)
        return row.sort_utc if row.respond_to?(:sort_utc)

        value = row.respond_to?(:utc_reported_at) ? row.utc_reported_at : nil
        return value if value && !value.to_s.empty?

        candidate = row.candidates.first
        candidate ? candidate.utc_string : ""
      end
    end
  end
end
