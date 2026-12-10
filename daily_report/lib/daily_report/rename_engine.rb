module DailyReport
  module RenameEngine
    module_function

    def affected?(row, order)
      row["status"] == "resolved" &&
        order["designated_business_dates"].include?(row["business_date"]) &&
        row["store_id"] == order["old_store_id"]
    end

    def affected_rows(rows, order)
      rows.select { |row| affected?(row, order) }
          .sort_by { |row| [row["warehoused_at"], row["item_id"]] }
    end

    def out_of_scope_business_dates(all_items, order)
      in_scope = order["designated_business_dates"]
      all_items.map { |item| item["business_date"] }.uniq.reject { |date| in_scope.include?(date) }.sort
    end

    def apply_to_row(row, order, new_store, changed_at)
      updated = row.dup
      updated["store_id"] = order["new_store_id"]
      updated["store_name"] = new_store ? new_store["name"] : row["store_name"]
      updated["geo_code"] = new_store ? new_store.dig("geo_marker", "geo_code") : row["geo_code"]
      updated["attribution_change"] = {
        "change" => "historical_rename_reassignment",
        "rename_order_id" => order["rename_order_id"],
        "from_store_id" => order["old_store_id"],
        "to_store_id" => order["new_store_id"],
        "new_store_name" => updated["store_name"],
        "changed_at" => changed_at
      }
      updated
    end
  end

  class ResendPlanner
    include Support

    def initialize(store_profiles:)
      @stores_by_id = store_profiles["stores"].each_with_object({}) do |store, map|
        map[store["store_id"]] = store
      end
    end

    def build_package(v1_report:, submission_data:, order:, created_at:)
      affected = RenameEngine.affected_rows(v1_report["rows"], order)
      corrections = affected.each_with_index.map do |row, index|
        build_correction(row, order, index + 1)
      end

      affected_ids = affected.map { |row| row["item_id"] }
      unchanged_groups = v1_report["rows"].reject { |row| affected_ids.include?(row["item_id"]) }
                                           .group_by { |row| row["store_id"] }
                                           .map do |store_id, rows|
        {
          "store_id" => store_id,
          "district" => rows.first["district"],
          "store_name" => rows.first["store_name"],
          "item_count" => rows.size,
          "item_ids" => rows.map { |row| row["item_id"] }.sort,
          "reason" => "门店稳定 ID 不在更名签批的 old_store_id 范围内，归属与期间均未改变"
        }
      end.sort_by { |entry| entry["store_id"] }

      pending_entries = v1_report["pending_rows"].map do |row|
        { "item_id" => row["item_id"], "reason" => row["pending_reason"] }
      end

      latest_warehouse = affected.map { |row| row["warehoused_at"] }.max
      signed_at = order["signed_at"]
      periods = order["designated_business_dates"].map do |business_date|
        period_rows = corrections.select { |correction| correction["business_date"] == business_date }
        {
          "business_date" => business_date,
          "report_period" => business_date,
          "from_store_id" => order["old_store_id"],
          "to_store_id" => order["new_store_id"],
          "correction_count" => period_rows.size,
          "correction_ids" => period_rows.map { |correction| correction["correction_id"] }
        }
      end

      package = {
        "schema" => "gsb.daily_report.resend_package/v1",
        "package_id" => "RESEND-#{order['designated_business_dates'].first}-#{order['rename_order_id']}",
        "kind" => "impact_scoped_attribution_correction",
        "created_at" => created_at,
        "trigger" => {
          "event" => "signed_historical_rename",
          "event_label" => "甲区历史更名签批生效",
          "rename_order_id" => order["rename_order_id"],
          "signed_at" => signed_at,
          "latest_affected_warehoused_at" => latest_warehouse,
          "rename_signed_after_same_day_intake" => parse_time(signed_at) > parse_time(latest_warehouse)
        },
        "selection_rule" => "业务日属于更名签批指定期间，且 v1 行当前挂在 old_store_id 下；其余归属与期间一律不选",
        "scope" => {
          "business_dates" => order["designated_business_dates"],
          "periods" => order["designated_periods"]
        },
        "affected" => {
          "row_count" => corrections.size,
          "item_ids" => affected_ids,
          "periods" => periods
        },
        "corrections" => corrections,
        "excluded" => {
          "unchanged_store_rows" => unchanged_groups,
          "pending_rows" => {
            "item_count" => pending_entries.size,
            "item_ids" => pending_entries.map { |entry| entry["item_id"] },
            "entries" => pending_entries,
            "reason" => "缺区行归属未定，继续待核，不随更名重发"
          },
          "periods_out_of_scope" => RenameEngine.out_of_scope_business_dates(
            submission_data["items"], order
          )
        },
        "delivery" => {
          "mode" => "resend_only_affected_attribution_and_period",
          "recipient" => "上报接收方与财务更正通道",
          "preserves_original_finance_snapshot" => true
        },
        "corrections_sha256" => sha256_hex(serialize_json(corrections))
      }
      package
    end

    private

    def build_correction(row, order, sequence)
      new_store = @stores_by_id[order["new_store_id"]]
      {
        "correction_id" => format("CORR-%s-%03d", order["designated_business_dates"].first.delete("-"), sequence),
        "item_id" => row["item_id"],
        "request_id" => row["request_id"],
        "row_id_v1" => row["row_id"],
        "business_date" => row["business_date"],
        "warehoused_at" => row["warehoused_at"],
        "attribution_before" => {
          "district" => row["district"],
          "store_id" => row["store_id"],
          "store_name" => row["store_name"],
          "geo_code" => row["geo_code"]
        },
        "attribution_after" => {
          "district" => order["district"],
          "store_id" => order["new_store_id"],
          "store_name" => new_store ? new_store["name"] : nil,
          "geo_code" => new_store ? new_store.dig("geo_marker", "geo_code") : nil
        },
        "rename_order_id" => order["rename_order_id"],
        "signed_at" => order["signed_at"],
        "receipt_id" => row["receipt_id"],
        "request_sha256" => row["evidence"]["request_sha256"],
        "receipt_sha256" => row["evidence"]["receipt_sha256"]
      }
    end
  end
end
