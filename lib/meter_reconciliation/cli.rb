# frozen_string_literal: true

require "optparse"

module MeterReconciliation
  class CLI
    BANNER = <<~HELP
      meter-ledger — 计量累计产量增量核对、重启/勘误重算与批次版本归档

      用法:
        meter-ledger init-demo [DIR]              生成验收用例目录（默认 ./meter-ledger-demo）
        meter-ledger run --case DIR --out DIR     导入用例并出具全部批次版本与归档
        meter-ledger versions --store FILE        列出快照中的批次版本
        meter-ledger show --store FILE --version ID
        meter-ledger diff --store FILE --from ID --to ID
        meter-ledger archive --store FILE [--version ID] --out DIR
        meter-ledger acceptance                   运行内置验收场景（无需外部数据）
        meter-ledger help

      用例目录约定:
        devices.csv  work_orders.csv  restart_results.csv
        terminal_events.csv  handover_supplement.csv
        corrections/*.csv（迟到获准勘误，在首期下游确认后生效）
    HELP

    def self.run(argv)
      new(argv).execute
    end

    def initialize(argv)
      @argv = argv
    end

    def execute
      command = @argv.shift || "help"
      case command
      when "init-demo" then init_demo
      when "run" then run_case
      when "versions" then versions
      when "show" then show_version
      when "diff" then diff_versions
      when "archive" then archive
      when "acceptance" then run_acceptance
      when "help", "-h", "--help" then puts BANNER
      else
        warn "未知命令: #{command}\n\n#{BANNER}"
        exit 2
      end
    end

    private

    def init_demo
      dir = @argv.first || File.join(Dir.pwd, "meter-ledger-demo")
      DemoFixture.write_case(dir)
      puts "已生成验收用例: #{dir}"
      puts "运行: ruby -Ilib exe/meter-ledger run --case #{dir} --out #{dir}/out"
    end

    def run_case
      options = { case_dir: nil, out_dir: nil }
      parser = OptionParser.new do |opts|
        opts.on("--case DIR") { |value| options[:case_dir] = value }
        opts.on("--out DIR") { |value| options[:out_dir] = value }
      end
      parser.parse!(@argv)
      raise OptionParser::MissingArgument, "需要 --case DIR" unless options[:case_dir]
      raise ArgumentError, "用例目录不存在: #{options[:case_dir]}" unless Dir.exist?(options[:case_dir])

      out_dir = options[:out_dir] || File.join(options[:case_dir], "out")
      ledger = Ledger.new
      load_case(ledger, options[:case_dir])

      first = ledger.build_batch(
        kind: "daily_report",
        trigger: "终端事件清单、交班补票与两份重开结果导入后的首期日报"
      )
      ledger.acknowledge(first.id, party: "总账（下游已确认）")
      puts "已出具首期批次 #{first.id}：已确认新增合计 #{first.confirmed_total}，" \
           "待确认组 #{first.pending_group_keys.join(",") || "无"}"

      correction_files = Dir.glob(File.join(options[:case_dir], "corrections", "*.csv")).sort
      correction_files.each { |path| ledger.load_corrections_csv(path) }
      approved = ledger.corrections.select(&:approved?)
      if approved.any?
        scope = ledger.affected_groups_for(approved)
        correction_ids = approved.map(&:correction_id).join(",")
        latest = ledger.build_batch(
          kind: "correction",
          trigger: "迟到获准勘误 #{correction_ids}，仅重算受影响周期 #{scope.join(",")}",
          recompute: scope
        )
        puts "已出具勘误批次 #{latest.id}（父版本 #{latest.parent_id}）：" \
             "替换 #{latest.replacements.size} 条，变更明细 #{first.diff_against(latest).changed_keys.size} 条"
      end

      ReportWriter.write_all(ledger, out_dir)
      puts "归档与报告已写入: #{out_dir}"
      puts "  - batches.csv / increments_<版本>.csv / diff_*.csv / replacements_*.csv"
      puts "  - archive_increments.csv / archive_pending_reasons.csv / source_documents.csv"
      puts "  - receipts.csv / reread_metrics.csv / downstream_confirmations.csv / SUMMARY.md"
    end

    def load_case(ledger, case_dir)
      load_paths(ledger, device_paths(case_dir), "机台名册") { |path| ledger.load_devices_csv(path) }
      load_paths(ledger, work_order_paths(case_dir), "工单") { |path| ledger.load_work_orders_csv(path) }
      load_paths(ledger, restart_paths(case_dir), "重启结果") { |path| ledger.load_restarts_csv(path) }

      event_files = [
        File.join(case_dir, "terminal_events.csv"),
        File.join(case_dir, "handover_supplement.csv"),
        File.join(case_dir, "supplement.csv")
      ]
      event_files.concat(Dir.glob(File.join(case_dir, "events", "*.csv")).sort)
      event_files.concat(Dir.glob(File.join(case_dir, "supplements", "*.csv")).sort)
      event_files.concat(Dir.glob(File.join(case_dir, "**", "*event*.csv")).sort)
      event_files.concat(Dir.glob(File.join(case_dir, "**", "*事件*.csv")).sort)
      event_files = event_files.select { |path| File.file?(path) }.uniq
      load_paths(ledger, event_files, "终端事件") do |path|
        summary = ledger.load_events_csv(path)
        puts "导入事件 #{File.basename(path)}：共 #{summary[:rows]} 行，" \
             "新收件 #{summary[:accepted]}，去重 #{summary[:duplicates]}"
        summary
      end
    end

    def device_paths(case_dir)
      [
        File.join(case_dir, "devices.csv"),
        *Dir.glob(File.join(case_dir, "devices", "*.csv")),
        *Dir.glob(File.join(case_dir, "*device*.csv"))
      ].select { |path| File.file?(path) }.uniq
    end

    def work_order_paths(case_dir)
      [
        File.join(case_dir, "work_orders.csv"),
        File.join(case_dir, "work_order.csv"),
        *Dir.glob(File.join(case_dir, "work_orders", "*.csv")),
        *Dir.glob(File.join(case_dir, "*work_order*.csv")),
        *Dir.glob(File.join(case_dir, "*工单*.csv"))
      ].select { |path| File.file?(path) }.uniq
    end

    def restart_paths(case_dir)
      [
        File.join(case_dir, "restart_results.csv"),
        File.join(case_dir, "restarts.csv"),
        *Dir.glob(File.join(case_dir, "restart_results", "*.csv")),
        *Dir.glob(File.join(case_dir, "restart-results", "*.csv")),
        *Dir.glob(File.join(case_dir, "restarts", "*.csv")),
        *Dir.glob(File.join(case_dir, "*restart*.csv")),
        *Dir.glob(File.join(case_dir, "*重启*.csv")),
        *Dir.glob(File.join(case_dir, "*重开*.csv"))
      ].select { |path| File.file?(path) }.uniq
    end

    def load_paths(ledger, paths, label)
      paths.each do |path|
        count = yield(path)
        puts "载入#{label} #{File.basename(path)}：#{count} 条" if count.is_a?(Numeric)
      end
    end

    def store_path_option
      options = {}
      parser = OptionParser.new do |opts|
        opts.on("--store FILE") { |value| options[:store] = value }
      end
      parser.parse!(@argv)
      raise OptionParser::MissingArgument, "需要 --store FILE" unless options[:store]
      options[:store]
    end

    def versions
      store_path = store_path_option
      ledger = Ledger.load_json(store_path)
      ledger.store.history.each do |version|
        puts [
          version.id, version.kind, version.created_at, "parent=#{version.parent_id || "-"}",
          "total=#{version.confirmed_total}", "pending=#{version.pending_group_keys.size}",
          "replacements=#{version.replacements.size}"
        ].join("\t")
      end
    end

    def show_version
      options = { store: nil, version: nil }
      parser = OptionParser.new do |opts|
        opts.on("--store FILE") { |value| options[:store] = value }
        opts.on("--version ID") { |value| options[:version] = value }
      end
      parser.parse!(@argv)
      ledger = Ledger.load_json(options[:store])
      version = ledger.version(options[:version])
      puts CsvIo.write_csv_str(
        ReportWriter::LINE_HEADERS,
        version.lines.map { |line| ReportWriter.line_row(line) }
      )
    end

    def diff_versions
      options = { store: nil, from: nil, to: nil }
      parser = OptionParser.new do |opts|
        opts.on("--store FILE") { |value| options[:store] = value }
        opts.on("--from ID") { |value| options[:from] = value }
        opts.on("--to ID") { |value| options[:to] = value }
      end
      parser.parse!(@argv)
      ledger = Ledger.load_json(options[:store])
      diff = ledger.diff(options[:from], options[:to])
      headers = %w[line_key change old_reading new_reading old_increment new_increment]
      puts CsvIo.write_csv_str(
        headers,
        diff.entries.map do |entry|
          {
            "line_key" => entry.line_key, "change" => entry.change,
            "old_reading" => entry.old_line&.reading, "new_reading" => entry.new_line&.reading,
            "old_increment" => entry.old_line&.increment, "new_increment" => entry.new_line&.increment
          }
        end
      )
    end

    def archive
      options = { store: nil, version: nil, out: nil }
      parser = OptionParser.new do |opts|
        opts.on("--store FILE") { |value| options[:store] = value }
        opts.on("--version ID") { |value| options[:version] = value }
        opts.on("--out DIR") { |value| options[:out] = value }
      end
      parser.parse!(@argv)
      ledger = Ledger.load_json(options[:store])
      out_dir = options[:out] || File.join(File.dirname(options[:store]), "archive")
      version_id = ReportWriter.write_archive(ledger, out_dir, options[:version])
      puts "归档已写入 #{out_dir}（版本 #{version_id}）"
    end

    def run_acceptance
      runner = File.expand_path("../../acceptance/run_acceptance.rb", __dir__)
      unless File.file?(runner)
        warn "找不到验收脚本: #{runner}"
        exit 2
      end
      load runner
      exit MeterReconciliation::Acceptance.run! ? 0 : 1
    end
  end
end
