#!/usr/bin/env ruby
# frozen_string_literal: true

# Terminal entry point for the data-dictionary Dry::Schema nested-rule
# regression.  Repeated execution is safe and deterministic: every run builds
# fresh in-process catalogs and leaves no state behind.
#
#   ruby regression/run.rb            # human-readable report, exit 0/1
#   ruby regression/run.rb --json     # machine-readable JSON report
#   ruby regression/run.rb --list     # list checks without running? (runs anyway)

require "pathname"
require "json"

REGRESSION_ROOT = Pathname(__dir__).dirname
$LOAD_PATH.unshift(File.expand_path("lib", __dir__))
$LOAD_PATH.unshift(REGRESSION_ROOT.join("lib").to_s)

require "data_dictionary_regression"
require "ddr/harness"

json_mode = ARGV.include?("--json")

def print_human(harness)
  report = harness.report
  width = 100

  puts "=" * width
  puts " Dry::Schema 数据字典嵌套规则一致性回归"
  puts " Ruby #{RUBY_VERSION} | dry-schema #{Dry::Schema::VERSION} | DDR #{DDR::VERSION}"
  puts " 工作目录: #{Dir.pwd}"
  puts "=" * width

  current_section = nil
  report.checks.each do |check|
    if check.section != current_section
      current_section = check.section
      puts
      puts "■ #{current_section}"
    end

    marker =
      case check.status
      when :passed then "PASS"
      when :failed then "FAIL"
      when :error then "ERROR"
      else "????"
      end

    line = format("  [%<marker>s] %<name>s  (%<ms>.1fms)",
                  marker: marker, name: check.name, ms: check.duration_ms)
    puts line

    if check.status != :passed
      puts "         #{check.detail.to_s.lines.map { |line| line.strip }.join("\n         ")}"
    end
  end

  puts
  puts "-" * width
  counts = report.counts
  summary = format(" 汇总: %<passed>d passed / %<failed>d failed / %<error>d error / 共 %<total>d 项, 耗时 %<duration>dms",
                    passed: counts[:passed].to_i,
                    failed: counts[:failed].to_i,
                    error: counts[:error].to_i,
                    total: report.checks.size,
                    duration: report.duration_ms.to_i)
  puts summary

  metrics = report.metrics
  if metrics[:scale_entries]
    puts
    puts " 规模与局部刷新:"
    puts "    实际入口 Processor 数量      : #{metrics[:scale_entries]}"
    puts "    依赖分组 (live/遮蔽/无依赖) : " \
         "#{metrics[:scale_groups][:target]} / #{metrics[:scale_groups][:shadow]} / #{metrics[:scale_groups][:untouched]}"
    puts "    刷新决策                     : #{metrics[:scale_refresh_counts].inspect}"
    puts "    同进程全量重建最佳耗时       : #{metrics[:scale_full_rebuild_ms]} ms"
    puts "    局部刷新最佳耗时             : #{metrics[:scale_local_refresh_ms]} ms " \
         "(samples #{metrics[:scale_local_times_ms].inspect})"
    puts format("    编译耗时比例 local/full      : %.3f  (阈值 < 0.500) %s",
                metrics[:scale_timing_ratio],
                metrics[:scale_timing_ratio] < 0.5 ? "OK" : "BREACH")
  end

  if metrics[:forensic_rows]
    puts
    puts " 历史回执取证分类:"
    metrics[:forensic_rows].each do |row|
      puts format("    %<id>s  %<status>s  matches=%<matches>s",
                 id: row[:id].to_s.ljust(6),
                 status: row[:status].to_s.ljust(26),
                 matches: row[:matches].inspect)
    end
  end

  puts "-" * width
  if report.ok?
    puts " 结果: 全部回归检查通过 (EXIT 0)"
  else
    puts " 结果: 存在失败/错误检查 (EXIT 1)"
  end
  puts "=" * width
end

begin
  harness = DDR::Harness.run

  if json_mode
    puts JSON.generate(harness.report.to_h)
  else
    print_human(harness)
  end

  # Best-effort artifacts for inspection; tmp/ is gitignored.
  begin
    require "fileutils"
    artifact_dir = REGRESSION_ROOT.join("tmp/regression")
    FileUtils.mkdir_p(artifact_dir)
    File.write(artifact_dir.join("report.json"), JSON.pretty_generate(harness.report.to_h))

    page = DDR::DocsPage.build(DDR::World.new)
    File.write(artifact_dir.join("dictionary_page.md"), page.render_markdown)
  rescue StandardError
    # Artifact writing must never affect the regression exit code.
  end

  exit(harness.report.ok? ? 0 : 1)
rescue StandardError => error
  warn "回归运行器自身发生异常: #{error.class}: #{error.message}"
  warn error.backtrace.first(20).join("\n")
  exit 2
end
