# frozen_string_literal: true

require "csv"
require "date"
require "json"

module ArchiveIntake
  class InvalidNote < ArgumentError; end

  # A handover note (P.ready) describes one revision of one archive item.
  #
  # The note is the only artifact that carries the date, archive number,
  # revision and digest, so a data file (P.csv) cannot be matched to a subject
  # until its note has arrived.
  class HandoverNote
    attr_reader :date, :archive_id, :version, :sha256, :raw

    def initialize(date:, archive_id:, version:, sha256:, raw: nil)
      @date = self.class.normalize_date(date)
      @archive_id = archive_id.to_s.strip
      raise InvalidNote, "archive_id is required" if @archive_id.empty?

      @version = self.class.normalize_version(version)
      @sha256 = self.class.normalize_sha256(sha256)
      @raw = raw
    end

    # Accepts raw note text, an already-built note, or a field hash.
    def self.coerce(value)
      case value
      when HandoverNote
        value
      when String
        parse(value)
      when Hash
        fields = value.each_with_object({}) do |(key, val), memo|
          sym = field_for(key)
          memo[sym] = val if sym
        end
        new(**fields)
      else
        raise InvalidNote, "unsupported note object: #{value.class}"
      end
    end

    def self.parse(text)
      source = text.to_s
      stripped = source.lstrip
      return from_json(source) if stripped.start_with?("{")
      return from_kv(source) if key_value_document?(source)
      return from_csv(source) if csv_document?(source)

      from_kv(source)
    rescue InvalidNote
      raise
    rescue StandardError => e
      raise InvalidNote, "cannot parse handover note: #{e.message}"
    end

    def self.from_json(source)
      object = JSON.parse(source)
      unless object.is_a?(Hash)
        raise InvalidNote, "handover JSON must be an object"
      end

      fields = {}
      object.each do |key, value|
        field = field_for(key)
        fields[field] = value if field
      end
      new(**fields, raw: source)
    end

    def self.from_kv(source)
      fields = {}
      source.each_line do |line|
        line = line.strip
        next if line.empty? || line.start_with?("#")
        next unless line =~ /\A(.+?)\s*[:=：]\s*(.+)\z/
        key = Regexp.last_match(1)
        value = Regexp.last_match(2).strip
        field = field_for(key)
        next unless field
        fields[field] = value
      end
      new(**fields, raw: source)
    end

    def self.from_csv(source)
      rows = CSV.parse(source, headers: true, encoding: "UTF-8")
      if rows.empty?
        raise InvalidNote, "handover CSV is empty"
      end

      header = rows.headers
      mapping = {}
      header.each_with_index do |name, index|
        field = field_for(name)
        mapping[field] = index if field
      end

      unless mapping.key?(:date) && mapping.key?(:archive_id) &&
             mapping.key?(:version) && mapping.key?(:sha256)
        raise InvalidNote, "handover CSV needs date, archive_id, version and sha256 columns"
      end

      row = rows.first
      fields = mapping.each_with_object({}) do |(field, index), memo|
        memo[field] = row[index]
      end
      new(**fields, raw: source)
    end

    def self.key_value_document?(source)
      count = source.each_line.count do |line|
        next false unless line =~ /\A(.+?)\s*[:=：]\s*(.+)\z/
        field_for(Regexp.last_match(1))
      end
      count >= 2 || (count == 1 && source.each_line.count { |l| !l.strip.empty? } == 1)
    end

    def self.csv_document?(source)
      first = source.each_line.find { |line| !line.strip.empty? }
      return false unless first
      first.include?(",") && !key_value_document?(source)
    end

    FIELD_ALIASES = {
      date: %w[date 日期 数据日期 日期(date)],
      archive_id: %w[
        archiveid archiveno archivenumber id
        档号 档案号 档号(archive_id)
      ],
      version: %w[
        version revision rev ver 版次 版本 卷次
      ],
      sha256: %w[sha256 sha hash checksum digest 摘要 sha-256]
    }.freeze

    def self.field_for(key)
      normalized = normalize_key(key)
      FIELD_ALIASES.each do |field, aliases|
        return field if aliases.any? do |candidate|
          normalized == normalize_key(candidate)
        end
      end

      # Composite labels such as "档号(archive_id)" reduce to a concatenation.
      return :archive_id if normalized.include?("档号") || normalized.include?("archiveid")
      return :sha256 if normalized.include?("sha256")
      return :version if normalized.include?("版次")
      return :date if normalized.include?("日期")
      nil
    end

    def self.normalize_key(key)
      key.to_s.strip.downcase.gsub(/[\s_\-()（）]/, "")
    end

    def self.normalize_date(value)
      if value.respond_to?(:strftime)
        return value.strftime("%Y-%m-%d")
      end

      string = value.to_s.strip
      if string.match?(/\A\d{8}\z/)
        return Date.strptime(string, "%Y%m%d").strftime("%Y-%m-%d")
      end

      if (match = string.match(%r{\A(\d{4})[-/\.](\d{1,2})[-/\.](\d{1,2})(?:[ T].*)?\z}))
        return format_date(match[1].to_i, match[2].to_i, match[3].to_i)
      end

      return Date.parse(string).strftime("%Y-%m-%d") unless string.empty?

      raise InvalidNote, "date is required"
    rescue ArgumentError, TypeError
      raise InvalidNote, "invalid date: #{value.inspect}"
    end

    def self.normalize_version(value)
      if value.is_a?(Integer)
        version = value
      else
        match = value.to_s.match(/(?:v|ver|version|第|版次|版)?\s*(\d+)/i)
        raise InvalidNote, "invalid version: #{value.inspect}" unless match
        version = match[1].to_i
      end
      raise InvalidNote, "version must be positive" if version < 1
      version
    end

    def self.normalize_sha256(value)
      hex = value.to_s.strip
      hex = hex.sub(/\A(?:sha-?256|sha)[:=]?\s*/i, "")
      hex = hex.gsub(/\s+/, "").downcase
      unless hex.match?(/\A[0-9a-f]{64}\z/)
        raise InvalidNote, "invalid SHA-256: #{value.inspect}"
      end
      hex
    end

    def self.format_date(year, month, day)
      Date.new(year, month, day).strftime("%Y-%m-%d")
    end

    def key
      [date, archive_id]
    end

    def to_h
      {
        "date" => date,
        "archive_id" => archive_id,
        "version" => version,
        "sha256" => sha256
      }
    end
  end
end
