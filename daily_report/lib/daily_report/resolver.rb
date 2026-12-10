module DailyReport
  class Resolver
    SAME_NAME = "东站"
    GEO_TOLERANCE_KM = 1.0

    def initialize(store_profiles:, receipts:)
      @stores = store_profiles["stores"]
      @receipts = receipts["receipts"]
      @receipt_by_id = @receipts.each_with_object({}) { |receipt, map| map[receipt["receipt_id"]] = receipt }
      @receipt_by_item = {}
      @receipts.each do |receipt|
        receipt["acknowledges_item_ids"].each do |item_id|
          @receipt_by_item[item_id] = receipt
        end
      end
      @stores_by_geo_code = @stores.each_with_object({}) do |store, map|
        map[store.dig("geo_marker", "geo_code")] = store
      end
    end

    attr_reader :receipt_by_id, :receipt_by_item, :stores_by_geo_code

    def resolve(item, as_of:, evidence:)
      raw_request = item["raw_request"]
      requested_name = raw_request["target_store_name"]
      name_candidates = stores_named(requested_name, as_of)
      receipt = @receipt_by_item[item["item_id"]]

      disambiguation = {
        "requested_name" => requested_name,
        "raw_district" => raw_request["district"],
        "candidate_store_ids" => name_candidates.map { |store| store["store_id"] },
        "candidate_districts" => name_candidates.map { |store| store["district"] },
        "resolution_basis" => nil,
        "receipt_id" => receipt&.[]("receipt_id"),
        "geo_code" => receipt&.dig("geo_marker", "geo_code"),
        "geo_distance_km" => nil,
        "decision" => nil
      }

      if raw_request["district"].nil? && receipt.nil?
        return pending_row(item, evidence, disambiguation,
                          reason: "来件缺区：原始请求未填写行政区，且没有覆盖该件的带地理标识正式回执，无法在两家同名「东站」间判定。")
      end

      unless receipt && receipt.dig("geo_marker", "geo_code")
        return pending_row(item, evidence, disambiguation,
                          reason: "缺少带地理标识的正式回执，同名门店无法区分，继续待核。")
      end

      geo_code = receipt.dig("geo_marker", "geo_code")
      geo_matches = name_candidates.select do |store|
        store.dig("geo_marker", "geo_code") == geo_code
      end

      if geo_matches.empty?
        profile_store = @stores_by_geo_code[geo_code]
        return pending_row(item, evidence, disambiguation,
                           reason: "回执地理标识 #{geo_code} 与请求同名门店档案均不匹配（档案命中：#{profile_store&.[]("store_id")}），转待核。")
      end

      if geo_matches.size > 1
        return pending_row(item, evidence, disambiguation,
                           reason: "回执地理标识同时命中多家同名门店稳定 ID，需人工核验。")
      end

      store = geo_matches.first
      distance = Support.haversine_km(
        receipt.dig("geo_marker", "lat"), receipt.dig("geo_marker", "lng"),
        store.dig("geo_marker", "lat"), store.dig("geo_marker", "lng")
      ).round(4)
      disambiguation["geo_distance_km"] = distance
      if distance > GEO_TOLERANCE_KM
        return pending_row(item, evidence, disambiguation,
                           reason: "回执坐标与门店档案坐标相距 #{distance} km，超过容差 #{GEO_TOLERANCE_KM} km，转待核。")
      end

      disambiguation["resolution_basis"] = "formal_receipt_geo_marker"
      disambiguation["decision"] = "matched_store"

      resolved_row(item, store, receipt, disambiguation, evidence)
    end

    private

    def stores_named(name, as_of)
      cutoff = Support.parse_time(as_of)
      @stores.select do |store|
        names = store["name_history"] || [store["name"]]
        names.include?(name) && Support.parse_time(store["registered_at"]) <= cutoff
      end.sort_by { |store| [Support.parse_time(store["registered_at"]), store["store_id"]] }
    end

    def evidence_refs(item, receipt, evidence)
      request_id = item["request_id"]
      {
        "request_file" => "evidence/requests/#{request_id}.json",
        "request_sha256" => evidence.hashes.fetch(request_id),
        "receipt_file" => receipt ? "evidence/receipts/#{receipt['receipt_id']}.json" : nil,
        "receipt_sha256" => receipt ? evidence.hashes.fetch(receipt["receipt_id"]) : nil
      }
    end

    def base_row(item, evidence, disambiguation)
      {
        "row_id" => nil,
        "item_id" => item["item_id"],
        "request_id" => item["request_id"],
        "business_date" => item["business_date"],
        "warehoused_at" => item["warehoused_at"],
        "intake_channel" => item["intake_channel"],
        "line_items" => item["raw_request"]["documents"],
        "name_disambiguation" => disambiguation,
        "evidence" => evidence_refs(item, @receipt_by_item[item["item_id"]], evidence)
      }
    end

    def resolved_row(item, store, receipt, disambiguation, evidence)
      row = base_row(item, evidence, disambiguation)
      row.merge!(
        "status" => "resolved",
        "district" => store["district"],
        "store_id" => store["store_id"],
        "store_name" => store["name"],
        "geo_code" => store.dig("geo_marker", "geo_code"),
        "receipt_id" => receipt["receipt_id"],
        "receipt_number" => receipt["receipt_number"],
        "resolved_by" => "store_profile_plus_formal_receipt_geo"
      )
      row["evidence"] = evidence_refs(item, receipt, evidence)
      row
    end

    def pending_row(item, evidence, disambiguation, reason:)
      row = base_row(item, evidence, disambiguation)
      row.merge!(
        "status" => "pending_district_verification",
        "district" => nil,
        "store_id" => nil,
        "store_name" => item["raw_request"]["target_store_name"],
        "geo_code" => disambiguation["geo_code"],
        "receipt_id" => disambiguation["receipt_id"],
        "resolved_by" => nil,
        "pending_reason" => reason,
        "review_action" => "核实行政区并补充可匹配门店档案地理标识的正式回执后再归属"
      )
      row
    end
  end
end
