module DailyReport
  module Invariants
    module_function

    BUSINESS_DATE = "2026-12-08"
    JIA_OLD_ID = "MD-JIA-DZ-001"
    JIA_NEW_ID = "MD-JIA-DZ-007"
    YI_ID = "MD-YI-DZ-002"
    RENAME_ORDER_ID = "RENAME-JIA-DZ-20261209-01"
    JIA_ITEM_IDS = (1..4).map { |index| format("LR-20261208-%03d", index) }
    YI_ITEM_IDS = (5..10).map { |index| format("LR-20261208-%03d", index) }
    PENDING_ITEM_ID = "LR-20261208-011"

    V1_RELATIVE = "archive/finance/daily_report_2026-12-08_v1.json"
    V2_RELATIVE = "reports/daily_report_2026-12-08_v2.json"
    RESEND_RELATIVE = "resend/resend_2026-12-08_#{RENAME_ORDER_ID}.json"
    PENDING_RELATIVE = "review/pending_verification_2026-12-08.json"
    EVIDENCE_MANIFEST_RELATIVE = "evidence/evidence_manifest.json"
    ARCHIVE_MANIFEST_RELATIVE = "archive/finance/archive_manifest.json"

    def verify_outputs!(output_root, data_dir: DEFAULT_DATA_DIR)
      failures = []
      checks = []

      check_file = lambda do |relative, label|
        path = File.join(output_root, relative)
        if File.file?(path)
          checks << "PASS 存在 #{label}: #{relative}"
          path
        else
          failures << "缺少产物 #{label}: #{relative}"
          nil
        end
      end

      evidence_manifest_path = check_file.call(EVIDENCE_MANIFEST_RELATIVE, "证据清单")
      v1_path = check_file.call(V1_RELATIVE, "财务旧版快照")
      v2_path = check_file.call(V2_RELATIVE, "新版日报")
      resend_path = check_file.call(RESEND_RELATIVE, "定向重发包")
      pending_path = check_file.call(PENDING_RELATIVE, "待核清单")
      archive_manifest_path = check_file.call(ARCHIVE_MANIFEST_RELATIVE, "归档清单")
      check_file.call("reports/daily_report_2026-12-08_v2.csv", "新版 CSV")
      check_file.call("reports/daily_report_2026-12-08_v2.md", "新版 Markdown")
      check_file.call("reports/daily_report_2026-12-08_v1_finance.md", "旧版财务 Markdown 视图")
      check_file.call("resend/resend_notice_2026-12-08.md", "重发说明")
      check_file.call("review/pending_verification_2026-12-08.csv", "待核 CSV")
      check_file.call("run_manifest.json", "运行清单")

      if failures.empty?
        verify_evidence!(output_root, evidence_manifest_path, failures, checks)
        verify_archive!(output_root, v1_path, archive_manifest_path, failures, checks)
        v1 = Support.load_json(v1_path)
        v2 = Support.load_json(v2_path)
        resend = Support.load_json(resend_path)
        pending = Support.load_json(pending_path)
        verify_v1!(v1, v1_path, failures, checks)
        verify_v2!(v2, failures, checks)
        verify_rename_consistency!(v1, v2, resend, failures, checks)
        verify_resend!(resend, failures, checks)
        verify_pending!(pending, v2, failures, checks)
        verify_fixture_alignment!(data_dir, v1, v2, failures, checks)
      end

      if failures.empty?
        checks << "ALL SCENARIO INVARIANTS PASSED (#{checks.count { |line| line.start_with?('PASS') }} checks)"
        checks
      else
        raise ScenarioError, "日报场景校验失败：\n  - #{failures.join("\n  - ")}"
      end
    end

    def verify_evidence!(output_root, manifest_path, failures, checks)
      manifest = Support.load_json(manifest_path)
      unless manifest["file_count"] == manifest["files"].size
        failures << "证据清单 file_count 与条目数不一致"
      end
      manifest["files"].each do |entry|
        absolute = File.join(output_root, entry["path"])
        unless File.file?(absolute)
          failures << "证据文件缺失: #{entry['path']}"
          next
        end
        actual = Support.sha256_file(absolute)
        if actual != entry["sha256"]
          failures << "证据哈希不一致: #{entry['path']}"
        end
      end
      request_ids = manifest["files"].select { |entry| entry["kind"] == "original_request" }.map { |entry| entry["evidence_id"] }
      receipt_ids = manifest["files"].select { |entry| entry["kind"] == "formal_receipt" }.map { |entry| entry["evidence_id"] }
      if request_ids.sort != JIA_ITEM_IDS.map { |id| id.sub("LR-", "REQ-") } + YI_ITEM_IDS.map { |id| id.sub("LR-", "REQ-") } + [PENDING_ITEM_ID.sub("LR-", "REQ-")]
        failures << "原始请求证据数量/ID 与 11 件来件不一致"
      else
        checks << "PASS 11 份原始请求证据全部留存且哈希可核验"
      end
      if receipt_ids.sort != %w[RCPT-FORMAL-JIA-DZ-20261208 RCPT-FORMAL-YI-DZ-20261208]
        failures << "正式回执证据不是约定的两份"
      else
        checks << "PASS 两份带地理标识的正式回执证据全部留存且哈希可核验"
      end
    end

    def verify_archive!(output_root, v1_path, archive_manifest_path, failures, checks)
      manifest = Support.load_json(archive_manifest_path)
      entry = manifest["files"].find { |file| file["path"] == V1_RELATIVE }
      if entry.nil?
        failures << "归档清单未登记财务 v1 快照"
        return
      end
      actual = Support.sha256_file(v1_path)
      if actual != entry["sha256"]
        failures << "财务 v1 快照哈希与归档清单不一致（文件可能被改写）"
      else
        checks << "PASS 财务已发 v1 快照冻结完整（SHA-256 一致）"
      end
      raw = File.binread(v1_path)
      if raw.include?(JIA_NEW_ID)
        failures << "财务 v1 旧副本中出现更名后新稳定 ID，旧归属被污染"
      else
        checks << "PASS 重开财务旧副本只见旧归属（不含新稳定 ID #{JIA_NEW_ID}）"
      end
    end

    def verify_v1!(v1, _v1_path, failures, checks)
      unless v1["report_id"] == "DAILY-REPORT-20261208-V1" && v1["version"] == 1 && v1["sent_to"] == "finance"
        failures << "v1 不是发给财务的第一版快照"
      end
      unless v1["status"] == "sent_to_finance_immutable"
        failures << "v1 状态不是不可变已发送"
      end
      counts = store_counts(v1["rows"])
      assert_count(failures, checks, "v1 甲区原 ID #{JIA_OLD_ID} 为 4 件", counts[JIA_OLD_ID]&.dig(:count) == 4,
                   "实际 #{counts[JIA_OLD_ID]&.dig(:count)}")
      assert_ids(failures, checks, "v1 甲区 4 件正是 #{JIA_ITEM_IDS.join(',')}",
                 counts[JIA_OLD_ID]&.dig(:ids).sort == JIA_ITEM_IDS, counts[JIA_OLD_ID]&.dig(:ids).sort)
      assert_count(failures, checks, "v1 乙区 #{YI_ID} 为 6 件", counts[YI_ID]&.dig(:count) == 6,
                   "实际 #{counts[YI_ID]&.dig(:count)}")
      assert_ids(failures, checks, "v1 乙区 6 件正是 #{YI_ITEM_IDS.join(',')}",
                 counts[YI_ID]&.dig(:ids).sort == YI_ITEM_IDS, counts[YI_ID]&.dig(:ids).sort)
      if v1["pending_rows"].size == 1 && v1["pending_rows"].first["item_id"] == PENDING_ITEM_ID &&
         v1["pending_rows"].first["status"] == "pending_district_verification"
        checks << "PASS v1 缺区行 #{PENDING_ITEM_ID} 标记待核"
      else
        failures << "v1 缺区待核行不符合预期"
      end
    end

    def verify_v2!(v2, failures, checks)
      unless v2["report_id"] == "DAILY-REPORT-20261208-V2" && v2["version"] == 2 && v2["supersedes"] == "DAILY-REPORT-20261208-V1"
        failures << "v2 未正确替代 v1"
      end
      counts = store_counts(v2["rows"])
      assert_count(failures, checks, "v2 新 ID #{JIA_NEW_ID} 承接甲区 4 件", counts[JIA_NEW_ID]&.dig(:count) == 4,
                   "实际 #{counts[JIA_NEW_ID]&.dig(:count)}")
      assert_ids(failures, checks, "v2 新 ID 的 4 件正是原甲区 4 件",
                 counts[JIA_NEW_ID]&.dig(:ids).sort == JIA_ITEM_IDS, counts[JIA_NEW_ID]&.dig(:ids).sort)
      if counts[JIA_OLD_ID].nil? || counts[JIA_OLD_ID][:count].zero?
        checks << "PASS v2 中甲区原 ID #{JIA_OLD_ID} 下为 0 件（4 件已转出）"
      else
        failures << "v2 仍有 #{counts[JIA_OLD_ID][:count]} 件挂在甲区原 ID"
      end
      assert_count(failures, checks, "v2 乙区 #{YI_ID} 仍为 6 件", counts[YI_ID]&.dig(:count) == 6,
                   "实际 #{counts[YI_ID]&.dig(:count)}")
      assert_ids(failures, checks, "v2 乙区 6 件未变动", counts[YI_ID]&.dig(:ids).sort == YI_ITEM_IDS,
                 counts[YI_ID]&.dig(:ids).sort)
      moved = v2["rows"].select { |row| row["attribution_change"] && row["attribution_change"]["rename_order_id"] == RENAME_ORDER_ID }
      if moved.size == 4 && moved.all? { |row| row["attribution_change"]["from_store_id"] == JIA_OLD_ID && row["attribution_change"]["to_store_id"] == JIA_NEW_ID }
        checks << "PASS v2 中 4 件变更均记录 #{JIA_OLD_ID} → #{JIA_NEW_ID} 与签批 ID"
      else
        failures << "v2 更名变更记录不完整（应为 4 条 old→new）"
      end
      if v2["pending_rows"].size == 1 && v2["pending_rows"].first["item_id"] == PENDING_ITEM_ID &&
         v2["pending_rows"].first["store_id"].nil?
        checks << "PASS v2 缺区行继续待核且未分配稳定 ID"
      else
        failures << "v2 缺区行状态错误"
      end
    end

    def verify_rename_consistency!(v1, v2, resend, failures, checks)
      v1_moved = v1["rows"].select { |row| row["store_id"] == JIA_OLD_ID }.map { |row| row["item_id"] }.sort
      v2_moved = v2["rows"].select { |row| row["store_id"] == JIA_NEW_ID }.map { |row| row["item_id"] }.sort
      if v1_moved == JIA_ITEM_IDS && v2_moved == JIA_ITEM_IDS && v1_moved == v2_moved
        checks << "PASS 新旧版本移动集合一致：#{JIA_ITEM_IDS.join(',')}"
      else
        failures << "v1→v2 移动集合不一致 v1=#{v1_moved.inspect} v2=#{v2_moved.inspect}"
      end
      correction_ids = resend["corrections"].map { |correction| correction["item_id"] }.sort
      if correction_ids == JIA_ITEM_IDS
        checks << "PASS 重发包更正集合与移动的 4 件完全一致"
      else
        failures << "重发包更正集合 #{correction_ids.inspect} 与甲区移动集合不符"
      end
    end

    def verify_resend!(resend, failures, checks)
      unless resend["kind"] == "impact_scoped_attribution_correction"
        failures << "重发包类型不是影响范围受限的更正包"
      end
      if resend["affected"]["row_count"] == 4 && resend["affected"]["item_ids"].sort == JIA_ITEM_IDS
        checks << "PASS 重发包仅含真正受影响的 4 件"
      else
        failures << "重发包 affected 计数/ID 错误"
      end
      bad = resend["corrections"].reject do |correction|
        correction["business_date"] == BUSINESS_DATE &&
          correction["attribution_before"]["store_id"] == JIA_OLD_ID &&
          correction["attribution_after"]["store_id"] == JIA_NEW_ID &&
          correction["rename_order_id"] == RENAME_ORDER_ID
      end
      if bad.empty?
        checks << "PASS 每条更正都限定业务日 #{BUSINESS_DATE} 且归属 old→new"
      else
        failures << "存在不符合更名口径的更正条目: #{bad.map { |c| c['correction_id'] }.join(',')}"
      end
      excluded_yi = resend["excluded"]["unchanged_store_rows"].find { |entry| entry["store_id"] == YI_ID }
      if excluded_yi && excluded_yi["item_count"] == 6 && excluded_yi["item_ids"].sort == YI_ITEM_IDS
        checks << "PASS 重发包显式排除乙区 6 件（归属未影响，不重发）"
      else
        failures << "重发包未正确排除乙区 6 件"
      end
      excluded_pending = resend["excluded"]["pending_rows"]
      if excluded_pending["item_count"] == 1 && excluded_pending["item_ids"] == [PENDING_ITEM_ID]
        checks << "PASS 重发包显式排除缺区待核行 #{PENDING_ITEM_ID}"
      else
        failures << "重发包未正确排除缺区行"
      end
      if resend["excluded"]["periods_out_of_scope"].empty?
        checks << "PASS 数据集中不存在范围外业务日，期间范围恰为 #{BUSINESS_DATE}"
      else
        failures << "存在未说明的范围外期间: #{resend['excluded']['periods_out_of_scope'].inspect}"
      end
      expected_hash = Support.sha256_hex(Support.serialize_json(resend["corrections"]))
      if resend["corrections_sha256"] == expected_hash
        checks << "PASS 重发更正条目哈希自洽"
      else
        failures << "重发包 corrections_sha256 与实际更正内容不符"
      end
      trigger = resend["trigger"]
      if trigger["rename_signed_after_same_day_intake"] == true &&
         Support.parse_time(trigger["signed_at"]) > Support.parse_time(trigger["latest_affected_warehoused_at"])
        checks << "PASS 更名签批晚于 4 件同日来件入仓，时序条件成立"
      else
        failures << "更名时序条件（签批晚于入仓）未成立"
      end
    end

    def verify_pending!(pending, v2, failures, checks)
      if pending["business_date"] == BUSINESS_DATE && pending["pending_count"] == 1 &&
         pending["rows"].size == 1 && pending["rows"].first["item_id"] == PENDING_ITEM_ID
        checks << "PASS 待核清单文件只含缺区行 #{PENDING_ITEM_ID}"
      else
        failures << "待核清单内容错误"
      end
      if pending["rows"].first.dig("evidence", "request_sha256") == v2["pending_rows"].first.dig("evidence", "request_sha256")
        checks << "PASS 待核行仍引用并保留原请求证据"
      else
        failures << "待核行原请求证据引用在清单与日报间不一致"
      end
    end

    def verify_fixture_alignment!(data_dir, v1, v2, failures, checks)
      submission = Support.load_json(File.join(data_dir, "submission_list.json"))
      receipts = Support.load_json(File.join(data_dir, "receipts.json"))
      orders = Support.load_json(File.join(data_dir, "rename_orders.json"))
      unless submission["items"].size == 11
        failures << "上报清单来件总数不是 11"
      end
      unless receipts["receipts"].size == 2 &&
             receipts["receipts"].all? { |receipt| receipt.dig("geo_marker", "geo_code") }
        failures << "正式回执不是两份或缺少地理标识"
      end
      order = orders["orders"].first
      unless order["rename_order_id"] == RENAME_ORDER_ID &&
             order["old_store_id"] == JIA_OLD_ID && order["new_store_id"] == JIA_NEW_ID &&
             order["designated_business_dates"] == [BUSINESS_DATE]
        failures << "更名签批口径与场景约定不一致"
      end
      v1_items = v1["rows"].map { |row| row["item_id"] } + v1["pending_rows"].map { |row| row["item_id"] }
      if v1_items.sort == submission["items"].map { |item| item["item_id"] }.sort
        checks << "PASS 日报覆盖上报清单全部 11 件来件，无遗漏无多余"
      else
        failures << "日报行集合与上报清单不一致"
      end
      if v2["rows"].size + v2["pending_rows"].size == 11
        checks << "PASS 新版日报仍覆盖全部 11 件"
      end
    end

    def store_counts(rows)
      rows.each_with_object(Hash.new { |hash, key| hash[key] = { count: 0, ids: [] } }) do |row, counts|
        next if row["store_id"].nil?
        entry = counts[row["store_id"]]
        entry[:count] += 1
        entry[:ids] << row["item_id"]
      end
    end

    def assert_count(failures, checks, label, ok, detail)
      if ok
        checks << "PASS #{label}"
      else
        failures << "#{label} —— #{detail}"
      end
    end

    def assert_ids(failures, checks, label, ok, actual)
      if ok
        checks << "PASS #{label}"
      else
        failures << "#{label} —— 实际 #{actual.inspect}"
      end
    end
  end
end
