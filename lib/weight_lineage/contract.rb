# frozen_string_literal: true

require 'json'
require_relative 'decimal_helper'

module WeightLineage
  class Contract
    REQUIRED_TOP_KEYS = %w[supplier unified_unit measurement_columns sources].freeze
    USABLE_STATUSES = %w[signed approved].freeze
    PENDING_STATUSES = %w[received_pending_approval pending draft submitted].freeze

    attr_reader :raw, :task_dir, :contract_id, :task_id, :schema_version,
                :supplier, :unified_unit, :business_number_aliases, :supplier_aliases,
                :measurement_aliases, :unit_aliases, :unit_columns, :reference_columns,
                :inline_conversions, :conversion_files, :sources, :declared_unit_version

    def initialize(raw, task_dir)
      @raw = raw
      @task_dir = task_dir
      validate!
      @contract_id = string_or(raw['contract_id'], 'CONTRACT-UNKNOWN')
      @task_id = raw['task_id']
      @schema_version = raw['schema_version'] || '1.0'
      @supplier = raw['supplier'] || {}
      @unified_unit = ConversionCredential.normalize_unit(raw['unified_unit'] || 'kg')
      @declared_unit_version = raw['declared_unit_version']
      @business_number_aliases = string_list(raw['business_number_column'] || %w[业务号 业务单号 biz_no])
      @supplier_aliases = string_list(raw['supplier_column'] || %w[供应商 供应商名称 supplier])
      @measurement_aliases = parse_measurement_aliases(raw['measurement_columns'] || {})
      @unit_aliases = parse_unit_aliases(raw['units'] || {})
      @unit_columns = parse_role_aliases(raw['unit_columns'] || {})
      @reference_columns = parse_role_aliases(raw['reference_columns'] || {})
      @inline_conversions = raw['conversions'] || []
      @conversion_files = string_list(raw['conversion_files'] || [])
      @sources = Array(raw['sources']).map { |entry| SourceEntry.new(entry, self) }
    end

    def self.load(task_dir, contract_name = 'contract.json')
      path = File.join(task_dir, contract_name)
      raise ContractError, "合同文件不存在: #{path}" unless File.file?(path)

      raw = JSON.parse(File.read(path))
      new(raw, task_dir)
    rescue JSON::ParserError => e
      raise ContractError, "合同 JSON 无法解析 #{path}: #{e.message}"
    end

    def supplier_codes
      Array(supplier['code']).map(&:to_s) + Array(supplier['codes']).map(&:to_s)
    end

    def supplier_names
      Array(supplier['name']).map(&:to_s) + Array(supplier['names']).map(&:to_s) +
        Array(supplier['aliases']).map(&:to_s)
    end

    def supplier_matches?(raw_value)
      text = raw_value.to_s.strip
      return true if text.empty?

      normalized = HeaderNormalizer.normalize(text)
      candidates = (supplier_codes + supplier_names + supplier_aliases).map do |candidate|
        HeaderNormalizer.normalize(candidate)
      end
      candidates.include?(normalized)
    end

    def unit_for(code)
      normalized = ConversionCredential.normalize_unit(code)
      @unit_aliases[normalized] || { 'canonical' => normalized, 'label' => code.to_s }
    end

    def resolve_columns(headers, source_entry)
      resolver = ColumnResolver.new(self, source_entry)
      resolver.resolve(headers)
    end

    def usable_status?(status)
      USABLE_STATUSES.include?(status.to_s)
    end

    def pending_status?(status)
      PENDING_STATUSES.include?(status.to_s)
    end

    def fingerprint
      payload = {
        contract_id: contract_id,
        schema_version: schema_version,
        supplier: supplier,
        unified_unit: unified_unit,
        business_number_aliases: business_number_aliases,
        measurement_aliases: measurement_aliases,
        unit_aliases: unit_aliases,
        unit_columns: unit_columns,
        reference_columns: reference_columns,
        inline_conversions: inline_conversions,
        conversion_files: conversion_files,
        sources: sources.map(&:fingerprint)
      }
      Digest::SHA256.hexdigest(JSON.generate(payload))[0, 16]
    end

    private

    def validate!
      missing = REQUIRED_TOP_KEYS.reject { |key| raw.key?(key) }
      raise ContractError, "合同缺少必填字段: #{missing.join(', ')}" unless missing.empty?
    end

    def string_or(value, fallback)
      value.nil? || value.to_s.empty? ? fallback : value.to_s
    end

    def string_list(value)
      Array(value).map(&:to_s).reject(&:empty?)
    end

    def parse_measurement_aliases(hash)
      hash.each_with_object({}) do |(role, config), memo|
        aliases =
          case config
          when Array then config
          when Hash then Array(config['aliases'] || config[:aliases] || role)
          else Array(config)
          end
        memo[role.to_s] = string_list(aliases)
      end
    end

    def parse_unit_aliases(hash)
      hash.each_with_object({}) do |(code, config), memo|
        canonical = ConversionCredential.normalize_unit(code)
        entry =
          case config
          when Hash then config
          else { 'label' => config.to_s }
          end
        entry['canonical'] ||= code.to_s
        memo[canonical] = entry
        Array(entry['aliases']).each do |alias_code|
          memo[ConversionCredential.normalize_unit(alias_code)] = entry
        end
      end
    end

    def parse_role_aliases(hash)
      hash.each_with_object({}) do |(role, aliases), memo|
        memo[role.to_s] = string_list(aliases)
      end
    end
  end

  class SourceEntry
    ROLES = %w[net gross tare].freeze
    KINDS = %w[net gross tare weighing].freeze

    attr_reader :raw, :id, :path, :kind, :status, :version, :signed_at, :approved_at,
                :received_at, :batch_id, :chain, :sequence, :supersedes, :unit,
                :units, :declared_unit_version, :column_aliases, :contract

    def initialize(raw, contract)
      @raw = raw
      @contract = contract
      @id = raw['id'] || "DOC-#{path}"
      @path = raw['path'].to_s
      @kind = (raw['kind'] || infer_kind).to_s
      raise ContractError, "来源 #{id} 的 kind 无效: #{kind}" unless KINDS.include?(@kind)

      @status = (raw['status'] || 'signed').to_s
      @version = raw['version'] || raw['document_version'] || id
      @signed_at = raw['signed_at']
      @approved_at = raw['approved_at']
      @received_at = raw['received_at']
      @batch_id = raw['batch_id'] || raw['batch']
      @chain = raw['chain'] || id
      @sequence = raw['sequence'] || version_order
      @supersedes = raw['supersedes']
      @unit = raw['unit']
      @units = Hash(raw['units']).transform_keys(&:to_s)
      @declared_unit_version = raw['declared_unit_version'] || contract.declared_unit_version
      @column_aliases = Hash(raw['column_aliases']).transform_keys(&:to_s)
    end

    def roles
      case kind
      when 'net' then %w[net]
      when 'gross' then %w[gross]
      when 'tare' then %w[tare]
      when 'weighing' then %w[gross tare]
      end
    end

    def usable?
      contract.usable_status?(status)
    end

    def unit_for(role, row = nil)
      explicit = units[role]
      return explicit if explicit && !explicit.to_s.empty?
      return unit if unit && !unit.to_s.empty?

      unit_header = contract.unit_columns[role]&.find { |header_alias| row&.key?(header_alias) }
      if unit_header && row
        row[unit_header].to_s
      else
        contract.unified_unit
      end
    end

    def reference_values(row)
      contract.reference_columns.each_with_object({}) do |(role, header_aliases), memo|
        header = header_aliases.find { |alias_header| row.key?(alias_header) }
        memo[role] = row[header].to_s if header
      end
    end

    def fingerprint
      Digest::SHA256.hexdigest(JSON.generate(
        'id' => id, 'path' => path, 'kind' => kind, 'status' => status,
        'version' => version, 'signed_at' => signed_at, 'approved_at' => approved_at,
        'batch_id' => batch_id, 'chain' => chain, 'sequence' => sequence,
        'supersedes' => supersedes, 'unit' => unit, 'units' => units,
        'declared_unit_version' => declared_unit_version,
        'column_aliases' => column_aliases
      ))[0, 16]
    end

    def to_h
      {
        id: id, path: path, kind: kind, status: status, version: version,
        signed_at: signed_at, approved_at: approved_at, received_at: received_at,
        batch_id: batch_id, chain: chain, sequence: sequence, supersedes: supersedes,
        unit: unit, units: units, declared_unit_version: declared_unit_version,
        usable: usable?
      }
    end

    private

    def infer_kind
      if path =~ /net|净重/i
        'net'
      elsif path =~ /tare|皮重/i
        'tare'
      elsif path =~ /gross|毛重/i
        'gross'
      else
        'weighing'
      end
    end

    def version_order
      match = version.to_s.match(/v?(\d+)\z/i)
      match ? match[1].to_i : 1
    end
  end

  class HeaderNormalizer
    def self.normalize(header)
      header.to_s.strip
            .gsub(/[\s_\-]/, '')
            .gsub(/[（）()\[\]【】]/, '')
            .downcase
    end
  end

  class ColumnResolver
    META_ROLES = %w[business_number supplier].freeze

    attr_reader :mapping, :business_number_header, :supplier_header, :unmapped_headers,
                :header_order, :resolution_notes

    def initialize(contract, source_entry)
      @contract = contract
      @source_entry = source_entry
      @mapping = {}
      @unmapped_headers = []
      @resolution_notes = []
    end

    def resolve(headers)
      @header_order = Array(headers).map(&:to_s)
      normalized_headers = @header_order.each_with_index.map do |header, index|
        [HeaderNormalizer.normalize(header), header, index]
      end

      @business_number_header = resolve_meta(
        @contract.business_number_aliases, normalized_headers, 'business_number'
      )
      @supplier_header = resolve_meta(
        @contract.supplier_aliases, normalized_headers, 'supplier'
      )

      @source_entry.roles.each do |role|
        aliases = @contract.measurement_aliases[role] || [role]
        aliases = aliases + Array(@source_entry.column_aliases[role])
        hit = find_header(aliases, normalized_headers)
        if hit.nil?
          raise ContractError,
                "来源 #{@source_entry.id}（#{@source_entry.path}）找不到计量列 #{role}；" \
                "实际表头=#{@header_order.inspect}，合同别名=#{aliases.inspect}"
        end

        normalized, actual, index = hit
        @mapping[role] = {
          role: role,
          actual_header: actual,
          normalized_header: normalized,
          position: index + 1,
          matched_alias: matched_alias(aliases, normalized)
        }
      end

      mapped_actuals = mapped_headers
      @unmapped_headers = @header_order.reject { |header| mapped_actuals.include?(header) }
      self
    end

    def mapped_headers
      headers = [@business_number_header, @supplier_header].compact
      headers += @mapping.values.map { |item| item[:actual_header] }
      headers
    end

    def column_for(role)
      @mapping[role]
    end

    def to_h
      {
        header_order: @header_order,
        business_number_header: @business_number_header,
        supplier_header: @supplier_header,
        columns: @mapping,
        unmapped_headers: @unmapped_headers
      }
    end

    private

    def resolve_meta(aliases, normalized_headers, role)
      hit = find_header(aliases, normalized_headers)
      if hit.nil?
        @resolution_notes << "未找到#{role}列，使用合同默认业务号定位失败风险"
        nil
      else
        hit[1]
      end
    end

    def find_header(aliases, normalized_headers)
      normalized_aliases = aliases.map { |alias_text| HeaderNormalizer.normalize(alias_text) }
      normalized_headers.each do |normalized, actual, index|
        alias_index = normalized_aliases.index(normalized)
        return [normalized, actual, index, aliases[alias_index]] if alias_index
      end
      nil
    end

    def matched_alias(aliases, normalized)
      aliases.find { |alias_text| HeaderNormalizer.normalize(alias_text) == normalized }
    end
  end
end

require 'digest'
