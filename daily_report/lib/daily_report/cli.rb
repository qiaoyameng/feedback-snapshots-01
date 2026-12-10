require "optparse"

module DailyReport
  class CLI
    def self.run(argv)
      command = (argv.shift || "build").to_s
      case command
      when "build" then build(argv)
      when "verify" then verify(argv)
      when "reopen" then reopen(argv)
      when "test" then run_tests
      when "-h", "--help", "help" then help
      when "-v", "--version" then puts "daily_report #{VERSION}"; 0
      else
        warn "未知命令: #{command}（可用: build / verify / reopen / test / help）"
        2
      end
    end

    def self.build(argv)
      options = { data_dir: DEFAULT_DATA_DIR, output_dir: DEFAULT_OUTPUT_DIR, now: nil }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: daily_report build [选项]"
        opts.on("--data DIR", "门店档案/清单/回执/更名数据目录") { |value| options[:data_dir] = value }
        opts.on("--output DIR", "产物输出目录") { |value| options[:output_dir] = value }
        opts.on("--now TIME", "固定流水线时间（ISO8601，默认 2026-12-09T20:15:00+08:00）") { |value| options[:now] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)

      result = Pipeline.new(
        data_dir: options[:data_dir],
        output_dir: options[:output_dir],
        now: options[:now]
      ).run

      puts "日报合并流水线完成：#{result[:output_dir]}"
      puts "  v1 财务旧版：甲区原 ID #{Invariants::JIA_OLD_ID} #{result[:v1]['summary']['by_store'].find { |e| e['store_id'] == Invariants::JIA_OLD_ID }['item_count']} 件，" \
           "乙区 #{Invariants::YI_ID} #{result[:v1]['summary']['by_store'].find { |e| e['store_id'] == Invariants::YI_ID }['item_count']} 件，待核 #{result[:v1]['pending_rows'].size} 件"
      puts "  v2 新版：甲区新 ID #{Invariants::JIA_NEW_ID} #{result[:v2]['summary']['by_store'].find { |e| e['store_id'] == Invariants::JIA_NEW_ID }['item_count']} 件，" \
           "乙区 #{Invariants::YI_ID} #{result[:v2]['summary']['by_store'].find { |e| e['store_id'] == Invariants::YI_ID }['item_count']} 件，待核 #{result[:v2]['pending_rows'].size} 件"
      puts "  定向重发更正：#{result[:resend]['corrections'].size} 件（仅 #{result[:resend]['scope']['periods'].join('、')} 期间受影响归属）"
      puts
      puts result[:checks].join("\n")
      0
    end

    def self.verify(argv)
      options = { output_dir: DEFAULT_OUTPUT_DIR, data_dir: DEFAULT_DATA_DIR }
      parser = OptionParser.new do |opts|
        opts.banner = "用法: daily_report verify [选项]"
        opts.on("--output DIR", "待校验产物目录") { |value| options[:output_dir] = value }
        opts.on("--data DIR", "原始数据目录（用于交叉对齐）") { |value| options[:data_dir] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      checks = Invariants.verify_outputs!(options[:output_dir], data_dir: options[:data_dir])
      puts checks.join("\n")
      0
    end

    def self.reopen(argv)
      options = { output_dir: DEFAULT_OUTPUT_DIR, format: "text" }
      selector = nil
      parser = OptionParser.new do |opts|
        opts.banner = "用法: daily_report reopen [v1|v2|报告JSON路径] [选项]"
        opts.on("--output DIR", "产物目录") { |value| options[:output_dir] = value }
        opts.on("--format FORMAT", "text 或 json") { |value| options[:format] = value }
        opts.on("-h", "--help") { puts opts; exit 0 }
      end
      parser.parse!(argv)
      selector = argv.shift || "v1"

      path =
        if File.file?(selector)
          selector
        elsif selector == "v1"
          File.join(options[:output_dir], Invariants::V1_RELATIVE)
        elsif selector == "v2"
          File.join(options[:output_dir], Invariants::V2_RELATIVE)
        else
          raise ScenarioError, "无法识别的重开对象: #{selector}（可用 v1、v2 或 JSON 文件路径）"
        end

      report = Support.load_json(path)
      if options[:format] == "json"
        puts File.binread(path)
      else
        puts ReportRender.reopen_text(report)
      end
      0
    end

    def self.run_tests
      test_path = File.join(PROJECT_ROOT, "test", "run_tests.rb")
      unless File.file?(test_path)
        warn "测试文件不存在: #{test_path}"
        return 2
      end
      load test_path
      0
    end

    def self.help
      puts <<~HELP
        daily_report — 门店档案 × 上报清单 日报合并与更名重发

        用法:
          ruby bin/daily_report build [--data DIR] [--output DIR] [--now ISO8601]
          ruby bin/daily_report verify [--output DIR]
          ruby bin/daily_report reopen [v1|v2|报告路径] [--format text|json]
          ruby bin/daily_report test

        无参数等价于 build。完整说明见 daily_report/README.md。
      HELP
      0
    end
  end
end
