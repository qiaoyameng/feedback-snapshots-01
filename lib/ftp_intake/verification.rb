# frozen_string_literal: true

module FtpIntake
  # 核对输出器：同时写到标准输出和内存缓冲，结束时可落盘报告。
  class Reporter
    def initialize(io: $stdout)
      @io = io
      @buffer = []
    end

    def puts(message = "")
      line = message.to_s
      @io.puts(line)
      @buffer << line
    end

    def banner(title)
      puts
      puts "=" * 78
      puts title
      puts "=" * 78
    end

    def write_report(path)
      File.write(path, @buffer.join("\n") + "\n", encoding: "UTF-8")
    end
  end

  # 轻量断言收集器（不依赖 test-unit，可在受限环境直接运行）。
  class Checks
    attr_reader :passes, :failures

    def initialize(reporter)
      @reporter = reporter
      @passes = 0
      @failures = []
    end

    def check_eq(label, actual, expected)
      if actual == expected
        @passes += 1
        @reporter.puts "  ✅ #{label} => #{actual.inspect}"
      else
        @failures << label
        @reporter.puts "  ❌ #{label}\n     expected: #{expected.inspect}\n     actual:   #{actual.inspect}"
      end
    end

    def check_true(label, value)
      if value
        @passes += 1
        @reporter.puts "  ✅ #{label}"
      else
        @failures << label
        @reporter.puts "  ❌ #{label}（条件为假）"
      end
    end

    def summary
      @reporter.puts
      @reporter.puts "-" * 78
      @reporter.puts "核对结果：#{@passes} 项通过，#{@failures.size} 项失败"
      if @failures.any?
        @reporter.puts "失败项："
        @failures.each { |label| @reporter.puts "  - #{label}" }
      end
      @failures.empty?
    end
  end

  # 所有核对点共用的同一个库存查询打印入口。
  def self.print_query(reporter, inventory, site, dir, name)
    view = inventory.query(site, dir, name)
    recv_text = view.recv_no.nil? ? "-" : view.recv_no.to_s
    reporter.puts(
      "  [同一库存查询] #{site}/#{dir}/#{name} -> " \
      "status=#{view.status.to_s.ljust(7)} recv=#{recv_text.ljust(3)} basis=#{view.basis}"
    )
    if view.present?
      reporter.puts "      现行内容: #{view.content.inspect}"
      reporter.puts "      尾页记号: #{view.tail_mark.inspect}"
    end
    view.trail.each do |event|
      detail =
        case event["kind"]
        when "scan_completed"
          "清单完成 gen=#{event["generation"]} artifact=#{event["artifact"]} " \
            "replay=#{event["replay"]} names=#{event["names"].inspect} " \
            "digest=#{event["listing_digest"][0, 16]}"
        when "scan_failed"
          "清单中断 gen=#{event["generation"]} artifact=#{event["artifact"]} error=#{event["error"]}"
        when "absence_confirmed"
          "缺席确认 gen=#{event["generation"]} basis=#{event["basis"]}"
        when "absence_suppressed"
          "缺席抑制 scan_gen=#{event["scan_generation"]} last_recv=#{event["last_recv"]} " \
            "artifact=#{event["artifact"]}；#{event["reason"]}"
        when "mlsd_seen"
          "清单见件 gen=#{event["generation"]} artifact=#{event["artifact"]}"
        when "piece_received"
          "读到来件 recv=#{event["recv_no"]} tail=#{event["tail_mark"]} step=#{event["step"]}"
        when "piece_applied"
          "来件入账 recv=#{event["recv_no"]} basis=#{event["basis"]}"
        when "piece_stale"
          "旧件判滞 incoming_recv=#{event["incoming_recv"]} high_water=#{event["high_water"]}"
        when "piece_read_failed"
          "读取失败不改账 error=#{event["error"]}"
        when "ledger_saved"
          "老账写回 format=#{event["format"]} rows=#{event["rows"]}"
        when "mode_switch"
          "模式切换 #{event["from"]} -> #{event["to"]}（#{event["step"]}）"
        else
          event["kind"].to_s
        end
      reporter.puts "      └─ 证据##{event["log_seq"]} #{detail}"
    end
    view
  end
end
