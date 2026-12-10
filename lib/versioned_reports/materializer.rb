# frozen_string_literal: true

module VersionedReports
  class InvalidTransfer < StandardError; end

  # 纯计算：把同一业务版本（业务日期+基线+版次）收到的报文按接收次序投影。
  #
  # 规则：
  # - 更正可以早于全量到达，但只有同版次全量底稿到齐后才并入；
  #   并入时以全量为底，再按接收次序叠更正（甲先被改为 9、全量给 6，最终取 9）。
  # - 重发全量只新增接收记录，投影只看报文内容，历史视图不被重算。
  # - 转移单经台账确认后原子落账；只到齐一边时原报表保持不变，绝不先减后加。
  class Materializer
    def self.project(packets, receipts: [])
      new(packets, receipts).call
    end

    def self.apply_lines!(values, regions, lines)
      lines.each do |line|
        values[line.store] = line.value
        regions[line.store] = line.region if line.region
      end
    end

    # 先整单校验、再统一落账：任一门店归属与转移单不符则整单作废，
    # 不会出现移出地区已扣减、移入地区尚未增加的中间态。
    def self.apply_moves!(values, regions, moves)
      moves.each do |move|
        current = regions[move.store]
        next if current == move.to_region

        unless current == move.from_region
          raise InvalidTransfer,
                "门店 #{move.store} 当前归属 #{current.inspect}，无法从 #{move.from_region} 转出"
        end
      end
      moves.each { |move| regions[move.store] = move.to_region }
    end

    def initialize(packets, receipts)
      @packets = packets.sort_by(&:received_at)
      @receipts = receipts
    end

    def call
      full = @packets.find { |packet| packet.kind == :full }
      missing = full ? [] : ["全量底稿 v#{edition} 未到齐"]

      values = {}
      regions = {}
      if full
        self.class.apply_lines!(values, regions, full.payload[:lines])
        corrections.each do |packet|
          self.class.apply_lines!(values, regions, packet.payload[:lines])
        end
        transfer&.then { |packet| self.class.apply_moves!(values, regions, packet.payload[:moves]) }
      end

      Projection.new(
        business_date: business_date,
        baseline: baseline,
        edition: edition,
        ready: !full.nil?,
        store_values: values,
        store_regions: regions,
        receipts: @receipts,
        missing: missing
      )
    end

    private

    def corrections
      @packets.select { |packet| packet.kind == :correction }
    end

    def transfer
      @packets.find { |packet| packet.kind == :transfer }
    end

    def business_date
      any_packet.business_date
    end

    def baseline
      any_packet.baseline
    end

    def edition
      any_packet.edition
    end

    def any_packet
      @packets.first
    end
  end
end
