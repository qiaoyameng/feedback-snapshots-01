# frozen_string_literal: true

require 'json'
require 'digest'
require_relative 'decimal_helper'

module WeightLineage
  class FieldRecord
    attr_reader :business_number, :supplier_raw, :role, :raw_value, :unit,
                :source_entry, :source_digest, :csv_row, :actual_header,
                :header_position, :declared_unit_version, :reference_refs, :row

    def initialize(attributes)
      @business_number = attributes[:business_number]
      @supplier_raw = attributes[:supplier_raw].to_s
      @role = attributes[:role]
      @raw_value = attributes[:raw_value].to_s
      @unit = ConversionCredential.normalize_unit(attributes[:unit])
      @source_entry = attributes[:source_entry]
      @source_digest = attributes[:source_digest]
      @csv_row = attributes[:csv_row]
      @actual_header = attributes[:actual_header]
      @header_position = attributes[:header_position]
      @declared_unit_version = attributes[:declared_unit_version]
      @reference_refs = attributes[:reference_refs] || {}
      @row = attributes[:row] || {}
    end

    def numeric_value
      DecimalHelper.parse(raw_value)
    end

    def valid_number?
      !numeric_value.nil? && numeric_value >= BigDecimal('0')
    end

    def record_id
      Digest::SHA256.hexdigest(canonical_payload)[0, 12]
    end

    def canonical_payload
      JSON.generate(
        biz: business_number,
        role: role,
        raw: raw_value.strip,
        unit: unit,
        source_id: source_entry.id,
        source_path: source_entry.path,
        digest: source_digest,
        row: csv_row,
        header: actual_header
      )
    end

    def to_h
      {
        record_id: record_id,
        business_number: business_number,
        supplier_raw: supplier_raw,
        role: role,
        raw_value: raw_value,
        raw_value_decimal: DecimalHelper.format(numeric_value),
        unit: unit,
        source_id: source_entry.id,
        source_path: source_entry.path,
        source_sha256: source_digest,
        csv_row: csv_row,
        actual_header: actual_header,
        header_position: header_position,
        document_version: source_entry.version,
        document_status: source_entry.status,
        signed_at: source_entry.signed_at,
        approved_at: source_entry.approved_at,
        batch_id: source_entry.batch_id,
        chain: source_entry.chain,
        sequence: source_entry.sequence,
        supersedes: source_entry.supersedes,
        declared_unit_version: declared_unit_version,
        reference_refs: reference_refs
      }
    end
  end

  class Participant
    attr_reader :field, :resolution, :normalized_value, :normalized_unit, :role_effect

    def initialize(field, resolution, normalized_value, role_effect = nil)
      @field = field
      @resolution = resolution
      @normalized_value = normalized_value
      @normalized_unit = 'kg'
      @role_effect = role_effect || field.role
    end

    def fingerprint
      base = field.to_h.merge(
        'conversion_id' => resolution.credential.id,
        'conversion_version' => resolution.credential.version,
        'conversion_factor' => DecimalHelper.format(resolution.factor),
        'conversion_status' => resolution.credential.status,
        'normalized_value_kg' => DecimalHelper.format(normalized_value)
      )
      canonical = JSON.generate(base.transform_keys(&:to_s).sort.to_h)
      Digest::SHA256.hexdigest(canonical)[0, 16]
    end

    def to_h
      field_h = field.to_h
      conversion = resolution.trace
      field_h.merge(
        'normalized_value_kg' => DecimalHelper.format(normalized_value),
        'normalized_unit' => normalized_unit,
        'conversion' => conversion,
        'participant_fingerprint' => fingerprint,
        'effect' => role_effect
      )
    end
  end

  class Determination
    STATUSES = %w[published held].freeze
    BASES = %w[signed_original_net gross_minus_tare].freeze

    attr_accessor :key, :contract_id, :business_number, :supplier, :status, :basis,
                  :net_value, :unit, :formula, :participants, :duplicates,
                  :superseded_chain, :ignored_dependencies, :warnings, :hold_reasons,
                  :cross_check, :fingerprint, :reused, :computed_at, :last_seen_label,
                  :changes

    def initialize(attributes = {})
      @key = attributes[:key]
      @contract_id = attributes[:contract_id]
      @business_number = attributes[:business_number]
      @supplier = attributes[:supplier] || {}
      @status = attributes[:status] || 'held'
      @basis = attributes[:basis]
      @net_value = attributes[:net_value]
      @unit = attributes[:unit] || 'kg'
      @formula = attributes[:formula]
      @participants = attributes[:participants] || []
      @duplicates = attributes[:duplicates] || []
      @superseded_chain = attributes[:superseded_chain] || []
      @ignored_dependencies = attributes[:ignored_dependencies] || []
      @warnings = attributes[:warnings] || []
      @hold_reasons = attributes[:hold_reasons] || []
      @cross_check = attributes[:cross_check]
      @fingerprint = attributes[:fingerprint]
      @reused = attributes[:reused] || false
      @computed_at = attributes[:computed_at] || Time.now.utc.iso8601
      @last_seen_label = attributes[:last_seen_label]
      @changes = attributes[:changes] || []
    end

    def published?
      status == 'published'
    end

    def status_label
      published? ? '已发布' : '待核'
    end

    def basis_label
      case basis
      when 'signed_original_net' then '已签原净重原值'
      when 'gross_minus_tare' then '同业务号毛皮重核净'
      else '无有效依据'
      end
    end

    def credential_id(contract_id = @contract_id)
      base = "WL-CRED-#{contract_id || 'CT'}-#{business_number}"
      suffix = fingerprint ? fingerprint[0, 8] : 'NA'
      "#{base}-#{suffix}"
    end

    def to_h
      {
        key: key,
        contract_id: contract_id,
        credential_id: credential_id,
        business_number: business_number,
        supplier: supplier,
        status: status,
        status_label: status_label,
        basis: basis,
        basis_label: basis_label,
        net_weight: net_value.nil? ? nil : { 'value' => net_value, 'unit' => unit },
        formula: formula,
        participants: participants.map(&:to_h),
        duplicates: duplicates,
        superseded_chain: superseded_chain,
        ignored_dependencies: ignored_dependencies,
        warnings: warnings,
        hold_reasons: hold_reasons,
        cross_check: cross_check,
        dependency_fingerprint: fingerprint,
        reused_from_previous_report: reused,
        computed_at: computed_at,
        last_seen_label: last_seen_label,
        changes: changes
      }
    end

    def self.from_h(hash)
      new(
        key: hash['key'],
        contract_id: hash['contract_id'],
        business_number: hash['business_number'],
        supplier: hash['supplier'] || {},
        status: hash['status'],
        basis: hash['basis'],
        net_value: hash['net_weight'] && hash['net_weight']['value'],
        unit: hash['net_weight'] && hash['net_weight']['unit'],
        formula: hash['formula'],
        participants: [],
        duplicates: hash['duplicates'] || [],
        superseded_chain: hash['superseded_chain'] || [],
        ignored_dependencies: hash['ignored_dependencies'] || [],
        warnings: hash['warnings'] || [],
        hold_reasons: hash['hold_reasons'] || [],
        cross_check: hash['cross_check'],
        fingerprint: hash['dependency_fingerprint'],
        reused: hash['reused_from_previous_report'] || false,
        computed_at: hash['computed_at'],
        last_seen_label: hash['last_seen_label'],
        changes: hash['changes'] || []
      )
    end
  end
end
