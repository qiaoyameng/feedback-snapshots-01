# frozen_string_literal: true

module VersionedReports
  # 一份从同一下载地址收到的报文。
  # kind: :full 全量底稿 | :correction 局部更正 | :transfer 跨区门店转移
  Packet = Struct.new(:packet_id, :business_date, :baseline, :edition, :kind,
                      :payload, :received_at, keyword_init: true) do
    def revision_key
      [business_date, baseline, edition]
    end
  end

  # 一条门店数值。全量底稿携带全部门店；更正只携带被更正的门店。
  Line = Struct.new(:store, :value, :region, keyword_init: true)

  # 转移单中的一条门店关系迁移：门店从 from_region 迁入 to_region。
  Move = Struct.new(:store, :from_region, :to_region, keyword_init: true) do
    def regions
      [from_region, to_region]
    end
  end

  # 接收记录：每份报文单独留痕，重发不会覆盖前一次，可凭它打开当次真实来源。
  Receipt = Struct.new(:seq, :packet, :source_uri, keyword_init: true) do
    def description
      "#{packet.kind} #{packet.baseline} v#{packet.edition} \##{seq} (#{source_uri})"
    end
  end

  # 单个业务版本（日期+基线+版次）按接收次序投影出的结果。
  Projection = Struct.new(:business_date, :baseline, :edition, :ready,
                          :store_values, :store_regions, :receipts, :missing,
                          keyword_init: true) do
    def ready?
      ready
    end

    def region_totals
      totals = Hash.new(0)
      store_values.each_key do |store|
        totals[store_regions[store]] += store_values[store]
      end
      totals
    end

    def grand_total
      region_totals.values.sum
    end
  end

  # 某个业务版本当前可对外发布的视图。
  Snapshot = Struct.new(:business_date, :baseline, :edition, :status,
                        :store_values, :store_regions, :region_totals,
                        :grand_total, :receipts, :cutoffs, :gap,
                        keyword_init: true) do
    def published?
      status == :published
    end

    def value_of(store)
      store_values[store]
    end

    def region_of(store)
      store_regions[store]
    end
  end

  # 待补缺口：该版本还缺哪类报文 / 缺哪些地区的转移半边。
  Gap = Struct.new(:business_date, :baseline, :edition, :missing, keyword_init: true) do
    def to_a
      missing
    end
  end

  # 一条按次序留痕的批准（转移或更正），保留批准前后各地区截点。
  Approval = Struct.new(:seq, :kind, :packet_id, :business_date, :baselines,
                        :region_totals_before, :region_totals_after,
                        :cutoffs, :access_scope, :approved_at, keyword_init: true)

  # 一次确认操作实际读取过的数据范围，用于最小权限核对。
  AccessScope = Struct.new(:baselines, :regions, :business_date, keyword_init: true) do
    def covers?(other_baseline, other_region)
      baselines.include?(other_baseline) && regions.include?(other_region)
    end
  end
end
