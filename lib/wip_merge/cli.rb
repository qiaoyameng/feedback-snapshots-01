# frozen_string_literal: true

require "optparse"
require_relative "../wip_merge"

module WipMerge
  class CLI
    def self.start(argv = ARGV)
      new.run(argv)
    end

    def run(argv)
      options = { output: nil, config: nil }
      parser = OptionParser.new do |opts|
        opts.banner = "Usage: ruby solution.rb [JOB_DIR] [OUTPUT_DIR] [options]"
        opts.separator ""
        opts.separator "Reconcile two factories' WIP re-inspection progress and emit the"
        opts.separator "per-shift completed / reworked / no-report joint report with full"
        opts.separator "occurrence traceability, supplement list, conflicts, cross-shift"
        opts.separator "link decisions and source read receipts."
        opts.on("-i", "--input DIR", "Job/source directory (default: ./data, then ./input, then ./examples/scenario/data)") { |v| options[:input] = v }
        opts.on("-o", "--output DIR", "Output directory (default: <JOB_DIR>/wip_output)") { |v| options[:output] = v }
        opts.on("-c", "--config FILE", "Optional wip_merge.yml role/site mapping") { |v| options[:config] = v }
        opts.on("-h", "--help", "Show this help") { puts opts; return 0 }
        opts.on("-v", "--version", "Show version") { puts WipMerge::VERSION; return 0 }
      end

      positional = parser.parse!(argv)
      job_dir = options[:input] || positional[0] || default_job_dir
      output_dir = options[:output] || positional[1]
      unless job_dir && File.directory?(job_dir)
        warn "WipMerge: job directory not found: #{job_dir.inspect}"
        warn parser.help
        return 2
      end

      config =
        if options[:config]
          WipMerge::Ingest.load_config(File.expand_path(options[:config]))
        elsif File.file?(File.join(job_dir, "wip_merge.yml"))
          WipMerge::Ingest.load_config(File.join(job_dir, "wip_merge.yml"))
        else
          {}
        end

      output_dir ||= File.join(job_dir, "wip_output")
      result = WipMerge.run(File.expand_path(job_dir), File.expand_path(output_dir), config)

      s = result.summary
      puts "WipMerge #{WipMerge::VERSION} complete"
      puts "  job        : #{File.expand_path(job_dir)}"
      puts "  output     : #{File.expand_path(output_dir)}"
      puts "  keys       : #{s[:total_keys]} (已完成 #{s[:completed]} / 已返工 #{s[:reworked]} / 无报告 #{s[:no_report]})"
      puts "  conflicts  : #{s[:conflicts]}"
      puts "  links      : #{s[:link_candidates]} candidates -> #{s[:merged]} merged, #{s[:independent]} independent"
      puts "  reopened   : #{s[:reopened_items]} item(s), of which #{s[:reopened_merged]} cross-shift merged"
      puts "  supplement : #{s[:supplement_rows]} row(s) for work orders #{s[:supplement_work_orders].join(", ")}"
      puts "  sources    : #{s[:source_files_read]} volumes read once (#{s[:events]} occurrences)"
      if result.ingestion.skipped.any?
        puts "  skipped    : #{result.ingestion.skipped.size} unparsed file(s) (see 读取范围.json)"
      end
      puts "  report     : #{File.join(File.expand_path(output_dir), "WIP联合进度报表.md")}"
      0
    rescue StandardError => e
      warn "WipMerge failed: #{e.class}: #{e.message}"
      warn e.backtrace.first(12).join("\n") if ENV["WIP_DEBUG"]
      1
    end

    def default_job_dir
      root = File.dirname(File.dirname(__dir__))
      [File.expand_path("data", Dir.pwd), File.expand_path("input", Dir.pwd),
       File.expand_path("examples/scenario/data", root)].find { |d| File.directory?(d) }
    end
  end
end
