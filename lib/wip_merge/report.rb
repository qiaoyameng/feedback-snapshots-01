# frozen_string_literal: true

require "csv"
require "json"
require "fileutils"
require_relative "headers"
require_relative "model"

module WipMerge
  module Report
    module_function

    def write(result, output_dir)
      FileUtils.mkdir_p(output_dir)
      machine_dir = File.join(output_dir, "machine")
      pub_dir = File.join(output_dir, "publications")
      FileUtils.mkdir_p(machine_dir)
      FileUtils.mkdir_p(pub_dir)

      write_shift_table(result, output_dir, machine_dir)
      write_summary_table(result, output_dir, machine_dir)
      write_supplement_table(result, output_dir, machine_dir)
      write_conflict_table(result, output_dir, machine_dir)
      write_link_table(result, output_dir, machine_dir)
      write_reopened_table(result, output_dir, machine_dir)
      write_evidence_tables(result, output_dir, machine_dir)
      write_receipt_table(result, output_dir, machine_dir)
      write_scope_json(result, output_dir)
      write_report_md(result, output_dir)
      write_report_json(result, output_dir)
      write_publication_snapshot(result, pub_dir)
      output_dir
    end

    def csv_write(path, headers, rows)
      CSV.open(path, "w") do |csv|
        csv << headers
        rows.each { |row| csv << row }
      end
      path
    end

    def h(value)
      value.nil? ? "" : value.to_s
    end

    # ---- shift progress -----------------------------------------------------

    SHIFT_ZH = %w[业务日 班次 工单 工位 工序 联合状态 甲厂状态 乙厂状态 甲厂来件 乙厂来件 完成出现追溯 返工出现追溯 恢复签收追溯 重关联组 关联认定 口径说明 跨版事件]
    SHIFT_EN = %w[business_date shift work_order station step joint_status a_status b_status a_claim b_claim completed_trace rework_trace resign_trace link_group link_decision reason cross_version_refs]

    def shift_row_zh(r)
      [r.business_date, r.shift, r.work_order, r.station, r.step, r.joint_status,
       h(r.a_status), h(r.b_status), r.a_claim, r.b_claim, r.completed_trace, r.rework_trace,
       r.resign_trace, h(r.group_id), h(r.link_decision), r.reason, r.cross_version_refs]
    end

    def shift_row_en(r)
      [r.business_date, r.shift, r.work_order, r.station, r.step,
       WipMerge::ENGLISH_STATUS[r.joint_status] || r.joint_status,
       r.a_status ? (WipMerge::ENGLISH_STATUS[r.a_status] || r.a_status) : "",
       r.b_status ? (WipMerge::ENGLISH_STATUS[r.b_status] || r.b_status) : "",
       r.a_claim, r.b_claim, r.completed_trace, r.rework_trace, r.resign_trace,
       h(r.group_id), h(r.link_decision), r.reason, r.cross_version_refs]
    end

    def write_shift_table(result, out, machine)
      rows = result.shift_rows.sort_by { |r| [r.business_date, r.shift, r.work_order, r.station] }
      csv_write(File.join(out, "班次进度报表.csv"), SHIFT_ZH, rows.map { |r| shift_row_zh(r) })
      csv_write(File.join(machine, "shift_progress.csv"), SHIFT_EN, rows.map { |r| shift_row_en(r) })
    end

    # ---- category summary ---------------------------------------------------

    def write_summary_table(result, out, machine)
      buckets = result.summary[:shift_buckets]
      zh = ["班次", "已完成", "已返工", "无报告", "合计"]
      en = ["shift", "completed", "reworked", "no_report", "total"]
      rows_zh = []
      rows_en = []
      ([ "白班", "夜班" ] + buckets.keys.reject { |s| %w[白班 夜班].include?(s) }).uniq.each do |shift|
        b = buckets[shift] || { STATUS_COMPLETED => 0, STATUS_REWORKED => 0, STATUS_NO_REPORT => 0 }
        total = b[STATUS_COMPLETED] + b[STATUS_REWORKED] + b[STATUS_NO_REPORT]
        rows_zh << [shift, b[STATUS_COMPLETED], b[STATUS_REWORKED], b[STATUS_NO_REPORT], total]
        rows_en << [shift, b[STATUS_COMPLETED], b[STATUS_REWORKED], b[STATUS_NO_REPORT], total]
      end
      s = result.summary
      rows_zh << ["合计", s[:completed], s[:reworked], s[:no_report], s[:total_keys]]
      rows_en << ["ALL", s[:completed], s[:reworked], s[:no_report], s[:total_keys]]
      csv_write(File.join(out, "类别汇总.csv"), zh, rows_zh)
      csv_write(File.join(machine, "category_summary.csv"), en, rows_en)
    end

    # ---- supplement ---------------------------------------------------------

    SUPP_ZH = %w[工单 工位 工序 班次 业务日 已发布状态 本次状态 是否改变 晚到凭据追溯 补发原因]
    SUPP_EN = %w[work_order station step shift business_date prior_status current_status changed late_trace reason]

    def write_supplement_table(result, out, machine)
      rows = result.supplement
      csv_write(File.join(out, "补发清单.csv"), SUPP_ZH, rows.map { |r|
        [r.work_order, r.station, r.step, r.shift, r.business_date, r.prior_status, r.current_status,
         r.changed ? "是" : "否", r.late_trace, r.reason] })
      csv_write(File.join(machine, "supplement_list.csv"), SUPP_EN, rows.map { |r|
        [r.work_order, r.station, r.step, r.shift, r.business_date,
         WipMerge::ENGLISH_STATUS[r.prior_status] || r.prior_status,
         WipMerge::ENGLISH_STATUS[r.current_status] || r.current_status,
         r.changed, r.late_trace, r.reason] })
    end

    # ---- conflicts ----------------------------------------------------------

    CONF_ZH = %w[工单 工位 工序 班次 业务日 甲厂结果 乙厂结果 甲厂来件UTC 乙厂来件UTC 甲厂业务日 乙厂业务日 甲厂出现追溯 乙厂出现追溯]
    CONF_EN = %w[work_order station step shift business_date a_status b_status a_receipt_utc b_receipt_utc a_business_date b_business_date a_trace b_trace]

    def write_conflict_table(result, out, machine)
      csv_write(File.join(out, "跨厂冲突.csv"), CONF_ZH, result.conflicts.map { |c|
        [c.work_order, c.station, c.step, c.shift, c.business_date, c.a_status, c.b_status,
         c.a_receipt_utc, c.b_receipt_utc, c.a_business_date, c.b_business_date, c.a_trace, c.b_trace] })
      csv_write(File.join(machine, "conflicts.csv"), CONF_EN, result.conflicts.map { |c|
        [c.work_order, c.station, c.step, c.shift, c.business_date,
         WipMerge::ENGLISH_STATUS[c.a_status] || c.a_status,
         WipMerge::ENGLISH_STATUS[c.b_status] || c.b_status,
         c.a_receipt_utc, c.b_receipt_utc, c.a_business_date, c.b_business_date, c.a_trace, c.b_trace] })
    end

    # ---- link decisions -----------------------------------------------------

    LINK_ZH = %w[关联组 工单 工位 工序 原工序号 涉及班次 原发生号 成员班次键 宣告单 签单 旧发生号 接收发生号 签单业务班次 有签单 三要素齐全 接收已到 原发生到齐 分别签收 认定 原因码 说明 早先发布认定 跨版后已退回]
    LINK_EN = %w[group_id work_order station step process_code candidate_shifts member_occurrence_ids member_key_ids declaration_id sign_id sign_old_occurrence_id sign_receiving_occurrence_id sign_business_shift sign_present sign_triple receiving_arrived originals_arrived separately_signed decision reason_code reason prior_decision cross_reopen]

    def write_link_table(result, out, machine)
      csv_write(File.join(out, "重关联决定.csv"), LINK_ZH, result.link_decisions.map { |d|
        c = d.checks
        se = d.sign_evidence
        [d.group_id, d.work_order, d.station, d.step, d.process_code, d.candidate_shifts.join("+"),
         d.member_occurrence_ids.join(";"), d.member_key_ids.join(";"), d.declaration_id, h(d.sign_id),
         h(se[:old_occurrence_id]), h(se[:receiving_occurrence_id]), h(se[:business_shift]),
         yesno(c[:sign_present]), yesno(c[:sign_triple]), yesno(c[:receiving_arrived]),
         yesno(c[:originals_arrived]), yesno(c[:separately_signed]),
         d.decision == "merged" ? "归为同一次复检" : "各自独立", d.reason_code, d.reason,
         d.prior_decision, yesno(d.cross_reopen)] })
      csv_write(File.join(machine, "link_decisions.csv"), LINK_EN, result.link_decisions.map { |d|
        c = d.checks
        se = d.sign_evidence
        [d.group_id, d.work_order, d.station, d.step, d.process_code, d.candidate_shifts.join("+"),
         d.member_occurrence_ids.join(";"), d.member_key_ids.join(";"), d.declaration_id, h(d.sign_id),
         h(se[:old_occurrence_id]), h(se[:receiving_occurrence_id]), h(se[:business_shift]),
         c[:sign_present], c[:sign_triple], c[:receiving_arrived], c[:originals_arrived],
         c[:separately_signed], d.decision, d.reason_code, d.reason, d.prior_decision, d.cross_reopen] })
    end

    def yesno(v)
      v ? "是" : "否"
    end

    # ---- reopened -----------------------------------------------------------

    REOP_ZH = %w[重开项ID 层级 工单 工位 工序 班次 业务日 原工序号 关联组 成员出现追溯 重开凭据追溯 退回来件UTC 认定依据]
    REOP_EN = %w[item_id level work_order station step shift business_date process_code group_id member_trace reopen_trace opened_at_utc basis]

    def write_reopened_table(result, out, machine)
      csv_write(File.join(out, "重开项.csv"), REOP_ZH, result.reopened.map { |r|
        [r.item_id, r.level == "merged_cross_shift" ? "跨班合并项" : "班次项", r.work_order, r.station,
         r.step, r.shift, r.business_date, r.process_code, h(r.group_id), r.member_trace, r.reopen_trace,
         r.opened_at_utc, r.basis] })
      csv_write(File.join(machine, "reopened_items.csv"), REOP_EN, result.reopened.map { |r|
        [r.item_id, r.level, r.work_order, r.station, r.step, r.shift, r.business_date, r.process_code,
         h(r.group_id), r.member_trace, r.reopen_trace, r.opened_at_utc, r.basis] })
    end

    # ---- corrections and wide-column attribution ---------------------------

    CORR_ZH = %w[订正单号 工单 工位 工序 原工序号 目标发生号 来件原班次 订正后班次 批准班次 批准 订正来源 目标出现坐标 来件确认UTC 备注]
    CORR_EN = %w[correction_id work_order station step process_code occurrence_id before_shift after_shift approved_shift approved source_ref target_traces confirmed_at_utc note]

    def write_evidence_tables(result, out, machine)
      ing = result.ingestion
      corr_rows_zh = ing.corrections.map do |c|
        targets = ing.events.select { |e| e.occurrence_id == c.occurrence_id }
        before = targets.map(&:shift).compact.uniq.join(";")
        override = ing.correction_overrides[c.occurrence_id]
        after = override ? override[:shift].to_s : (c.corrected_shift || c.shift)
        traces = targets.map(&:source_ref).uniq.first(3).join(" / ")
        [c.id, c.work_order, c.station, c.step, c.process_code, c.occurrence_id, before,
         after, c.approved_shift.to_s, c.approved ? "已批准" : "未批准",
         "#{c.source_rel}:#{c.source_row}", traces, Headers.utc_iso(c.confirmed_at), c.raw["备注"].to_s]
      end
      corr_rows_en = ing.corrections.map do |c|
        targets = ing.events.select { |e| e.occurrence_id == c.occurrence_id }
        before = targets.map(&:shift).compact.uniq.join(";")
        override = ing.correction_overrides[c.occurrence_id]
        after = override ? override[:shift].to_s : (c.corrected_shift || c.shift)
        traces = targets.map(&:source_ref).uniq.first(3).join(" / ")
        [c.id, c.work_order, c.station, c.step, c.process_code, c.occurrence_id, before,
         after, c.approved_shift.to_s, c.approved, "#{c.source_rel}:#{c.source_row}",
         traces, Headers.utc_iso(c.confirmed_at), c.raw["备注"].to_s]
      end
      csv_write(File.join(out, "订正记录.csv"), CORR_ZH, corr_rows_zh)
      csv_write(File.join(machine, "corrections.csv"), CORR_EN, corr_rows_en)

      attr_zh = %w[来源文件 宽表列名 原工序号 可归班次 订正批准班次 订正单号 来源行]
      attr_en = %w[source_file column process_code allowed_shifts approved_shift correction_id source_row]
      attr_rows = ing.attributions.map do |a|
        [a[:file_name], a[:column], a[:process_code], a[:allowed_shifts], a[:approved_shift].to_s,
         a[:correction_id].to_s, a[:source_row]]
      end
      attr_rows_en = ing.attributions.map do |a|
        [a[:source_rel] || a[:source_file], a[:column], a[:process_code], a[:allowed_shifts],
         a[:approved_shift].to_s, a[:correction_id].to_s, a[:source_row]]
      end
      csv_write(File.join(out, "宽表列归属.csv"), attr_zh, attr_rows)
      csv_write(File.join(machine, "column_attributions.csv"), attr_en, attr_rows_en)
    end

    # ---- read receipts ------------------------------------------------------

    REC_ZH = %w[文件相对位置 绝对路径 类型 角色  SHA256 字节数 修改时间UTC 分隔符 表头列数 数据行数 读取时刻UTC 涉及工单 备注]
    REC_EN = %w[rel_path path kind role sha256 size_bytes mtime_utc delimiter header_count data_rows read_at_utc work_orders note]

    def write_receipt_table(result, out, machine)
      receipts = result.ingestion.receipts.sort_by(&:rel_path)
      csv_write(File.join(out, "读取回执.csv"), REC_ZH, receipts.map { |r|
        [r.rel_path, r.path, r.kind, r.role, r.sha256, r.size_bytes, Headers.utc_iso(r.mtime_utc),
         r.delimiter || "", r.header_count, r.data_rows, Headers.utc_iso(r.read_at_utc),
         r.work_orders.join(";"), h(r.note)] })
      csv_write(File.join(machine, "read_receipts.csv"), REC_EN, receipts.map { |r|
        [r.rel_path, r.path, r.kind, r.role, r.sha256, r.size_bytes, Headers.utc_iso(r.mtime_utc),
         r.delimiter || "", r.header_count, r.data_rows, Headers.utc_iso(r.read_at_utc),
         r.work_orders.join(";"), h(r.note)] })
    end

    # ---- scope json ---------------------------------------------------------

    def write_scope_json(result, out)
      ing = result.ingestion
      scope = {
        generated_at_utc: Headers.utc_iso(result.generated_at),
        job_dir: result.job_dir,
        source_volumes_read_once: ing.receipts.map do |r|
          { rel_path: r.rel_path, path: r.path, role: r.role, sha256: r.sha256,
            size_bytes: r.size_bytes, data_rows: r.data_rows, header_count: r.header_count,
            read_at_utc: Headers.utc_iso(r.read_at_utc), work_orders: r.work_orders }
        end,
        skipped_files: ing.skipped,
        relink_candidate_work_orders: result.link_decisions.map(&:work_order).uniq,
        merged_work_orders: result.link_decisions.select { |d| d.decision == "merged" }.map(&:work_order).uniq,
        independently_kept_work_orders: result.link_decisions.reject { |d| d.decision == "merged" }.map(&:work_order).uniq,
        scope_rule: "每个源卷在一次运行中只读一遍并留下回执；未参与重关联的工单不触发源卷重读，接收人可凭文件位置与读取回执核对范围。",
        supplement_work_orders: result.summary[:supplement_work_orders],
        latest_published_reference: result.latest_publication
      }
      File.write(File.join(out, "读取范围.json"), JSON.pretty_generate(scope))
      File.write(File.join(out, "machine", "scope.json"), JSON.pretty_generate(scope))
    end

    # ---- full json ----------------------------------------------------------

    def write_report_json(result, out)
      payload = {
        generated_at_utc: Headers.utc_iso(result.generated_at),
        job_dir: result.job_dir,
        latest_publication: result.latest_publication,
        summary: stringify_summary(result.summary),
        shift_progress: result.shift_rows.map { |r| r.to_h.transform_values { |v| v.respond_to?(:iso8601) ? Headers.utc_iso(v) : v } },
        link_decisions: result.link_decisions.map(&:to_h),
        conflicts: result.conflicts.map(&:to_h),
        reopened_items: result.reopened.map(&:to_h),
        supplement: result.supplement.map(&:to_h),
        corrections: result.ingestion.corrections.map(&:to_h),
        correction_overrides: result.ingestion.correction_overrides,
        column_attributions: result.ingestion.attributions,
        logical_items: result.logical_items.map do |li|
          { item_id: li[:item_id], level: li[:level], work_order: li[:work_order], station: li[:station],
            step: li[:step], shift: li[:shift], business_date: li[:business_date], process_code: li[:process_code],
            group_id: li[:group_id], status: li[:state].status, reopen_trace: li[:state].reopen_event&.trace,
            member_trace: li[:member_trace], basis: li[:basis] }
        end,
        read_receipts: result.ingestion.receipts.map(&:to_h).map { |h| h.transform_values { |v| v.is_a?(Time) ? Headers.utc_iso(v) : v } },
        skipped: result.ingestion.skipped
      }
      File.write(File.join(out, "report.json"), JSON.pretty_generate(payload))
    end

    def stringify_summary(s)
      s.transform_values do |v|
        case v
        when Hash then v.transform_keys(&:to_s)
        when Array then v
        else v
        end
      end
    end

    # ---- immutable new publication snapshot --------------------------------

    def write_publication_snapshot(result, pub_dir)
      stamp = result.generated_at.utc.strftime("%Y%m%dT%H%M%SZ")
      pub_id = "PUB-#{stamp}"
      path = File.join(pub_dir, "#{pub_id}_shift_report.csv")
      headers = ["发布编号", "发布时间(UTC)", "工单编号", "工位", "工序名称", "班次", "业务日",
                 "已发布状态", "关联组", "当时关联决定"]
      rows = result.shift_rows.sort_by { |r| [r.business_date, r.shift, r.work_order] }.map do |r|
        decision = result.link_decisions.find { |d| d.member_key_ids.include?(r.key_id) }
        [pub_id, Headers.utc_iso(result.generated_at), r.work_order, r.station, r.step, r.shift,
         r.business_date, r.joint_status, r.group_id || "",
         decision ? "#{decision.decision}:#{decision.reason_code}" : "independent:shift"]
      end
      csv_write(path, headers, rows)
      manifest_path = File.join(pub_dir, "manifest.json")
      existing = File.exist?(manifest_path) ? JSON.parse(File.read(manifest_path)) : { "publications" => [] }
      existing["publications"] ||= []
      existing["publications"] = existing["publications"].reject { |p| p["id"] == pub_id }
      existing["publications"].push(
        "id" => pub_id, "file" => File.basename(path),
        "published_at_utc" => Headers.utc_iso(result.generated_at),
        "rows" => rows.size, "sha256" => Headers.sha256_file(path)
      ).sort_by { |p| p["published_at_utc"].to_s }
      File.write(manifest_path, JSON.pretty_generate(existing))
      pub_id
    end

    # ---- markdown report ----------------------------------------------------

    def write_report_md(result, out)
      s = result.summary
      md = +""
      md << "# 两厂在制品进度联合报表\n\n"
      md << "- 生成时刻（UTC）：#{Headers.utc_iso(result.generated_at)}\n"
      md << "- 作业目录：`#{result.job_dir}`\n"
      md << "- 时间口径：两厂一律采用**来件确认的 UTC 时刻**；原站点与原单号见每行追溯。\n"
      md << "- 源卷读取：#{s[:source_files_read]} 个文件、#{s[:events]} 条操作出现；读取回执见 `读取回执.csv`。\n"
      md << "- 对照的已发布版：`#{result.latest_publication || "无"}`（历史快照不被改写）。\n\n"

      md << "## 一、各班次三类状态\n\n"
      md << "| 班次 | 已完成 | 已返工 | 无报告 | 合计 |\n| --- | ---: | ---: | ---: | ---: |\n"
      ([ "白班", "夜班" ] + s[:shift_buckets].keys.reject { |k| %w[白班 夜班].include?(k) }).uniq.each do |shift|
        b = s[:shift_buckets][shift] || {}
        md << "| #{shift || "（未标班次）"} | #{b[STATUS_COMPLETED] || 0} | #{b[STATUS_REWORKED] || 0} | #{b[STATUS_NO_REPORT] || 0} | #{(b.values.sum)} |\n"
      end
      md << "| **合计** | **#{s[:completed]}** | **#{s[:reworked]}** | **#{s[:no_report]}** | **#{s[:total_keys]}** |\n\n"
      md << "口径：复检完成后发生返工，该次完成即失效；只有重新签收才恢复。\n\n"

      write_md_bucket(md, result, STATUS_COMPLETED, "二、已完成进度（含返工后重新签收恢复）")
      write_md_bucket(md, result, STATUS_REWORKED, "三、已返工（完成被返工失效，尚未重新签收）")
      write_md_bucket(md, result, STATUS_NO_REPORT, "四、无报告（应报未报 / 网格空列）")

      md << "## 五、补发清单（相对已发布版真正改变的工单）\n\n"
      if result.supplement.empty?
        md << "本次没有需要补发的工单：晚到凭据未改变任何已发布状态。\n\n"
      else
        md << "晚到的旧班次完成凭据不影响新一班已发布状态；以下仅列出状态真正变化的键：\n\n"
        md << "| 工单 | 工位 | 工序 | 班次 | 业务日 | 原发布 | 本次 | 晚到凭据 |\n| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        result.supplement.each do |r|
          md << "| #{r.work_order} | #{r.station} | #{r.step} | #{r.shift} | #{r.business_date} | #{r.prior_status} | #{r.current_status} | #{r.late_trace.gsub("|", "/")} |\n"
        end
        md << "\n补发工单：#{s[:supplement_work_orders].join("、")}。\n\n"
      end

      md << "## 六、同阶段两厂结果冲突（两份来件与各自业务日）\n\n"
      if result.conflicts.empty?
        md << "无冲突。\n\n"
      else
        result.conflicts.each do |c|
          md << "### #{c.work_order} / #{c.station} / #{c.step} / #{c.shift}（业务日 #{c.business_date}）\n\n"
          md << "- 甲厂：**#{c.a_status}**，来件确认 UTC `#{c.a_receipt_utc}`，业务日 `#{c.a_business_date}`\n  - #{c.a_trace}\n"
          md << "- 乙厂：**#{c.b_status}**，来件确认 UTC `#{c.b_receipt_utc}`，业务日 `#{c.b_business_date}`\n  - #{c.b_trace}\n"
        end
        md << "冲突项已全部标注两份来件；其余工单照常出件，不阻断报表。\n\n"
      end

      md << "## 七、分段交接与跨班重关联认定\n\n"
      md << "归并为同一次复检的必要条件：签单同时写明**旧发生号、接收发生号、业务班次**，且两个原发生均到齐并**分别签收**。单班订正只能改已签的那个发生及其班次；无跨班双签时一律各自独立，已发布版仍按当时认定的两次复检核算。\n\n"
      md << "| 关联组 | 工单 | 原工序号 | 涉及班次 | 证据核对 | 认定 | 说明 |\n| --- | --- | --- | --- | --- | --- | --- |\n"
      result.link_decisions.each do |d|
        c = d.checks
        checks = [
          "签单:#{yesno(c[:sign_present])}", "三要素:#{yesno(c[:sign_triple])}",
          "接收到齐:#{yesno(c[:receiving_arrived])}", "原发生到齐:#{yesno(c[:originals_arrived])}",
          "分别签收:#{yesno(c[:separately_signed])}"
        ].join(" ")
        verdict = d.decision == "merged" ? "**归并为同一次复检**" : "各自独立"
        md << "| #{d.group_id} | #{d.work_order} | #{d.process_code} | #{d.candidate_shifts.join("+")} | #{checks} | #{verdict} | #{d.reason.gsub("|", "/")} |\n"
      end
      md << "\n"
      approved_corrections = result.ingestion.corrections.select(&:approved)
      if approved_corrections.any?
        md << "### 单班订正（只改已签那个发生及其班次）\n\n"
        approved_corrections.each do |c|
          targets = result.ingestion.events.select { |e| e.occurrence_id == c.occurrence_id }
          before = targets.map(&:shift).compact.uniq.join(";")
          after = result.ingestion.correction_overrides[c.occurrence_id]&.dig(:shift) || c.corrected_shift || c.shift
          md << "- #{c.id}：工单 #{c.work_order}，发生号 `#{c.occurrence_id}`，班次 #{before} → **#{after}**（批准班次 #{c.approved_shift || after}）；来源 `#{c.source_rel}:#{c.source_row}`\n"
        end
        md << "\n"
      end
      merged_reopen = result.reopened.select { |r| r.level == "merged_cross_shift" }
      md << "### 跨版合并后退回的重开项\n\n"
      if merged_reopen.empty?
        md << "没有跨班合并项在跨版之后被退回。\n\n"
      else
        md << "最新报表指出：跨班合并的复检之后又被退回、且未重新签收的，**恰有 #{merged_reopen.size} 项**：\n\n"
        merged_reopen.each do |r|
          md << "- **#{r.item_id}**（工单 #{r.work_order}，原工序号 #{r.process_code}，班次 #{r.shift}）\n"
          md << "  - 成员出现：#{r.member_trace}\n"
          md << "  - 重开凭据：#{r.reopen_trace}（退回来件 UTC `#{r.opened_at_utc}`）\n"
        end
        md << "\n"
      end

      md << "## 八、全部重开项\n\n"
      if result.reopened.empty?
        md << "当前无重开项。\n\n"
      else
        result.reopened.each do |r|
          md << "- `#{r.item_id}` [#{r.level == "merged_cross_shift" ? "跨班合并项" : "班次项"}] #{r.work_order} #{r.station} #{r.step} #{r.shift} #{r.business_date} — 重开凭据：#{r.reopen_trace}（UTC #{r.opened_at_utc}）\n"
        end
        md << "\n"
      end

      md << "## 九、读取范围与回执\n\n"
      md << "接收人可按 `读取回执.csv` 中的文件位置、SHA256、行数与实际读取时刻核对本次范围；`读取范围.json` 列出每个源卷涉及的工单。未参与重关联的工单不重读源卷。\n\n"
      md << "| 文件 | 角色 | 数据行 | 读取时刻UTC | 涉及工单 |\n| --- | --- | ---: | --- | --- |\n"
      result.ingestion.receipts.sort_by(&:rel_path).each do |r|
        md << "| `#{r.rel_path}` | #{r.role} | #{r.data_rows} | #{Headers.utc_iso(r.read_at_utc)} | #{r.work_orders.join(";")} |\n"
      end
      if result.ingestion.skipped.any?
        md << "\n未能解析的文件：\n\n"
        result.ingestion.skipped.each { |sk| md << "- `#{sk[:rel_path]}`：#{sk[:error]}\n" }
      end

      md << "\n---\n本报表由 `WipMerge` 规则引擎生成；所有数字均可经 `machine/*.csv` 与 `report.json` 复核，每个进度均带原单文件、行号、列与发生号坐标。\n"
      File.write(File.join(out, "WIP联合进度报表.md"), md)
    end

    def write_md_bucket(md, result, status, title)
      rows = result.shift_rows.select { |r| r.joint_status == status }.sort_by { |r| [r.work_order, r.shift] }
      md << "## #{title}（#{rows.size}）\n\n"
      if rows.empty?
        md << "无。\n\n"
        return
      end
      rows.each do |r|
        md << "- **#{r.work_order}** / #{r.station} / #{r.step} / #{r.shift} / 业务日 #{r.business_date}\n"
        md << "  - 甲厂：#{r.a_status || "无来件"}；乙厂：#{r.b_status || "无来件"}\n"
        md << "  - 完成追溯：#{r.completed_trace.empty? ? "—" : r.completed_trace}\n"
        if status == STATUS_REWORKED
          md << "  - 返工/重开追溯：#{r.rework_trace.empty? ? "—" : r.rework_trace}\n"
        else
          md << "  - 历史返工追溯：#{r.rework_trace}\n" if r.rework_trace && !r.rework_trace.empty?
          md << "  - 重新签收：#{r.resign_trace}\n" if r.resign_trace && !r.resign_trace.empty?
        end
        if r.group_id
          md << "  - 重关联：`#{r.group_id}`（#{r.link_decision}）#{r.cross_version_refs && !r.cross_version_refs.empty? ? "；跨版事件：#{r.cross_version_refs}" : ""}\n"
        end
        md << "  - 口径：#{r.reason}\n"
      end
      md << "\n"
    end
  end
end
