module DailyReport
  class ReportBuilder
    include Support

    V1_BUILT_AT = "2026-12-08T18:00:00+08:00"
    V1_SENT_AT = "2026-12-08T18:30:00+08:00"
    BUSINESS_DATE = "2026-12-08"

    def self.build_v1(resolved_rows, pending_rows, sources)
      rows = resolved_rows.sort_by { |row| [row["warehoused_at"], row["item_id"]] }
                           .each_with_index.map { |row, index| row.merge("row_id" => format("ROW-V1-%03d", index + 1)) }
      pendings = pending_rows.sort_by { |row| [row["warehoused_at"], row["item_id"]] }
                             .each_with_index.map { |row, index| row.merge("row_id" => format("ROW-V1-PEND-%03d", index + 1)) }

      {
        "schema" => "gsb.daily_report/report/v1",
        "title" => "门店档案与上报清单合并日报（2026-12-08 · 已发财务旧版）",
        "report_id" => "DAILY-REPORT-20261208-V1",
        "version" => 1,
        "business_date" => BUSINESS_DATE,
        "report_period" => BUSINESS_DATE,
        "built_at" => V1_BUILT_AT,
        "status" => "sent_to_finance_immutable",
        "status_label" => "已发送财务·冻结快照（旧归属）",
        "sent_to" => "finance",
        "sent_to_label" => "财务部门",
        "sent_at" => V1_SENT_AT,
        "merge_sources" => sources,
        "summary" => summary(rows, pendings),
        "rows" => rows,
        "pending_rows" => pendings,
        "notes" => [
          "本日报由门店档案（store_profiles.json）与上报清单（submission_list.json）合并，并以两份带地理标识的正式回执（receipts.json）区分甲、乙两区同名「东站」。",
          "甲区「东站」按回执地理标识 GEO-JIA-DONGZHAN-01 归属原稳定 ID MD-JIA-DZ-001，共 4 件；乙区「东站」按 GEO-YI-DONGZHAN-02 归属稳定 ID MD-YI-DZ-002，共 6 件。",
          "LR-20261208-011 原始请求缺区且无匹配地理回执，列待核，不计入甲、乙任何一区。",
          "本版本发送于甲区历史更名签批之前，按发送时点的档案归属冻结；后续更名不回写本副本。"
        ]
      }
    end

    def self.build_v2(v1_report, order, store_profiles, changed_at)
      stores_by_id = store_profiles["stores"].each_with_object({}) { |store, map| map[store["store_id"]] = store }
      new_store = stores_by_id[order["new_store_id"]]

      moved_item_ids = RenameEngine.affected_rows(v1_report["rows"], order).map { |row| row["item_id"] }
      rows = v1_report["rows"].map do |row|
        if RenameEngine.affected?(row, order)
          updated = RenameEngine.apply_to_row(row, order, new_store, changed_at)
          updated["source_row_id_v1"] = row["row_id"]
          updated
        else
          row.dup
        end
      end
      rows = rows.sort_by { |row| [row["store_id"] == order["new_store_id"] ? 0 : 1, row["warehoused_at"], row["item_id"]] }
                 .each_with_index.map do |row, index|
        row.merge("row_id" => format("ROW-V2-%03d", index + 1))
      end

      pending_rows = v1_report["pending_rows"].map { |row| row.dup.merge("row_id" => "ROW-V2-PEND-001") }

      movements = [{
        "rename_order_id" => order["rename_order_id"],
        "district" => order["district"],
        "from_store_id" => order["old_store_id"],
        "to_store_id" => order["new_store_id"],
        "new_store_name" => new_store["name"],
        "designated_business_dates" => order["designated_business_dates"],
        "moved_item_count" => moved_item_ids.size,
        "moved_item_ids" => moved_item_ids
      }]

      {
        "schema" => "gsb.daily_report/report/v2",
        "title" => "门店档案与上报清单合并日报（2026-12-08 · 更名后新版）",
        "report_id" => "DAILY-REPORT-20261208-V2",
        "version" => 2,
        "business_date" => BUSINESS_DATE,
        "report_period" => BUSINESS_DATE,
        "built_at" => changed_at,
        "status" => "current_after_historical_rename",
        "status_label" => "当前新版（甲区历史更名已归属新稳定 ID）",
        "supersedes" => v1_report["report_id"],
        "rename_order_id" => order["rename_order_id"],
        "merge_sources" => v1_report["merge_sources"].merge(
          "rename_orders" => "data/rename_orders.json",
          "v1_snapshot" => "output/archive/finance/daily_report_2026-12-08_v1.json"
        ),
        "summary" => summary(rows, pending_rows),
        "attribution_movements" => movements,
        "rows" => rows,
        "pending_rows" => pending_rows,
        "notes" => [
          "依据已签批的甲区历史更名 RENAME-JIA-DZ-20261209-01，指定业务日 2026-12-08 的 4 件来件由原稳定 ID MD-JIA-DZ-001 转归新稳定 ID MD-JIA-DZ-007。",
          "乙区 MD-YI-DZ-002 的 6 件归属不变。",
          "缺区行 LR-20261208-011 继续待核。",
          "v1 财务快照保持旧归属可重开；本次仅对真正受影响的归属与期间生成定向重发包，不整报重发。",
          "首次未区分同名行的原始请求与两份正式回执证据完整保留于 evidence 目录并登记哈希。"
        ]
      }
    end

    def self.build_pending_file(v2_report, generated_at)
      {
        "schema" => "gsb.daily_report/pending_review/v1",
        "business_date" => BUSINESS_DATE,
        "generated_at" => generated_at,
        "pending_count" => v2_report["pending_rows"].size,
        "rows" => v2_report["pending_rows"]
      }
    end

    def self.summary(rows, pending_rows)
      by_store = rows.group_by { |row| row["store_id"] }.map do |store_id, grouped|
        entry = {
          "store_id" => store_id,
          "district" => grouped.first["district"],
          "store_name" => grouped.first["store_name"],
          "item_count" => grouped.size,
          "item_ids" => grouped.map { |row| row["item_id"] }.sort
        }
        change = grouped.first["attribution_change"]
        if change && change["to_store_id"] == store_id
          entry["note"] = "经 #{change['rename_order_id']} 由 #{change['from_store_id']} 转入"
        elsif grouped.any? { |row| row["attribution_change"] }
          entry["note"] = "含更名转入行"
        end
        entry
      end.sort_by { |entry| [district_order(entry["district"]), entry["store_id"].to_s] }

      {
        "total_incoming_items" => rows.size + pending_rows.size,
        "resolved_rows" => rows.size,
        "pending_verification" => pending_rows.size,
        "by_store" => by_store
      }
    end

    DISTRICT_ORDER = { "甲区" => 0, "乙区" => 1 }.freeze

    def self.district_order(district)
      DISTRICT_ORDER.fetch(district, 9)
    end
  end
end
