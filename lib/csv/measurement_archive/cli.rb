# frozen_string_literal: true

require "json"
require "optparse"

require "csv"
require_relative "../measurement_archive" unless defined?(CSV::MeasurementArchive)

class CSV
  class MeasurementArchive
    # Command line interface:
    #
    #   csv-measurement-archive ingest ARCHIVE BATCH PROFILE --station A FILE
    #   csv-measurement-archive status ARCHIVE PROFILE...
    #   csv-measurement-archive publish ARCHIVE PROFILE --station B --batch ID
    #   csv-measurement-archive trace ARCHIVE PROFILE --station B [--batch ID]
    #   csv-measurement-archive reopen ARCHIVE PROFILE
    #   csv-measurement-archive impact ARCHIVE PROFILE --batch ID
    #
    # Profiles are JSON files. The archive directory holds journal.jsonl and
    # outputs/*.json, *.csv.
    class CLI
      def self.run(argv, out: $stdout, err: $stderr)
        status = new(out: out, err: err).run(argv)
        status
      rescue Error, OptionParser::ParseError => error
        err.puts("error: #{error.message}")
        1
      end

      def initialize(out:, err:)
        @out = out
        @err = err
      end

      def run(argv)
        command = argv.shift
        case command
        when "ingest"
          ingest(argv)
        when "status"
          status(argv)
        when "publish"
          publish(argv)
        when "trace"
          trace(argv)
        when "reopen"
          reopen(argv)
        when "impact"
          impact(argv)
        when "help", "-h", "--help", nil
          @out.puts(usage)
          0
        else
          raise OptionParser::ParseError, "unknown command #{command.inspect}"
        end
      end

      private

      def usage
        <<~USAGE
          Usage:
            csv-measurement-archive ingest ARCHIVE --profiles DIR --station A --file FILE [--batch ID]
            csv-measurement-archive status ARCHIVE --profiles DIR
            csv-measurement-archive publish ARCHIVE --profiles DIR --station B [--batch ID]
            csv-measurement-archive trace ARCHIVE --profiles DIR --station B [--batch ID]
            csv-measurement-archive reopen ARCHIVE --profiles DIR
            csv-measurement-archive impact ARCHIVE --profiles DIR --batch ID

          Profiles are JSON files named <station>.json in the profiles directory.
        USAGE
      end

      def ingest(argv)
        options = parse(argv, %w[profiles station file batch])
        archive = build_archive(options)
        receipt = archive.ingest(
          options["file"],
          options["station"],
          batch_id: options["batch"],
        )
        emit({
          "receipt_key" => receipt["receipt_key"],
          "batch_id" => receipt["batch_id"],
          "station" => receipt["station"],
          "readings_count" => receipt["readings_count"],
          "source_digest" => receipt["source_digest"],
        })
      end

      def status(argv)
        options = parse(argv, %w[profiles])
        archive = build_archive(options)
        state = archive.snapshot
        emit({
          "state_digest" => state["state_digest"],
          "totals" => state["totals"],
          "pending" => state["pending"].map { |group| group["item"] },
          "conflicts" => state["conflicts"].map { |group| group["item"] },
          "missing" => state["missing"].map { |group| group["item"] },
        })
      end

      def publish(argv)
        options = parse(argv, %w[profiles station batch])
        archive = build_archive(options)
        publication = archive.publish_to(options["station"],
                                         batch_id: options["batch"])
        emit({
          "batch_id" => publication["batch_id"],
          "station" => publication["station"],
          "rows" => publication["rows"].size,
          "excluded" => publication["excluded"].map do |entry|
            {
              "item" => entry["item"],
              "status" => entry["status"],
              "reason" => entry["reason"],
            }
          end,
        })
      end

      def trace(argv)
        options = parse(argv, %w[profiles station batch])
        archive = build_archive(options)
        emit(archive.trace_publication(options["station"],
                                       batch_id: options["batch"]))
      end

      def reopen(argv)
        options = parse(argv, %w[profiles])
        archive = build_archive(options)
        emit(archive.reopen)
      end

      def impact(argv)
        options = parse(argv, %w[profiles batch])
        archive = build_archive(options)
        emit(archive.impact(options["batch"]))
      end

      def parse(argv, allowed)
        options = {}
        parser = OptionParser.new
        allowed.each do |name|
          parser.on("--#{name} VALUE") { |value| options[name] = value }
        end
        parser.parse!(argv)
        unless argv.size == 1
          raise OptionParser::ParseError, "ARCHIVE path is required"
        end
        options["archive"] = argv.shift
        options
      end

      def build_archive(options)
        profiles = load_profiles(options.fetch("profiles"))
        CSV::MeasurementArchive.open(options.fetch("archive"), profiles)
      end

      def load_profiles(directory)
        unless File.directory?(directory)
          raise ProfileError, "profiles directory not found: #{directory.inspect}"
        end
        Dir.glob(File.join(directory, "*.json")).sort.each_with_object({}) do |path, hash|
          profile = JSON.parse(File.read(path, mode: "r:bom|utf-8"))
          id = profile["id"] || File.basename(path, ".json")
          profile["id"] ||= id
          hash[id] = profile
        end
      end

      def emit(payload)
        @out.puts(JSON.pretty_generate(payload))
        0
      end
    end
  end
end
