# frozen_string_literal: true

require "tmpdir"
require "fileutils"
require "open3"

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))
require "meter_reconciliation"

module MeterReconciliation
  module Acceptance
    class AssertionFailure < StandardError; end

    class Harness
      attr_reader :checks, :failures

      def initialize
        @checks = 0
        @failures = []
        @current_scenario = nil
      end

      def scenario(name)
        @current_scenario = name
        puts "\n=== #{name} ==="
        yield
        puts "  [PASS] #{name}"
      rescue AssertionFailure, StandardError => error
        @failures << [name, error]
        puts "  [FAIL] #{name}: #{error.class}: #{error.message}"
        puts error.backtrace.first(6).map { |line| "         #{line}" }.join("\n")
      ensure
        @current_scenario = nil
      end

      def check(description)
        @checks += 1
        yield(description)
      rescue AssertionFailure => error
        raise AssertionFailure, "#{description}: #{error.message}"
      end

      def assert_equal(expected, actual, description = nil)
        @checks += 1
        if expected != actual
          raise AssertionFailure, "#{description || "assert_equal"} expected=#{expected.inspect} " \
                                  "actual=#{actual.inspect}"
        end
      end

      def assert_nil(actual, description = nil)
        assert_equal(nil, actual, description)
      end

      def assert_not_nil(actual, description = nil)
        @checks += 1
        raise AssertionFailure, "#{description || "assert_not_nil"} expected non-nil" if actual.nil?
      end

      def assert_true(actual, description = nil)
        assert_equal(true, actual, description)
      end

      def assert_includes(collection, member, description = nil)
        @checks += 1
        unless collection.respond_to?(:include?) && collection.include?(member)
          raise AssertionFailure, "#{description || "assert_includes"} #{member.inspect} not in #{collection.inspect}"
        end
      end

      def assert_file_exists(path, description = nil)
        @checks += 1
        raise AssertionFailure, "#{description || "file"} missing: #{path}" unless File.file?(path)
      end

      def success?
        @failures.empty?
      end

      def report
        puts "\n----------------------------------------"
        puts "断言检查数: #{@checks}"
        if success?
          puts "验收场景: 全部通过（#{@checks} 项断言）"
        else
          puts "失败场景: #{@failures.size}"
          @failures.each { |name, error| puts "  - #{name}: #{error.message}" }
        end
      end
    end

    module_function

    def run!
      harness = Harness.new

      scenario_terminal_import(harness)
      scenario_hundred_events(harness)
      scenario_late_correction(harness)
      scenario_gating(harness)
      scenario_chinese_headers_and_old_reading_errata(harness)
      scenario_cli_end_to_end(harness)

      harness.report
      harness.success?
    end

    def scenario_terminal_import(h)
      h.scenario("A 终端事件清单 + 两份重开结果 + 交班补票去重 + 零产量 + 待补分组") do
        Dir.mktmpdir("gsb-a-") do |dir|
          DemoFixture.write_case(dir)
          ledger = Ledger.new
          ledger.load_devices_csv(File.join(dir, "devices.csv"))
          ledger.load_work_orders_csv(File.join(dir, "work_orders.csv"))
          ledger.load_restarts_csv(File.join(dir, "restart_results.csv"))
          main = ledger.load_events_csv(File.join(dir, "terminal_events.csv"))
          supplement = ledger.load_events_csv(File.join(dir, "handover_supplement.csv"))

          h.assert_equal(22, main[:rows], "主事件清单 22 行")
          h.assert_equal(22, main[:accepted], "主清单全部成为新收件")
          h.assert_equal(0, main[:duplicates], "主清单无重复")
          h.assert_equal(2, supplement[:rows], "补票文件 2 行")
          h.assert_equal(0, supplement[:accepted], "补票两行均为已存在真实事件")
          h.assert_equal(2, supplement[:duplicates], "补票去重 2 行")
          h.assert_equal(22, ledger.inbox.unique_event_count, "真实事件唯一数 22")
          h.assert_equal(22, ledger.inbox.receipt_count, "实际收件回执数 22")

          v1 = ledger.build_batch(kind: "daily_report", trigger: "A 首期日报")
          d01 = v1.group("D01|CYC-D01-20261210")
          d02 = v1.group("D02|CYC-D02-20261211")
          d03 = v1.group("D03|CYC-D03-20261211")
          d04 = v1.group("D04|CYC-D04-20261211")

          h.assert_equal("confirmed", d01.status, "D01 凭据齐全应确认")
          h.assert_equal(9, d01.lines.size, "D01 九笔事件逐笔出具")
          expected_d01 = {
            "E01" => [10, "confirmed", "work_order_opening", nil, 2],
            "E02" => [15, "confirmed", "previous_reading", nil, 3],
            "E03" => [0, "zero", "previous_reading", nil, 4],
            "E04" => [15, "confirmed", "previous_reading", nil, 5],
            "E05" => [12, "confirmed", "restart_reset", "RR-D01-01", 6],
            "E06" => [18, "confirmed", "previous_reading", nil, 7],
            "E07" => [15, "confirmed", "previous_reading", nil, 8],
            "E08" => [8, "confirmed", "restart_reset", "RR-D01-02", 9],
            "E09" => [12, "confirmed", "previous_reading", nil, 10]
          }
          d01.lines.each do |line|
            expected = expected_d01.fetch(line.event_no)
            h.assert_equal(expected[0], line.increment, "#{line.event_no} 增量")
            h.assert_equal(expected[1], line.status, "#{line.event_no} 状态")
            h.assert_equal(expected[2], line.baseline_kind, "#{line.event_no} 基线来源")
            h.assert_equal(expected[3], line.restart_id, "#{line.event_no} 重启记录")
            h.assert_equal("terminal_events.csv", File.basename(line.source.file),
                           "#{line.event_no} 原件文件")
            h.assert_equal(expected[4], line.source.row, "#{line.event_no} 原件行号")
          end
          h.assert_equal(105, d01.confirmed_total, "D01 周期新增合计（跨班界不重置、两次重启分段）")
          h.assert_equal(
            { "2026-12-10/A" => 25, "2026-12-10/B" => 45,
              "2026-12-11/C" => 23, "2026-12-11/A" => 12 },
            d01.shift_totals, "D01 按采集班次小计"
          )

          e03 = d01.lines.find { |line| line.event_no == "E03" }
          h.assert_true(e03.zero?, "E03 正常零产量保留为零增量")
          h.assert_equal("zero", e03.status, "零产量状态为 zero 而非缺报")

          h.assert_equal("confirmed", d02.status, "D02 完整组")
          h.assert_equal(35, d02.confirmed_total, "D02 合计 535-500")
          h.assert_equal({ "2026-12-11/A" => 20, "2026-12-11/B" => 15 }, d02.shift_totals)

          h.assert_equal("pending", d03.status, "D03 重启未确认应待补")
          codes = d03.pending_reason_codes
          h.assert_includes(codes, "unconfirmed_restart", "D03 待确认原因含未确认重启")
          h.assert_includes(codes, "unexplained_reading_drop", "D03 读数下降未解释")
          g01 = d03.lines.find { |line| line.event_no == "G01" }
          g02 = d03.lines.find { |line| line.event_no == "G02" }
          h.assert_equal(20, g01.increment, "D03 G01 正常增量")
          h.assert_equal("pending", g02.status, "D03 G02 下降行挂起")
          h.assert_includes(g02.pending_reasons, "unexplained_reading_drop")

          h.assert_equal("confirmed", d04.status, "D04 勘误前首期已确认")
          h.assert_equal(80, d04.confirmed_total, "D04 首期合计 1080-1000")

          h.assert_equal(220, v1.confirmed_total, "首期已确认总账 = D01 105 + D02 35 + D04 80")
          h.assert_equal(["D03|CYC-D03-20261211"], v1.pending_group_keys,
                         "待补组不进入已确认总数")
          h.assert_equal(22, v1.lines.size, "批次是含待补组的完整快照（22 笔）")
          h.assert_true(v1.complete?, "批次版本完整")

          out = File.join(dir, "out")
          ReportWriter.write_all(ledger, out)
          h.assert_file_exists(File.join(out, "batches.csv"))
          h.assert_file_exists(File.join(out, "increments_B0001.csv"))
          h.assert_file_exists(File.join(out, "archive_increments.csv"))
          h.assert_file_exists(File.join(out, "archive_pending_reasons.csv"))
          h.assert_file_exists(File.join(out, "source_documents.csv"))
          h.assert_file_exists(File.join(out, "receipts.csv"))
          h.assert_file_exists(File.join(out, "SUMMARY.md"))

          archive_csv = CSV.read(File.join(out, "archive_increments.csv"), headers: true)
          e05_row = archive_csv.find { |row| row["event_no"] == "E05" }
          h.assert_equal("restart_reset", e05_row["baseline_kind"], "归档 E05 标注重启基线")
          h.assert_equal("RR-D01-01", e05_row["restart_id"], "归档 E05 关联重启原件")
          h.assert_equal("terminal_events.csv", File.basename(e05_row["source_file"]),
                         "归档增量可回溯原件文件")

          pending_csv = CSV.read(File.join(out, "archive_pending_reasons.csv"), headers: true)
          pending_codes = pending_csv.map { |row| row["issue_code"] }.uniq
          h.assert_includes(pending_codes, "unconfirmed_restart", "归档列出待确认原因")
          h.assert_includes(pending_codes, "unexplained_reading_drop")

          ledger.save_json(File.join(dir, "snapshot.json"))
          reloaded = Ledger.load_json(File.join(dir, "snapshot.json"))
          h.assert_equal(1, reloaded.store.history.size, "快照保留一个版本")
          h.assert_equal(105, reloaded.version("B0001").group("D01|CYC-D01-20261210").confirmed_total,
                         "旧版快照可重新打开逐笔对账")

          ledger.confirm_restart("RR-D03-01")
          v2 = ledger.build_batch(kind: "supplement", trigger: "A2 D03 重启凭据补齐")
          d03_after = v2.group("D03|CYC-D03-20261211")
          h.assert_equal("confirmed", d03_after.status, "凭据补齐后 D03 确认")
          g02_after = d03_after.lines.find { |line| line.event_no == "G02" }
          h.assert_equal(150, g02_after.increment, "重启分段后 G02 = 150 - 0")
          h.assert_equal("restart_reset", g02_after.baseline_kind)
          h.assert_equal("RR-D03-01", g02_after.restart_id)
          h.assert_equal(170, d03_after.confirmed_total, "D03 补齐后合计 20+150")
          h.assert_equal(390, v2.confirmed_total, "全量确认总数 105+35+170+80")

          old_d03 = ledger.version("B0001").group("D03|CYC-D03-20261211")
          old_g02 = old_d03.lines.find { |line| line.event_no == "G02" }
          h.assert_equal("pending", old_d03.status, "旧版本 B0001 的 D03 仍为待补")
          h.assert_equal(-150, old_g02.increment, "旧版本数值不被新账改写")
        end
      end
    end

    def scenario_hundred_events(h)
      h.scenario("B 百份常态事件 + 一处回执丢失 + 恢复只产生一份实际收件") do
        Dir.mktmpdir("gsb-b-") do |dir|
          DemoFixture.write_hundred_case(dir)
          ledger = Ledger.new
          ledger.load_devices_csv(File.join(dir, "devices.csv"))
          ledger.load_work_orders_csv(File.join(dir, "work_orders.csv"))
          first = ledger.load_events_csv(File.join(dir, "events_hundred.csv"))

          h.assert_equal(100, first[:rows], "百份事件")
          h.assert_equal(100, first[:accepted], "首次投递全部收件")
          target_key = "D10|CYC-D10-1|B0047"
          target_receipt = ledger.inbox.receipt_for("D10", "CYC-D10-1", "B0047")
          h.assert_not_nil(target_receipt, "B0047 服务端已有实际收件回执")
          h.assert_equal(target_key, target_receipt.key)
          h.assert_equal(1, target_receipt.delivery_attempts, "首次投递一次")

          stored_event = ledger.inbox.event_for(target_key)
          h.assert_not_nil(stored_event, "提交成功的事件已落收件箱（尽管回执丢失）")

          recovery_tally = ledger.load_events_csv(File.join(dir, "events_hundred.csv"))
          h.assert_equal(100, recovery_tally[:rows], "恢复重发整份清单 100 行")
          h.assert_equal(0, recovery_tally[:accepted], "恢复不产生新收件")
          h.assert_equal(100, recovery_tally[:duplicates], "恢复全部按真实事件号去重")

          retry_result = ledger.inbox.receive(stored_event, delivery_attempt: true)
          h.assert_true(retry_result.duplicate?, "单事件恢复重发识别为重复")
          h.assert_equal(2, target_receipt.delivery_attempts, "投递尝试累计两次")

          receipts_for_target = ledger.inbox.receipts.values.count { |receipt| receipt.key == target_key }
          h.assert_equal(1, receipts_for_target, "丢失回执事件恢复后仍只有一份实际收件")
          h.assert_equal(100, ledger.inbox.receipt_count, "全量回执恰好 100 份")
          h.assert_equal(100, ledger.inbox.unique_event_count, "唯一事件恰好 100")

          version = ledger.build_batch(kind: "daily_report", trigger: "B 百件幂等核对")
          group = version.group("D10|CYC-D10-1")
          h.assert_equal("confirmed", group.status, "百件组确认")
          h.assert_equal(100, group.lines.size, "100 笔明细")
          h.assert_equal(100, group.lines.map(&:line_key).uniq.size, "明细键无重复")
          h.assert_true(group.lines.all? { |line| line.increment == 3 }, "每笔增量 3")
          h.assert_equal(300, group.confirmed_total, "百件总新增 300")
          h.assert_equal(1300, group.lines.last.reading, "末笔读数 1300")

          out = File.join(dir, "out")
          ReportWriter.write_all(ledger, out)
          receipts_csv = CSV.read(File.join(out, "receipts.csv"), headers: true)
          h.assert_equal(100, receipts_csv.size, "回执归档 100 行")
          target_rows = receipts_csv.select { |row| row["event_no"] == "B0047" }
          h.assert_equal(1, target_rows.size, "回执归档中 B0047 仅一行")
        end
      end
    end

    def scenario_late_correction(h)
      h.scenario("C 迟到更正于下游确认后生效：受影响明细/总数与零重读范围") do
        Dir.mktmpdir("gsb-c-") do |dir|
          DemoFixture.write_case(dir)
          ledger = Ledger.new
          ledger.load_devices_csv(File.join(dir, "devices.csv"))
          ledger.load_work_orders_csv(File.join(dir, "work_orders.csv"))
          ledger.load_restarts_csv(File.join(dir, "restart_results.csv"))
          ledger.load_events_csv(File.join(dir, "terminal_events.csv"))
          ledger.load_events_csv(File.join(dir, "handover_supplement.csv"))

          v1 = ledger.build_batch(kind: "daily_report", trigger: "C 勘误前首期")
          h.assert_equal("B0001", v1.id)
          d04_v1 = v1.group("D04|CYC-D04-20261211")
          h.assert_equal(80, d04_v1.confirmed_total, "V1 D04 总数 80")
          h.assert_equal(
            { "2026-12-11/A" => 20, "2026-12-11/B" => 20, "2026-12-12/C" => 40 },
            d04_v1.shift_totals, "V1 D04 班次小计"
          )
          ledger.acknowledge("B0001", party: "总账")

          correction_count = ledger.load_corrections_csv(
            File.join(dir, "corrections", "late_correction_d04.csv")
          )
          h.assert_equal(1, correction_count, "载入一份获准勘误")
          scope = ledger.affected_groups_for
          h.assert_equal(["D04|CYC-D04-20261211"], scope, "勘误只影响 D04 周期")

          v2 = ledger.build_batch(
            kind: "correction", trigger: "C 迟到勘误 CR-D04-01", recompute: scope
          )
          h.assert_equal("B0002", v2.id, "新批次版本号")
          h.assert_equal("B0001", v2.parent_id, "新版本挂接父版本")

          stats = v2.stats
          h.assert_equal(["D04|CYC-D04-20261211"], stats["recomputed_groups"],
                         "仅 D04 组重算")
          h.assert_includes(stats["carried_groups"], "D01|CYC-D01-20261210")
          h.assert_includes(stats["carried_groups"], "D02|CYC-D02-20261211")
          h.assert_equal(8, stats["reread_rows_by_group"]["D04|CYC-D04-20261211"],
                         "D04 正文重读 8 行")
          ["D01|CYC-D01-20261210", "D02|CYC-D02-20261211", "D03|CYC-D03-20261211"].each do |key|
            h.assert_equal(0, stats["reread_rows_by_group"][key] || 0,
                           "其他设备/班次组 #{key} 正文重读量为零")
          end
          shift_metrics = stats["reread_rows_by_shift"]
          h.assert_true(shift_metrics.keys.all? { |key| key.start_with?("D04|") },
                        "按班次重读指标全部局限在 D04")
          h.assert_equal(8, shift_metrics.values.sum, "按班次重读合计 8")

          h.assert_equal(v1.lines.size, v2.lines.size, "V2 仍是覆盖全部组的完整批次")
          v1.group("D01|CYC-D01-20261210").lines.each do |old_line|
            new_line = v2.group("D01|CYC-D01-20261210").lines.find do |line|
              line.line_key == old_line.line_key
            end
            h.assert_equal(old_line.reading, new_line.reading, "D01 #{old_line.event_no} 读数不变")
            h.assert_equal(old_line.increment, new_line.increment, "D01 #{old_line.event_no} 增量不变")
            h.assert_equal("unchanged", new_line.change, "D01 行标记 unchanged（沿用上一版）")
          end
          d02_v1_map = MeterReconciliation.index_by(v1.group("D02|CYC-D02-20261211").lines, &:line_key)
          v2.group("D02|CYC-D02-20261211").lines.each do |new_line|
            old_line = d02_v1_map[new_line.line_key]
            h.assert_equal(old_line.increment, new_line.increment, "D02 #{new_line.event_no} 增量不变")
            h.assert_equal("unchanged", new_line.change)
          end

          d04_v2 = v2.group("D04|CYC-D04-20261211")
          values = d04_v2.lines.each_with_object({}) do |line, hash|
            hash[line.event_no] = [line.reading, line.increment, line.change]
          end
          h.assert_equal([1010, 10, "unchanged"], values["H01"])
          h.assert_equal([1020, 10, "unchanged"], values["H02"])
          h.assert_equal([1030, 10, "unchanged"], values["H03"])
          h.assert_equal([1046, 16, "replaced"], values["H04"],
                         "H04 旧读数 1040 被勘误替换为 1046，增量 16")
          h.assert_equal([1050, 4, "recomputed"], values["H05"],
                         "H05 作为受影响后续明细按新基线重算为 4")
          h.assert_equal([1060, 10, "unchanged"], values["H06"])
          h.assert_equal([1070, 10, "unchanged"], values["H07"])
          h.assert_equal([1080, 10, "unchanged"], values["H08"])

          h.assert_equal(
            { "2026-12-11/A" => 20, "2026-12-11/B" => 26, "2026-12-12/C" => 34 },
            d04_v2.shift_totals, "勘误后受影响班次小计 B=26、C=34"
          )
          h.assert_equal(80, d04_v2.confirmed_total, "周期总数按重算明细汇总仍为 80（内部读数修订只调整区间归属）")

          h.assert_equal(1, v2.replacements.size, "一份替换记录")
          rep = v2.replacements.first
          h.assert_equal("D04|CYC-D04-20261211|H04", rep.line_key, "替换点名实际旧读数事件 H04")
          h.assert_equal("CR-D04-01", rep.correction_id)
          h.assert_equal(1040, rep.old_reading)
          h.assert_equal(1046, rep.new_reading)
          h.assert_equal(10, rep.old_increment)
          h.assert_equal(16, rep.new_increment)
          h.assert_equal(["D04|CYC-D04-20261211|H05"], rep.followers, "受影响后续明细仅 H05")

          diff = ledger.diff("B0001", "B0002")
          h.assert_equal(
            ["D04|CYC-D04-20261211|H04", "D04|CYC-D04-20261211|H05"],
            diff.changed_keys, "逐笔对账差异恰好 H04/H05"
          )

          old_h04 = ledger.version("B0001").group("D04|CYC-D04-20261211").lines
                    .find { |line| line.event_no == "H04" }
          h.assert_equal(1040, old_h04.reading, "上一版 B0001 的 H04 原读数 1040 仍可打开")
          h.assert_equal(10, old_h04.increment, "上一版 H04 增量仍为 10")
          h.assert_equal("B0002", ledger.current_version.id, "最新账指针指向 B0002")

          out = File.join(dir, "out")
          ReportWriter.write_all(ledger, out)
          rep_csv = CSV.read(File.join(out, "replacements_B0001_B0002.csv"), headers: true)
          h.assert_equal(1, rep_csv.size, "替换归档一行")
          h.assert_equal("CR-D04-01", rep_csv.first["correction_id"])
          h.assert_includes(rep_csv.first["followers"].to_s, "H05")
          diff_csv = CSV.read(File.join(out, "diff_B0001_B0002.csv"), headers: true)
          changed = diff_csv.select { |row| %w[replaced recomputed].include?(row["change"]) }
          h.assert_equal(2, changed.size, "差异归档两条变更")
          metrics_csv = CSV.read(File.join(out, "reread_metrics.csv"), headers: true)
          d01_metric = metrics_csv.find { |row| row["version_id"] == "B0002" && row["group_key"].start_with?("D01|") && row["granularity"] == "group" }
          h.assert_nil(d01_metric, "重读指标中没有 D01 组的重读行（沿用上一版）")
          ack_csv = CSV.read(File.join(out, "downstream_confirmations.csv"), headers: true)
          h.assert_includes(ack_csv.map { |row| row["version_id"] }, "B0001", "B0001 有下游确认记录")

          bad = Correction.new(
            correction_id: "CR-BAD", device_id: "D04", cycle_id: "CYC-D04-20261211",
            old_reading: 999_999, corrected_reading: 1000, approved: true
          )
          ledger.register_correction(bad)
          raised = false
          begin
            ledger.build_batch(kind: "correction", trigger: "C 错误勘误不得产生半批",
                               recompute: scope)
          rescue CorrectionTargetError
            raised = true
          end
          h.assert_true(raised, "点名不存在旧读数的勘误构建失败")
          h.assert_equal("B0002", ledger.current_version.id, "失败后当前版本仍是完整 B0002")
          h.assert_equal(2, ledger.store.history.size, "失败构建不发布半成品批次")
        end
      end
    end

    def scenario_gating(h)
      h.scenario("D 待补组不拦截凭据齐全组（内存最小用例）") do
        ledger = Ledger.new
        ledger.register_device(Device.new(device_id: "P1", name: "P1", confirmed: true))
        ledger.register_device(Device.new(device_id: "P2", name: "P2", confirmed: true))
        ledger.register_work_order(WorkOrder.new(
          work_order_id: "WO-P1", device_id: "P1", cycle_id: "C1", opening_total: 0,
          confirmed: true, cycle_signature: "SIG-P1"
        ))
        ledger.receive_event(Event.new(
          event_no: "X1", device_id: "P1", cycle_id: "C1", reading: 10,
          source: SourceRef.new(file: "p1.csv", row: 2),
          occurred_at: "2026-12-11 08:00:00"
        ))
        ledger.receive_event(Event.new(
          event_no: "Y1", device_id: "P2", cycle_id: "C2", reading: 5,
          source: SourceRef.new(file: "p2.csv", row: 2),
          occurred_at: "2026-12-11 08:00:00"
        ))

        version = ledger.build_batch(kind: "daily_report", trigger: "D 分组闸门")
        h.assert_equal(["P1|C1"], version.confirmed_groups.map(&:group_key),
                       "只有凭据齐全的 P1 组确认")
        h.assert_equal(["P2|C2"], version.pending_group_keys, "P2 缺工单起始总量挂起")
        h.assert_equal(10, version.confirmed_total, "已确认总账只含 P1 的 10")
        h.assert_equal(2, version.groups.size, "批次仍包含两个组的完整结果")
        p2 = version.group("P2|C2")
        h.assert_includes(p2.pending_reason_codes, "missing_work_order_opening")
        h.assert_equal("pending", p2.lines.first.status)
      end
    end

    def scenario_chinese_headers_and_old_reading_errata(h)
      h.scenario("E 中文表头导入 + 勘误仅凭点名旧读数命中 + 末笔修订改变总数") do
        Dir.mktmpdir("gsb-e-") do |dir|
          path = File.join(dir, "中文事件清单.csv")
          File.write(path, <<~CSV, encoding: "utf-8")
            设备编号,计数周期,采集班次,班次日期,采集时间,事件号,原读数,序号
            M1,CYC-M1,早班,2026-12-11,2026-12-11 08:00:00,M-001,100,1
            M1,CYC-M1,早班,2026-12-11,2026-12-11 10:00:00,M-002,110,2
          CSV
          wo_path = File.join(dir, "工单.csv")
          File.write(wo_path, <<~CSV, encoding: "utf-8")
            工单编号,设备编号,计数周期,起始总量,已确认,周期签名
            WO-M1,M1,CYC-M1,100,是,SIG-M1
          CSV

          ledger = Ledger.new
          ledger.load_work_orders_csv(wo_path)
          summary = ledger.load_events_csv(path)
          h.assert_equal(2, summary[:accepted], "中文表头按别名解析成功")
          version = ledger.build_batch(kind: "daily_report", trigger: "E 中文导入")
          group = version.group("M1|CYC-M1")
          h.assert_equal("confirmed", group.status)
          h.assert_equal([0, 10], group.lines.map(&:increment), "首笔对工单起始 100 为 0，次笔 +10")

          ledger.register_correction(Correction.new(
            correction_id: "CR-M1", device_id: "M1", cycle_id: "CYC-M1",
            old_reading: 110, corrected_reading: 115, target_event_no: nil,
            approved: true, approved_at: "2026-12-11 12:00:00"
          ))
          v2 = ledger.build_batch(kind: "correction", trigger: "E 仅凭旧读数点名",
                                  recompute: ["M1|CYC-M1"])
          m002 = v2.group("M1|CYC-M1").lines.find { |line| line.event_no == "M-002" }
          h.assert_equal(115, m002.reading, "旧读数 110 被点名命中并替换为 115")
          h.assert_equal(15, m002.increment, "末笔增量变为 115-100=15")
          h.assert_equal(15, v2.confirmed_total, "末笔修订使周期总数由 10 变为 15")
          h.assert_equal(1, v2.replacements.size)
          h.assert_equal([], v2.replacements.first.followers, "末笔替换无后续明细")
        end
      end
    end

    def scenario_cli_end_to_end(h)
      h.scenario("F 实际终端导入走 CLI 全流程并产出两份重开/版本归档") do
        Dir.mktmpdir("gsb-f-") do |dir|
          case_dir = File.join(dir, "case")
          out_dir = File.join(dir, "out")
          DemoFixture.write_case(case_dir)
          workspace_root = File.dirname(__dir__)
          exe = File.join(workspace_root, "exe", "meter-ledger")
          lib = File.join(workspace_root, "lib")
          ruby = RbConfig.ruby

          command = [ruby, "-I#{lib}", exe, "run", "--case", case_dir, "--out", out_dir]
          stdout, stderr, status = Open3.capture3(*command)
          h.assert_true(status.success?, "CLI run 退出码 0\n#{stdout}\n#{stderr}")
          h.assert_file_exists(File.join(out_dir, "batches.csv"))
          h.assert_file_exists(File.join(out_dir, "increments_B0001.csv"))
          h.assert_file_exists(File.join(out_dir, "increments_B0002.csv"))
          h.assert_file_exists(File.join(out_dir, "replacements_B0001_B0002.csv"))
          h.assert_file_exists(File.join(out_dir, "diff_B0001_B0002.csv"))
          h.assert_file_exists(File.join(out_dir, "archive_increments.csv"))
          h.assert_file_exists(File.join(out_dir, "archive_pending_reasons.csv"))
          h.assert_file_exists(File.join(out_dir, "source_documents.csv"))
          h.assert_file_exists(File.join(out_dir, "reread_metrics.csv"))
          h.assert_file_exists(File.join(out_dir, "ledger_snapshot.json"))

          batches = CSV.read(File.join(out_dir, "batches.csv"), headers: true)
          h.assert_equal(%w[B0001 B0002], batches.map { |row| row["version_id"] })
          h.assert_equal("220", batches.find { |row| row["version_id"] == "B0001" }["confirmed_total"],
                         "CLI 首期确认总数 220")
          h.assert_equal("1", batches.find { |row| row["version_id"] == "B0002" }["replacements"])

          b2 = CSV.read(File.join(out_dir, "increments_B0002.csv"), headers: true)
          h.assert_equal(22, b2.size, "B0002 完整 22 笔")
          h04 = b2.find { |row| row["event_no"] == "H04" }
          h.assert_equal("1046", h04["reading"])
          h.assert_equal("16", h04["increment"])
          h.assert_equal("replaced", h04["change"])
          h.assert_equal("CR-D04-01", h04["correction_id"])
          h05 = b2.find { |row| row["event_no"] == "H05" }
          h.assert_equal("4", h05["increment"])
          h.assert_equal("recomputed", h05["change"])

          summary = File.read(File.join(out_dir, "SUMMARY.md"), encoding: "utf-8")
          h.assert_includes(summary, "CR-D04-01", "SUMMARY 记录勘误")
          h.assert_includes(summary, "RR-D01-01", "SUMMARY 记录第一份重开结果")
          h.assert_includes(summary, "RR-D01-02", "SUMMARY 记录第二份重开结果")
          h.assert_includes(summary, "unconfirmed_restart", "SUMMARY 列待确认原因")

          versions_out, versions_err, versions_status = Open3.capture3(
            ruby, "-I#{lib}", exe, "versions", "--store", File.join(out_dir, "ledger_snapshot.json")
          )
          h.assert_true(versions_status.success?, "CLI versions 成功\n#{versions_err}")
          h.assert_includes(versions_out, "B0001")
          h.assert_includes(versions_out, "B0002")

          diff_out, diff_err, diff_status = Open3.capture3(
            ruby, "-I#{lib}", exe, "diff", "--store", File.join(out_dir, "ledger_snapshot.json"),
            "--from", "B0001", "--to", "B0002"
          )
          h.assert_true(diff_status.success?, "CLI diff 成功\n#{diff_err}")
          h.assert_includes(diff_out, "H04")
          h.assert_includes(diff_out, "H05")

          archive_dir = File.join(dir, "cli-archive")
          _arch_out, arch_err, arch_status = Open3.capture3(
            ruby, "-I#{lib}", exe, "archive", "--store", File.join(out_dir, "ledger_snapshot.json"),
            "--out", archive_dir
          )
          h.assert_true(arch_status.success?, "CLI archive 成功\n#{arch_err}")
          h.assert_file_exists(File.join(archive_dir, "archive_increments.csv"))
        end
      end
    end
  end
end

if __FILE__ == $PROGRAM_NAME
  exit MeterReconciliation::Acceptance.run! ? 0 : 1
end
