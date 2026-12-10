# frozen_string_literal: true

require 'json'
require 'digest'

module DailyInventory
  # Extracts the *declared* identity and the official inventory content from a
  # response body.
  #
  # The request URL for the backup station deliberately omits the date, so the
  # body's own declaration is the authority for which (region, date) window a
  # payload belongs to. Parsing is intentionally tolerant: the acceptance
  # stations may speak the canonical envelope or plain Chinese keys.
  module BodyParser
    module_function

    REGION_KEYS = %w[region region_code area zone who owner 地区 区域 地区代码].freeze
    DATE_KEYS = %w[date day weekday report_date business_date 日期 星期 周报日期 日报日期].freeze
    LABEL_KEYS = %w[date_label weekday_label 日期标签 星期标签].freeze
    CONTENT_KEYS = %w[inventory stock stocks items rows records lines contents data payload 库存 库存明细 明细 货品 数据].freeze
    ID_KEYS = %w[report_id report_no id doc_id document_id 报告编号 单据编号].freeze
    REVISION_KEYS = %w[revision version rev 版本 修订号].freeze
    NAME_KEYS = %w[name product_name item_name sku_name label 品名 商品名称 名称].freeze
    QUANTITY_KEYS = %w[quantity qty count stock_amount amount value 数量 库存 库存量 数目].freeze
    UNIT_KEYS = %w[unit uom 单位].freeze
    SKU_KEYS = %w[sku code sku_code product_code key 编码 商品编码 货号].freeze

    ParsedBody = Struct.new(
      :format, :region_raw, :date_raw, :region, :date, :region_label, :date_label,
      :report_id, :revision, :content_rows, :content_fingerprint, :canonical_content,
      :raw_sha256, keyword_init: true
    ) do
      def declared_window_key
        return nil unless region && date
        "#{region}-#{date}"
      end

      def to_h
        hash = {}
        each_pair { |key, value| hash[key] = value }
        hash
      end
    end

    def parse(body, content_type: nil)
      raw = body.to_s
      raw_sha = Digest::SHA256.hexdigest(raw)
      parsed_json = parse_json(raw)

      if parsed_json.is_a?(Hash)
        parse_json_body(parsed_json, raw, raw_sha, content_type)
      else
        parse_text_body(raw, raw_sha, content_type)
      end
    end

    def parse_json(raw)
      JSON.parse(raw)
    rescue JSON::ParserError
      nil
    end

    def parse_json_body(hash, raw, raw_sha, _content_type)
      region_raw = first_present(hash, REGION_KEYS)
      date_raw = first_present(hash, DATE_KEYS)
      date_label_raw = first_present(hash, LABEL_KEYS)

      region = Codes.normalize_region(region_raw)
      date = Codes.normalize_date(date_raw || date_label_raw)

      content_node = find_content_node(hash)
      rows = normalize_rows(content_node)
      canonical = canonical_content(rows, hash)
      fingerprint = fingerprint_for(canonical, raw)

      ParsedBody.new(
        format: 'json',
        region_raw: region_raw.nil? ? nil : region_raw.to_s,
        date_raw: (date_raw || date_label_raw).nil? ? nil : (date_raw || date_label_raw).to_s,
        region: region,
        date: date,
        region_label: Codes.region_label(region),
        date_label: date_label_raw ? date_label_raw.to_s : Codes.date_label(date),
        report_id: string_value(first_present(hash, ID_KEYS)),
        revision: first_present(hash, REVISION_KEYS),
        content_rows: rows,
        content_fingerprint: fingerprint,
        canonical_content: canonical,
        raw_sha256: raw_sha
      )
    end

    def parse_text_body(raw, raw_sha, _content_type)
      region_raw = (raw =~ /(甲|乙)/ && Regexp.last_match(1))
      date_raw = (raw =~ /(周[一二三四五六日天]|星期[一二三四五六日天]|Monday|Tuesday|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)/i && Regexp.last_match(1))

      region = Codes.normalize_region(region_raw)
      date = Codes.normalize_date(date_raw)

      rows = extract_html_table_rows(raw) || []
      canonical = rows.empty? ? { 'text' => raw.strip } : { 'rows' => rows }
      fingerprint = fingerprint_for(canonical, raw)

      ParsedBody.new(
        format: raw.match?(/<html|<!doctype/i) ? 'html' : 'text',
        region_raw: region_raw,
        date_raw: date_raw,
        region: region,
        date: date,
        region_label: Codes.region_label(region),
        date_label: Codes.date_label(date),
        report_id: nil,
        revision: nil,
        content_rows: rows,
        content_fingerprint: fingerprint,
        canonical_content: canonical,
        raw_sha256: raw_sha
      )
    end

    def first_present(hash, keys)
      keys.each do |key|
        return hash[key] if hash.key?(key) && !hash[key].nil? && hash[key].to_s != ''
      end
      nil
    end

    def string_value(value)
      value.nil? ? nil : value.to_s
    end

    def find_content_node(hash)
      CONTENT_KEYS.each do |key|
        return hash[key] if hash.key?(key) && !hash[key].nil?
      end
      nil
    end

    # Normalizes the many possible inventory shapes into sorted row hashes:
    #   [{"sku"=>"rice","name"=>"大米","quantity"=>120,"unit"=>"袋"}]
    #   {"rice"=>120, "flour"=>60}
    #   {"大米"=>{"quantity"=>10,"unit"=>"袋"}}
    def normalize_rows(node)
      return [] if node.nil?
      rows =
        case node
        when Array
          node.map { |item| normalize_row(item) }
        when Hash
          if node.keys.all? { |k| SKU_KEYS.include?(k.to_s.downcase) || NAME_KEYS.include?(k.to_s.downcase) || QUANTITY_KEYS.include?(k.to_s.downcase) || UNIT_KEYS.include?(k.to_s.downcase) }
            [normalize_row(node)]
          else
            node.map { |key, value| normalize_pair(key, value) }
          end
        else
          [{ 'key' => 'value', 'label' => node.to_s, 'quantity' => node }]
        end
      rows.compact.reject { |row| row['quantity'].nil? }.sort_by { |row| row['key'].to_s }
    end

    def normalize_row(item)
      return nil if item.nil?
      if item.is_a?(Numeric) || item.is_a?(String)
        return { 'key' => 'item', 'label' => item.to_s, 'quantity' => item.is_a?(Numeric) ? item : nil, 'unit' => nil }
      end
      return { 'key' => item.to_s, 'label' => item.to_s, 'quantity' => item, 'unit' => nil } unless item.is_a?(Hash)

      key = string_value(first_present(item, SKU_KEYS)) || string_value(first_present(item, NAME_KEYS)) || 'item'
      label = string_value(first_present(item, NAME_KEYS)) || key
      quantity = first_present(item, QUANTITY_KEYS)
      quantity = quantity.to_f if quantity.is_a?(String) && quantity.match?(/\A-?\d+(\.\d+)?\z/)
      unit = string_value(first_present(item, UNIT_KEYS))
      { 'key' => key, 'label' => label, 'quantity' => quantity, 'unit' => unit }
    end

    def normalize_pair(key, value)
      if value.is_a?(Hash)
        row = normalize_row(value).dup
        row['key'] = string_value(first_present(value, SKU_KEYS)) || key.to_s
        row['label'] = string_value(first_present(value, NAME_KEYS)) || key.to_s
        row['unit'] ||= string_value(first_present(value, UNIT_KEYS))
        row
      else
        quantity = value
        quantity = quantity.to_f if quantity.is_a?(String) && quantity.match?(/\A-?\d+(\.\d+)?\z/)
        { 'key' => key.to_s, 'label' => key.to_s, 'quantity' => quantity, 'unit' => nil }
      end
    end

    def extract_html_table_rows(raw)
      return nil unless raw.match?(/<table/i)
      rows = []
      raw.scan(/<tr[^>]*>(.*?)<\/tr>/mi) do |tr_captures|
        inner = tr_captures.first.to_s
        cells = inner.scan(/<t[dh][^>]*>(.*?)<\/t[dh]>/mi).map do |cell_captures|
          strip_tags(cell_captures.first.to_s).strip
        end
        next if cells.empty?
        quantity_text = cells.find { |cell| cell.match?(/\A-?\d+(\.\d+)?\z/) }
        rows << {
          'key' => cells[0],
          'label' => cells[0],
          'quantity' => quantity_text ? quantity_text.to_f : nil,
          'unit' => nil
        }
      end
      rows.empty? ? nil : rows
    end

    def strip_tags(html)
      html.gsub(/<[^>]*>/, '').gsub(/&nbsp;/, ' ').gsub(/&amp;/, '&').gsub(/&lt;/, '<').gsub(/&gt;/, '>')
    end

    # The official content identity is the normalized inventory itself, not
    # transport metadata such as report ids or issuance timestamps.
    def canonical_content(rows, hash)
      content = rows.empty? ? slice_official_fields(hash) : rows.map { |row| row.slice('key', 'label', 'quantity', 'unit') }
      { 'inventory' => content }
    end

    def slice_official_fields(hash)
      hash.reject { |k, _| (REGION_KEYS + DATE_KEYS + LABEL_KEYS + ID_KEYS + REVISION_KEYS).map(&:downcase).include?(k.to_s.downcase) }
    end

    def fingerprint_for(canonical, raw)
      encoded = JSON.generate(canonical)
      "sha256:#{Digest::SHA256.hexdigest(encoded)}"
    rescue JSON::GeneratorError
      "sha256:#{Digest::SHA256.hexdigest(raw)}"
    end
  end
end
