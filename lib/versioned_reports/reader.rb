# frozen_string_literal: true

module VersionedReports
  class ScopeViolation < StandardError; end

  # 带范围的读取器：确认操作只能访问批准所需的基线/地区，
  # 越界读取直接抛出 ScopeViolation，保证月卷中已结账的余下范围不被访问。
  class ScopedReader
    def initialize(ledger, baselines:, regions:, business_date:)
      @ledger = ledger
      @scope = AccessScope.new(
        baselines: Array(baselines).uniq,
        regions: Array(regions).uniq,
        business_date: business_date
      )
      @touched_baselines = []
      @touched_regions = []
    end

    attr_reader :scope

    def packets_for_baseline(baseline, business_date)
      ensure_baseline!(baseline)
      @touched_baselines << baseline
      @ledger.packets_for_baseline(baseline, business_date).each do |packet|
        (packet.payload[:lines] || []).each do |line|
          ensure_region!(line.region)
          @touched_regions << line.region
        end
      end
    end

    def transfer(packet)
      packet.payload[:baselines].each { |baseline| ensure_baseline!(baseline) }
      packet.payload[:moves].each do |move|
        move.regions.each { |region| ensure_region!(region) }
      end
      @touched_baselines.concat(packet.payload[:baselines])
      @touched_regions.concat(packet.payload[:moves].flat_map(&:regions))
      packet
    end

    def effective_scope
      AccessScope.new(
        baselines: (@scope.baselines & @touched_baselines.uniq).uniq,
        regions: (@scope.regions & @touched_regions.uniq).uniq,
        business_date: @scope.business_date
      )
    end

    private

    def ensure_baseline!(baseline)
      raise ScopeViolation, "baseline outside scope: #{baseline}" unless @scope.baselines.include?(baseline)
    end

    def ensure_region!(region)
      raise ScopeViolation, "region outside scope: #{region}" unless @scope.regions.include?(region)
    end
  end
end
