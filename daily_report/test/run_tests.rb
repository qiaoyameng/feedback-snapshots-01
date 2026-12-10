#!/usr/bin/env ruby
# frozen_string_literal: true

require_relative "../lib/daily_report"
require "tmpdir"
require "rbconfig"

module DailyReportTest
  module Harness
    @checks = 0
    @failures = []

    module_function

    def check(condition, label)
      @checks += 1
      if condition
        puts "  PASS  #{label}"
      else
        @failures << label
        puts "  FAIL  #{label}"
      end
    end

    def equal(expected, actual, label)
      check(expected == actual, "#{label} | expected=#{expected.inspect} actual=#{actual.inspect}")
    end

    def finish
      puts
      puts "测试结果：#{@checks} 项断言，#{@failures.size} 项失败"
      if @failures.empty?
        puts "全部通过。"
        exit 0
      else
        puts "失败项："
        @failures.each { |label| puts "  - #{label}" }
        exit 1
      end
    end
  end

  module_function

  def build_in_temp(label)
    dir = Dir.mktmpdir("daily-report-#{label}-")
    result = DailyReport::Pipeline.new(output_dir: dir).run
    [dir, result]
  end

  def tree_fingerprint(dir)
    files = {}
    Dir.glob(File.join(dir, "**", "*")).select { |path| File.file?(path) }.each do |path|
      relative = path.delete_prefix(dir + "/")
      files[relative] = DailyReport::Support.sha256_file(path)
    end
    files.sort.to_h
  end

  def run
    puts "== 1. 端到端构建 + 场景不变量（临时目录 A） =="
    dir_a, result_a = build_in_temp("a")
    begin
      checks = DailyReport::Invariants.verify_outputs!(dir_a)
      Harness.check(true, "Invariants.verify_outputs! 全部通过（#{checks.count { |line| line.start_with?('PASS') }} 条检查）")
    rescue StandardError => e
      Harness.check(false, "Invariants.verify_outputs! 抛出错误: #{e.message}")
    end

    puts "== 2. 关键计数（直接读产物） =="
    v1 = DailyReport::Support.load_json(File.join(dir_a, DailyReport::Invariants::V1_RELATIVE))
    v2 = DailyReport::Support.load_json(File.join(dir_a, DailyReport::Invariants::V2_RELATIVE))
    resend = DailyReport::Support.load_json(File.join(dir_a, DailyReport::Invariants::RESEND_RELATIVE))

    count_store = lambda do |report, store_id|
      report["rows"].count { |row| row["store_id"] == store_id }
    end
    Harness.equal(4, count_store.call(v1, DailyReport::Invariants::JIA_OLD_ID), "旧日报甲区原 ID 4 件")
    Harness.equal(6, count_store.call(v1, DailyReport::Invariants::YI_ID), "旧日报乙区 6 件")
    Harness.equal(1, v1["pending_rows"].size, "旧日报缺区行 1 条")
    Harness.equal(4, count_store.call(v2, DailyReport::Invariants::JIA_NEW_ID), "新版甲区新 ID 4 件")
    Harness.equal(0, count_store.call(v2, DailyReport::Invariants::JIA_OLD_ID), "新版甲区原 ID 0 件")
    Harness.equal(6, count_store.call(v2, DailyReport::Invariants::YI_ID), "新版乙区仍 6 件")
    Harness.equal(1, v2["pending_rows"].size, "新版缺区行仍 1 条")
    Harness.equal(DailyReport::Invariants::JIA_ITEM_IDS,
                  v2["rows"].select { |row| row["store_id"] == DailyReport::Invariants::JIA_NEW_ID }
                        .map { |row| row["item_id"] }.sort,
                  "新 ID 下恰为原甲区 4 件")
    Harness.equal(4, resend["corrections"].size, "重发包更正 4 条")

    puts "== 3. 财务旧副本重开仍见旧归属 =="
    reopen_text = DailyReport::ReportRender.reopen_text(v1)
    Harness.check(reopen_text.include?(DailyReport::Invariants::JIA_OLD_ID), "重开文本含甲区原 ID")
    Harness.check(reopen_text.include?("4 件"), "重开文本显示甲区 4 件")
    Harness.check(!reopen_text.include?(DailyReport::Invariants::JIA_NEW_ID), "重开文本不含更名后新 ID")
    raw_v1 = File.binread(File.join(dir_a, DailyReport::Invariants::V1_RELATIVE))
    Harness.check(!raw_v1.include?(DailyReport::Invariants::JIA_NEW_ID), "v1 快照字节中不含新 ID")

    cli_output = `#{RbConfig.ruby} #{File.join(DailyReport::PROJECT_ROOT, "bin", "daily_report")} reopen v1 --output #{dir_a} 2>&1`
    Harness.check($?.success?, "CLI reopen 命令退出码 0")
    Harness.check(cli_output.include?(DailyReport::Invariants::JIA_OLD_ID) && !cli_output.include?(DailyReport::Invariants::JIA_NEW_ID),
                  "CLI reopen 输出旧归属且无新 ID")

    puts "== 4. 构建确定性（两次构建产物逐文件哈希一致） =="
    dir_b, = build_in_temp("b")
    fingerprint_a = tree_fingerprint(dir_a)
    fingerprint_b = tree_fingerprint(dir_b)
    Harness.equal(fingerprint_b.keys.sort, fingerprint_a.keys.sort, "两次构建文件集合一致")
    diffs = fingerprint_a.keys.select { |path| fingerprint_a[path] != fingerprint_b[path] }
    Harness.equal([], diffs, "所有产物哈希一致（确定性构建）")

    puts "== 5. 更名影响选择的范围控制（合成用例） =="
    order = {
      "rename_order_id" => "RENAME-TEST",
      "designated_business_dates" => ["2026-12-08"],
      "old_store_id" => "OLD-JIA",
      "new_store_id" => "NEW-JIA",
      "district" => "甲区",
      "signed_at" => "2026-12-09T19:40:00+08:00"
    }
    synthetic_rows = [
      { "status" => "resolved", "business_date" => "2026-12-08", "store_id" => "OLD-JIA", "item_id" => "A001", "warehoused_at" => "2026-12-08T08:00:00+08:00" },
      { "status" => "resolved", "business_date" => "2026-12-08", "store_id" => "YI-OTHER", "item_id" => "B001", "warehoused_at" => "2026-12-08T09:00:00+08:00" },
      { "status" => "resolved", "business_date" => "2026-12-09", "store_id" => "OLD-JIA", "item_id" => "C001", "warehoused_at" => "2026-12-09T08:00:00+08:00" },
      { "status" => "pending_district_verification", "business_date" => "2026-12-08", "store_id" => nil, "item_id" => "D001", "warehoused_at" => "2026-12-08T10:00:00+08:00" }
    ]
    affected = DailyReport::RenameEngine.affected_rows(synthetic_rows, order).map { |row| row["item_id"] }
    Harness.equal(["A001"], affected, "仅选中同期间且挂原 ID 的行；乙区/其他期间/待核均排除")
    other_dates = DailyReport::RenameEngine.out_of_scope_business_dates(
      [{ "business_date" => "2026-12-08" }, { "business_date" => "2026-12-09" }], order
    )
    Harness.equal(["2026-12-09"], other_dates, "范围外期间被识别")

    puts "== 6. 交付目录 output/ 与代码内默认路径一致并通过校验 =="
    DailyReport::Pipeline.new(output_dir: DailyReport::DEFAULT_OUTPUT_DIR).run
    begin
      shipped_checks = DailyReport::Invariants.verify_outputs!(DailyReport::DEFAULT_OUTPUT_DIR)
      Harness.check(true, "交付目录 daily_report/output 通过全部不变量（#{shipped_checks.count { |line| line.start_with?('PASS') }} 条）")
    rescue StandardError => e
      Harness.check(false, "交付目录校验失败: #{e.message}")
    end

    FileUtils.rm_rf(dir_a)
    FileUtils.rm_rf(dir_b)
    Harness.finish
  end
end

DailyReportTest.run if __FILE__ == $PROGRAM_NAME || defined?(DailyReport::CLI)
