# frozen_string_literal: true

require "fileutils"

module FtpIntake
  # 场景时间轴与全部库存/依据断言。传输层（真实 TCP FTP 服务器或进程内
  # 假 FTP）由调用方注入同一个 ftp 对象；本运行器只依赖 Net::FTP 的
  # mlsd / nlst / retrbinary 三个请求面，因此两条核对路径跑的是同一份逻辑。
  class ScenarioRunner
    RunResult = Struct.new(:checks, :inventory, :reports, :state_dir, keyword_init: true)

    def initialize(state_dir:, seed_ledger_path:, reporter:, checks:, clean: true)
      @state_dir = state_dir
      @seed_ledger = seed_ledger_path
      @reporter = reporter
      @checks = checks
      @clean = clean
      @reports = {}
    end

    attr_reader :state_dir, :checks, :reports

    def run(ftp)
      FileUtils.rm_rf(@state_dir) if @clean
      FileUtils.mkdir_p(@state_dir)

      reporter = @reporter
      checks = @checks
      site = ScenarioScript::SITE

      reporter.banner("GSB1109-PERSONAL-62844  FTP 入仓 MLSD 迁移 / 回切 / 恢复依据核对")
      reporter.puts "Ruby #{RUBY_VERSION}  场景状态目录 #{@state_dir}"
      reporter.puts "种子老账: #{@seed_ledger}"

      inventory = FtpIntake.open_workspace(
        state_dir: @state_dir, seed_ledger_path: @seed_ledger
      )
      ledger = inventory.ledger
      reporter.puts "已读入旧六字段账：#{ledger.entries.size} 行"
      ledger.entries.each { |entry| reporter.puts "  老账行: #{entry.to_row}" }

      reporter.banner("起点：迁移前的同一库存查询（旧账 A/x、B/x 都在）")
      FtpIntake.print_query(reporter, inventory, site, "A", "x")
      FtpIntake.print_query(reporter, inventory, site, "B", "x")
      checks.check_eq("种子 A/x 接收号为 10", inventory.query(site, "A", "x").recv_no, 10)
      checks.check_eq("种子 B/x 接收号为 11", inventory.query(site, "B", "x").recv_no, 11)

      reconciler = MlsdReconciler.new(ftp, inventory)
      importer = NlstImporter.new(ftp, inventory, ledger)

      run_group21(reconciler, inventory, ledger, site)
      run_group22(importer, inventory, ledger, site)
      run_replay_and_group23(reconciler, inventory, site)
      run_switchback_and_late(importer, inventory, site)
      run_rebuild_check(inventory, site)

      RunResult.new(
        checks: checks, inventory: inventory, reports: @reports, state_dir: @state_dir
      )
    end

    private

    def run_group21(reconciler, inventory, ledger, site)
      reporter = @reporter
      checks = @checks

      reporter.banner("第21组 MLSD：A 完整清单无 x；B 清单结束前失败")
      report_a21 = reconciler.reconcile(
        site: site, dir: "A", generation: 21, step: "group21-mlsd-A", artifact: "g21-A"
      )
      @reports[:a21] = report_a21
      reporter.puts "A 对账报告: complete=#{report_a21[:complete]} absent=#{report_a21[:absent].inspect} " \
                     "unbooked=#{report_a21[:unbooked].inspect} listed=#{report_a21[:listed].inspect}"
      checks.check_true("第21组 A 的 MLSD 完整走完", report_a21[:complete])
      checks.check_eq("第21组 A 据此确认 A/x 消失", report_a21[:absent], ["x"])
      checks.check_eq("清单中未入账的 y 被识别为 unbooked", report_a21[:unbooked], ["y"])

      report_b21 = reconciler.reconcile(
        site: site, dir: "B", generation: 21, step: "group21-mlsd-B", artifact: "g21-B"
      )
      @reports[:b21] = report_b21
      reporter.puts "B 对账报告: complete=#{report_b21[:complete]} retained=#{report_b21[:retained].inspect} " \
                     "error=#{report_b21[:error]}"
      checks.check_eq("第21组 B 的 MLSD 未走完（被收口为失败）", report_b21[:complete], false)
      checks.check_true("B 失败原因是 426/传输中断", report_b21[:error].to_s.include?("426"))
      checks.check_eq("B 因清单不完整而保留 B/x", report_b21[:retained], ["x"])

      inventory.save_ledger
      seed_bytes = File.read(@seed_ledger)
      ledger_bytes = File.read(File.join(@state_dir, "ledger.tsv"))
      checks.check_eq("MLSD 迁移后交回的老账与旧格式逐字节一致", ledger_bytes, seed_bytes)

      reporter.banner("核对点 C0：第21组 MLSD 之后、第22组增量之前的同一库存查询")
      qa0 = FtpIntake.print_query(reporter, inventory, site, "A", "x")
      qb0 = FtpIntake.print_query(reporter, inventory, site, "B", "x")
      scans_b0 = inventory.directory_scans(site, "B")
      checks.check_eq("C0 A/x 状态=absent（依据可查 21）", qa0.status, :absent)
      checks.check_eq("C0 A/x 缺席依据=mlsd-absence:g21-A", qa0.basis, "mlsd-absence:g21-A")
      checks.check_eq("C0 A/x 缺席代次=21", qa0.basis_gen, 21)
      checks.check_eq("C0 B/x 仍为 present（旧账保留）", qb0.status, :present)
      checks.check_eq("C0 B/x 接收号仍为种子 11", qb0.recv_no, 11)
      checks.check_eq("C0 B/x 依据仍是老账种子", qb0.basis_kind, :ledger)
      checks.check_eq("C0 B 目录有 1 次失败清单", scans_b0[:failed].size, 1)
      checks.check_eq("C0 B 目录没有完整清单水位", scans_b0[:watermark], nil)
    end

    def run_group22(importer, inventory, _ledger, site)
      reporter = @reporter
      checks = @checks

      reporter.banner("第22组 老增量（NLST + 逐件 RETR）：A/x 新内容 recv22")
      result_a22 = importer.import_directory(
        site: site, dir: "A", step: "group22-nlst-A", group: 22
      )
      @reports[:a22] = result_a22
      result_a22[:results].each { |result| reporter.puts "A 增量逐件结果: #{result.inspect}" }
      checks.check_eq("第22组 NLST 拿到 x", result_a22[:names], ["x"])
      applied_a22 = result_a22[:results].first
      checks.check_eq("第22组 A/x 真正读到并入账", applied_a22[:applied], true)
      checks.check_eq("第22组 A/x 接收号=22", applied_a22[:recv_no], 22)
      checks.check_true("第22组 RETR 确实读到字节", applied_a22[:read_bytes].to_i > 0)

      reporter.banner("核对点 C1：第22组增量后 —— A/x 按 22 仍在，B/x 因 21 不完整仍保留")
      qa1 = FtpIntake.print_query(reporter, inventory, site, "A", "x")
      qb1 = FtpIntake.print_query(reporter, inventory, site, "B", "x")
      checks.check_eq("C1 A/x 恢复为 present", qa1.status, :present)
      checks.check_eq("C1 A/x 最近接收号=22", qa1.recv_no, 22)
      checks.check_eq("C1 A/x 尾页记号更新为 TAILPAGE-AX-22", qa1.tail_mark, "TAILPAGE-AX-22")
      checks.check_eq("C1 A/x 现行内容是第22组新件", qa1.content, ScenarioScript::R22_BODY)
      checks.check_eq("C1 A/x 依据是第22组真实读取", qa1.basis, "nlst-read:group22-nlst-A#recv22")
      checks.check_true("C1 A/x 证据链保留 21 缺席结论",
                        qa1.trail.any? { |e| e["kind"] == "absence_confirmed" && e["generation"] == 21 })
      checks.check_true("C1 A/x 证据链含 22 入账",
                        qa1.trail.any? { |e| e["kind"] == "piece_applied" && e["recv_no"] == 22 })
      checks.check_eq("C1 B/x 仍 present 且接收号=11", qb1.recv_no, 11)
      seed_b_content = LegacyLedger.load(@seed_ledger).find(site, "B", "x").content
      checks.check_eq("C1 B/x 内容未被第21组失败清单改动", qb1.content, seed_b_content)

      reloaded = LegacyLedger.load(File.join(@state_dir, "ledger.tsv"))
      row_a = reloaded.find(site, "A", "x")
      row_b = reloaded.find(site, "B", "x")
      checks.check_eq("落盘老账 A/x 行已按同格式更新到 recv22", row_a.recv_no, 22)
      checks.check_eq("落盘老账 A/x 尾页记号正确", row_a.tail_mark, "TAILPAGE-AX-22")
      checks.check_eq("落盘老账 B/x 行保持 recv11", row_b.recv_no, 11)
      checks.check_eq("落盘老账仍为 2 行六列", reloaded.entries.size, 2)
    end

    def run_replay_and_group23(reconciler, inventory, site)
      reporter = @reporter
      checks = @checks
      report_a21 = @reports[:a21]

      reporter.banner("重放第21组 A 的完整 MLSD（同一产物 g21-A，同样无 x）")
      report_a_replay = reconciler.reconcile(
        site: site, dir: "A", generation: 21, step: "replay-g21-A",
        artifact: "g21-A", replay: true
      )
      @reports[:a_replay] = report_a_replay
      reporter.puts "重放 A 报告: complete=#{report_a_replay[:complete]} " \
                     "absent=#{report_a_replay[:absent].inspect} suppressed=#{report_a_replay[:suppressed].inspect}"
      checks.check_true("重放的第21组 A 清单完整", report_a_replay[:complete])
      checks.check_eq("重放旧清单被新旧代次闸门抑制（不抹掉 recv22 的 A/x）",
                      report_a_replay[:suppressed], ["x"])
      checks.check_eq("重放没有再次产出 A/x 缺席结论", report_a_replay[:absent], [])
      checks.check_eq("重放清单与首次 g21-A 字节摘要一致",
                      report_a21[:scan].listing_digest,
                      report_a_replay[:scan].listing_digest)
      digest_events = inventory.journal.events.select do |event|
        event["kind"] == "scan_completed" && event["artifact"] == "g21-A"
      end
      checks.check_eq("证据流水记录两次 g21-A 清单（首次+重放）且摘要相同",
                      digest_events.map { |e| e["listing_digest"] }.uniq.size, 1)
      checks.check_true("重放事件带 replay=true", digest_events.last["replay"] == true)

      reporter.banner("第23组 MLSD：只扫 B，完整空清单")
      report_b23 = reconciler.reconcile(
        site: site, dir: "B", generation: 23, step: "group23-mlsd-B", artifact: "g23-B-empty"
      )
      @reports[:b23] = report_b23
      reporter.puts "第23组 B 报告: complete=#{report_b23[:complete]} listed=#{report_b23[:listed].inspect} " \
                     "absent=#{report_b23[:absent].inspect}"
      checks.check_true("第23组 B 空清单完整走完", report_b23[:complete])
      checks.check_eq("第23组 B 清单文件名为空", report_b23[:listed], [])
      checks.check_eq("第23组据此确认 B/x 消失", report_b23[:absent], ["x"])

      reporter.banner("核对点 C2：重放 21-A 与第23组空 B 之后")
      qa2 = FtpIntake.print_query(reporter, inventory, site, "A", "x")
      qb2 = FtpIntake.print_query(reporter, inventory, site, "B", "x")
      scans_b2 = inventory.directory_scans(site, "B")
      checks.check_eq("C2 A/x 的事实仍新（present/recv22/22依据不变）", qa2.status, :present)
      checks.check_eq("C2 A/x 接收号仍为 22", qa2.recv_no, 22)
      checks.check_eq("C2 A/x 依据仍是第22组读取", qa2.basis, "nlst-read:group22-nlst-A#recv22")
      checks.check_true("C2 A/x 证据链留下旧清单抑制记录",
                        qa2.trail.any? { |e| e["kind"] == "absence_suppressed" &&
                                          e["scan_generation"] == 21 && e["last_recv"] == 22 })
      checks.check_eq("C2 B/x 状态=absent", qb2.status, :absent)
      checks.check_eq("C2 B/x 缺席依据可查到第23组", qb2.basis, "mlsd-absence:g23-B-empty")
      checks.check_eq("C2 B/x 缺席代次=23", qb2.basis_gen, 23)
      checks.check_eq("C2 B 完整清单水位=23（21 失败不占水位）", scans_b2[:watermark], 23)
      checks.check_eq("C2 B 失败记录仍保留第21组", scans_b2[:failed].map { |e| e["generation"] }, [21])
      checks.check_true("C2 B/x 证据链中第21组只有失败、没有缺席确认",
                        qb2.trail.none? { |e| e["kind"] == "absence_confirmed" && e["generation"] == 21 })
    end

    def run_switchback_and_late(importer, inventory, site)
      reporter = @reporter
      checks = @checks

      reporter.banner("回切 NLST 增量入口：复用 MLSD 阶段交回的同一老账与断点")
      inventory.note("mode_switch", from: "mlsd", to: "nlst", step: "switchback-nlst-B",
                     reason: "切回旧 NLST 作业，库存与最近接收号/尾页记号断点直接复用")
      result_b24 = importer.import_directory(
        site: site, dir: "B", step: "switchback-nlst-B-r24", group: 24
      )
      @reports[:b24] = result_b24
      result_b24[:results].each { |result| reporter.puts "B 回切逐件结果: #{result.inspect}" }
      applied_b24 = result_b24[:results].first
      checks.check_eq("回切后 NLST B 拿到 x", result_b24[:names], ["x"])
      checks.check_eq("回切后 B/x 新件真正读到并入账", applied_b24[:applied], true)
      checks.check_eq("回切后 B/x 接收号=24", applied_b24[:recv_no], 24)

      reporter.banner("核对点 C3：切回 NLST 后 B/x 恢复（依据=回切后的真实读取 recv24）")
      qa3 = FtpIntake.print_query(reporter, inventory, site, "A", "x")
      qb3 = FtpIntake.print_query(reporter, inventory, site, "B", "x")
      checks.check_eq("C3 B/x 恢复为 present", qb3.status, :present)
      checks.check_eq("C3 B/x 最近接收号=24", qb3.recv_no, 24)
      checks.check_eq("C3 B/x 尾页记号=TAILPAGE-BX-24", qb3.tail_mark, "TAILPAGE-BX-24")
      checks.check_eq("C3 B/x 现行内容是 recv24 新件", qb3.content, ScenarioScript::R24_BODY)
      checks.check_eq("C3 B/x 依据=NLST 回切读取", qb3.basis, "nlst-read:switchback-nlst-B-r24#recv24")
      checks.check_true("C3 B/x 证据链保留 23 缺席 -> 24 恢复",
                        qb3.trail.any? { |e| e["kind"] == "absence_confirmed" && e["generation"] == 23 } &&
                        qb3.trail.any? { |e| e["kind"] == "piece_applied" && e["recv_no"] == 24 })
      checks.check_eq("C3 A/x 不受 B 回切影响，仍为 recv22", qa3.recv_no, 22)

      reloaded = LegacyLedger.load(File.join(@state_dir, "ledger.tsv"))
      row_b24 = reloaded.find(site, "B", "x")
      row_a24 = reloaded.find(site, "A", "x")
      checks.check_eq("回切后落盘老账 B/x 已更新到 recv24（同格式）", row_b24.recv_no, 24)
      checks.check_eq("回切后落盘老账 A/x 仍为 recv22（库存跨模式复用）", row_a24.recv_no, 22)

      reporter.banner("稍后再投一份早于第23组的增量旧件：NLST B + RETR B/x（recv20 < 23）")
      checks.check_true("场景数值关系：旧件接收号 20 早于第23组代次 23", 20 < 23)
      result_b20 = importer.import_directory(
        site: site, dir: "B", step: "late-old-r20", group: 20
      )
      @reports[:b20] = result_b20
      result_b20[:results].each { |result| reporter.puts "B 迟到旧件逐件结果: #{result.inspect}" }
      stale_b20 = result_b20[:results].first
      checks.check_true("迟到旧件确实经过 NLST+RETR 被读到", stale_b20[:read_bytes].to_i > 0)
      checks.check_eq("迟到旧件被接收号高水位判滞、不改账", stale_b20[:applied], false)
      checks.check_eq("判滞原因=stale_recv", stale_b20[:reason], "stale_recv")
      checks.check_eq("判滞时高水位=24", stale_b20[:high_water], 24)

      reporter.banner("核对点 C4：迟到旧件之后 —— B/x 仍按 24 为准，依据不回退")
      qa4 = FtpIntake.print_query(reporter, inventory, site, "A", "x")
      qb4 = FtpIntake.print_query(reporter, inventory, site, "B", "x")
      checks.check_eq("C4 B/x 仍 present", qb4.status, :present)
      checks.check_eq("C4 B/x 最近接收号保持 24（旧件20不回滚）", qb4.recv_no, 24)
      checks.check_eq("C4 B/x 现行内容仍是 recv24", qb4.content, ScenarioScript::R24_BODY)
      checks.check_eq("C4 B/x 尾页记号仍是 TAILPAGE-BX-24", qb4.tail_mark, "TAILPAGE-BX-24")
      checks.check_eq("C4 B/x 依据仍是 recv24 读取", qb4.basis, "nlst-read:switchback-nlst-B-r24#recv24")
      checks.check_true("C4 B/x 证据链记录 recv20 旧件判滞",
                        qb4.trail.any? { |e| e["kind"] == "piece_stale" &&
                                          e["incoming_recv"] == 20 && e["high_water"] == 24 })
      checks.check_eq("C4 A/x 仍为 recv22", qa4.recv_no, 22)

      reloaded_final = LegacyLedger.load(File.join(@state_dir, "ledger.tsv"))
      checks.check_eq("最终落盘老账 B/x=24、A/x=22",
                      [reloaded_final.find(site, "A", "x").recv_no,
                       reloaded_final.find(site, "B", "x").recv_no],
                      [22, 24])
      check_columns = reloaded_final.entries.all? { |entry| entry.to_row.count("\t") == 5 }
      checks.check_true("最终老账每行仍是六字段（五个制表符）", check_columns)

      @final_views = { a: qa4, b: qb4 }
    end

    def run_rebuild_check(inventory, site)
      reporter = @reporter
      checks = @checks
      qa4 = @final_views[:a]
      qb4 = @final_views[:b]

      reporter.banner("持久化复核：从种子老账 + evidence.jsonl 重建库存，再走同一个 query")
      rebuilt = Inventory.rebuild(
        seed_ledger_path: File.join(@state_dir, "seed_ledger.tsv"),
        journal_path: File.join(@state_dir, "evidence.jsonl")
      )
      ra = FtpIntake.print_query(reporter, rebuilt, site, "A", "x")
      rb = FtpIntake.print_query(reporter, rebuilt, site, "B", "x")
      checks.check_eq("重建后 A/x 与运行时一致（present/22/同依据）",
                      [ra.status, ra.recv_no, ra.basis], [:present, 22, qa4.basis])
      checks.check_eq("重建后 B/x 与运行时一致（present/24/同依据）",
                      [rb.status, rb.recv_no, rb.basis], [:present, 24, qb4.basis])
    end
  end
end
