# frozen_string_literal: true

require 'optparse'
require 'rbconfig'

module DailyInventory
  # Command line surface:
  #   demo                         Run the deterministic story with a scripted transport
  #   run --config PATH           Run an arbitrary JSON plan over real HTTP (HTTParty)
  #   run-live --old URL --backup URL
  #                                Run the canonical three-window plan against live stations
  #   mock [--port N] [--no-conflict]
  #                                Serve the story's old+backup stations locally
  #   window KEY [--open]          Print/open a window's HTML deliverable
  #   history KEY                  Print a window's independent JSONL history path
  #   acceptance                   Run the dependency-free acceptance suite
  module CLI
    module_function

    DEFAULT_OUTPUT = File.expand_path('../../daily_reports', __dir__)
    ACCEPTANCE_SCRIPT = File.expand_path('../../daily_inventory/acceptance.rb', __dir__)

    def start(argv)
      command = argv.shift || 'demo'
      exit_code =
        case command
        when 'demo' then run_demo(argv)
        when 'run' then run_config(argv)
        when 'run-live' then run_live(argv)
        when 'mock' then MockStation.run_cli(argv)
        when 'window' then show_window(argv)
        when 'history' then show_history(argv)
        when 'acceptance' then run_acceptance
        when 'help', '-h', '--help' then puts help_text
        else
          warn "daily-inventory: unknown command `#{command}'"
          puts help_text
          2
        end
      exit_code || 0
    rescue SystemExit => e
      e.status
    rescue StandardError => e
      warn "daily-inventory failed: #{e.class}: #{e.message}"
      warn e.backtrace.first(8).join("\n") if ENV['DAILY_INVENTORY_DEBUG']
      1
    end

    def run_demo(argv)
      options = { output: DEFAULT_OUTPUT, conflict: true, fail_on_conflict: false }
      parser = OptionParser.new do |opts|
        opts.banner = 'Usage: daily-inventory demo [options]'
        opts.on('--output DIR', 'Output directory (default: daily_reports)') { |value| options[:output] = value }
        opts.on('--[no-]conflict', 'Script different (default) or identical 甲周二 contents') { |value| options[:conflict] = value }
        opts.on('--fail-on-conflict', 'Exit with code 3 when a window is in conflict') { options[:fail_on_conflict] = true }
      end
      parser.parse!(argv)

      config = Scenario.plan_config(conflict: options[:conflict])
      transport = ScriptedTransport.from_config(config)
      result = Runner.new(config, options[:output], transport: transport).run!
      print_report(result)
      return 3 if options[:fail_on_conflict] && result.conflict?
      return 1 if result.unresolved?
      0
    end

    def run_config(argv)
      options = { output: nil, transport: 'http', fail_on_conflict: false }
      config_path = nil
      parser = OptionParser.new do |opts|
        opts.banner = 'Usage: daily-inventory run --config PATH [options]'
        opts.on('--config PATH', 'JSON run plan (windows + sources)') { |value| config_path = value }
        opts.on('--output DIR', 'Output directory') { |value| options[:output] = value }
        opts.on('--transport NAME', %w[http scripted], 'HTTP transport (default: http)') { |value| options[:transport] = value }
        opts.on('--fail-on-conflict') { options[:fail_on_conflict] = true }
      end
      parser.parse!(argv)
      raise ArgumentError, '--config is required' if config_path.nil? || File.file?(config_path) == false

      config = JSON.parse(File.read(config_path))
      output = options[:output] || config['output'] || DEFAULT_OUTPUT
      transport = options[:transport] == 'scripted' ? ScriptedTransport.from_config(config) : HttpartyTransport.new
      result = Runner.new(config, output, transport: transport).run!
      print_report(result)
      return 3 if options[:fail_on_conflict] && result.conflict?
      return 1 if result.unresolved?
      0
    end

    def run_live(argv)
      options = { old: ENV['DAILY_REPORT_OLD_URL'], backup: ENV['DAILY_REPORT_BACKUP_URL'],
                  output: DEFAULT_OUTPUT, fail_on_conflict: false }
      parser = OptionParser.new do |opts|
        opts.banner = 'Usage: daily-inventory run-live --old URL --backup URL [options]'
        opts.on('--old URL', 'Old station base URL') { |value| options[:old] = value }
        opts.on('--backup URL', 'Backup station base URL') { |value| options[:backup] = value }
        opts.on('--output DIR') { |value| options[:output] = value }
        opts.on('--fail-on-conflict') { options[:fail_on_conflict] = true }
      end
      parser.parse!(argv)
      raise ArgumentError, '--old and --backup URLs are required (or set DAILY_REPORT_OLD_URL / DAILY_REPORT_BACKUP_URL)' if options[:old].nil? || options[:backup].nil?

      config = Scenario.live_config(old_base: options[:old], backup_base: options[:backup])
      result = Runner.new(config, options[:output], transport: HttpartyTransport.new).run!
      print_report(result)
      return 3 if options[:fail_on_conflict] && result.conflict?
      return 1 if result.unresolved?
      0
    end

    def show_window(argv)
      key = argv.shift
      options = { output: DEFAULT_OUTPUT, open: false }
      parser = OptionParser.new do |opts|
        opts.on('--output DIR') { |value| options[:output] = value }
        opts.on('--open', 'Open the HTML page in the default browser') { options[:open] = true }
      end
      parser.parse!(argv)
      raise ArgumentError, 'window key is required, e.g. jia-tuesday' if key.nil?
      path = File.expand_path(File.join(options[:output], 'windows', "#{Codes.slug(key)}.html"))
      raise "window deliverable not found: #{path}" unless File.file?(path)
      puts path
      if options[:open] && RUBY_PLATFORM.include?('darwin')
        system('open', path)
      end
      0
    end

    def show_history(argv)
      key = argv.shift
      options = { output: DEFAULT_OUTPUT, print: false }
      parser = OptionParser.new do |opts|
        opts.on('--output DIR') { |value| options[:output] = value }
        opts.on('--print', 'Print the JSONL history contents') { options[:print] = true }
      end
      parser.parse!(argv)
      raise ArgumentError, 'window key is required, e.g. jia-tuesday' if key.nil?
      path = File.expand_path(File.join(options[:output], 'history', "#{Codes.slug(key)}.jsonl"))
      raise "history not found: #{path}" unless File.file?(path)
      if options[:print]
        puts File.read(path)
      else
        puts path
      end
      0
    end

    def run_acceptance
      raise "acceptance script missing: #{ACCEPTANCE_SCRIPT}" unless File.file?(ACCEPTANCE_SCRIPT)
      exec(RbConfig.ruby, ACCEPTANCE_SCRIPT)
    end

    def print_report(result)
      puts "DailyInventory run complete"
      puts "  output : #{result.output_dir}"
      puts "  http   : #{result.transport.requests.size} request(s) to #{result.transport.class.name}"
      result.reconciliation.window_results.each do |window|
        entry = window.ledger_entry
        extra =
          if entry
            "arrivals=#{entry.arrival_count} contents=#{entry.content_groups.size} bookings=1"
          else
            'no ledger entry'
          end
        req = window.request_count
        puts format('  - %-8s %-22s requests=%d %s', window.key, window.status, req, extra)
      end
      failed = result.summary['invariants'].reject { |_name, ok| ok }
      if failed.empty?
        puts "  invariants: all #{result.summary['invariants'].size} invariants held"
      else
        puts '  invariants NOT held:'
        failed.each { |name, _| puts "    - #{name}" }
      end
      puts '  deliverables:'
      result.reconciliation.window_results.each do |window|
        slug = Codes.slug(window.key)
        puts "    windows/#{slug}.html"
        puts "    history/#{slug}.jsonl"
      end
      puts '    index.html  ledger.json  ledger.csv  run-evidence.json  summary.json'
    end

    def help_text
      <<~HELP
        daily-inventory — 日报按地区和日期追库存的三窗交付对账工具

        Commands:
          demo                 运行题面内置的确定性场景（脚本传输，无需网络）
          run --config PATH    按 JSON 计划用 HTTParty 发起真实请求
          run-live --old URL --backup URL
                               对真实旧站/备用站运行标准三窗计划
          mock [--port N]      启动题面场景的本地模拟站点（旧站+备用站）
          window KEY [--open]  查看某窗 HTML 交付结果路径（--open 用浏览器打开）
          history KEY [--print]
                               查看某窗独立 JSONL 历史
          acceptance           运行无依赖验收脚本
          help                 显示本帮助

        Window keys: jia-monday（甲周一）, jia-tuesday（甲周二）, yi-tuesday（乙周二）
      HELP
    end
  end
end
