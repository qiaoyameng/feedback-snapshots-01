# frozen_string_literal: true

module DailyInventory
  # Normalizes the region/date vocabulary used by the story, the station
  # payloads and the on-disk window keys.
  #
  # The task talks about regions 甲/乙 and weekdays 周一/周二 while the HTTP
  # fixtures use compact codes (`jia`, `monday`). Accept both so evidence from
  # either side can be classified by what the *body* declares.
  module Codes
    module_function

    REGION_ALIASES = {
      'jia' => 'jia', 'a' => 'jia', 'region-a' => 'jia', 'region_a' => 'jia',
      '甲' => 'jia', '甲地' => 'jia', '甲区' => 'jia', '地区甲' => 'jia',
      'yi' => 'yi', 'b' => 'yi', 'region-b' => 'yi', 'region_b' => 'yi',
      '乙' => 'yi', '乙地' => 'yi', '乙区' => 'yi', '地区乙' => 'yi'
    }.freeze

    REGION_LABELS = { 'jia' => '甲', 'yi' => '乙' }.freeze

    DATE_ALIASES = {
      'monday' => 'monday', 'mon' => 'monday', 'weekday-1' => 'monday',
      '1' => 'monday', '01' => 'monday',
      '周一' => 'monday', '星期一' => 'monday', '礼拜一' => 'monday', '周1' => 'monday',
      'tuesday' => 'tuesday', 'tue' => 'tuesday', 'tues' => 'tuesday', 'weekday-2' => 'tuesday',
      '2' => 'tuesday', '02' => 'tuesday',
      '周二' => 'tuesday', '星期二' => 'tuesday', '礼拜二' => 'tuesday', '周2' => 'tuesday'
    }.freeze

    DATE_LABELS = { 'monday' => '周一', 'tuesday' => '周二' }.freeze

    def normalize_region(value)
      return nil if value.nil?
      raw = value.to_s.strip.downcase
      return nil if raw.empty?
      REGION_ALIASES[raw] || REGION_ALIASES[value.to_s.strip] || raw
    end

    def normalize_date(value)
      return nil if value.nil?
      raw = value.to_s.strip
      return nil if raw.empty?

      compact = raw.downcase
      return DATE_ALIASES[compact] if DATE_ALIASES.key?(compact)
      return DATE_ALIASES[raw] if DATE_ALIASES.key?(raw)

      if (m = raw.match(/\A(\d{4})-(\d{2})-(\d{2})\z/))
        date = Date.new(m[1].to_i, m[2].to_i, m[3].to_i)
        return %w[sunday monday tuesday wednesday thursday friday saturday][date.wday]
      end

      raw
    rescue ArgumentError
      raw
    end

    def region_label(code)
      REGION_LABELS[code] || code.to_s
    end

    def date_label(code)
      DATE_LABELS[code] || code.to_s
    end

    def window_key(region, date)
      "#{normalize_region(region)}-#{normalize_date(date)}"
    end

    def window_label(key)
      region, date = key.to_s.split('-', 2)
      "#{region_label(region)}·#{date_label(date)}"
    end

    def slug(key)
      key.to_s.downcase.gsub(/[^a-z0-9一-鿿]+/, '-').gsub(/\A-+|-+\z/, '')
    end
  end
end
